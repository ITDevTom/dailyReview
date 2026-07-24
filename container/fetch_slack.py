#!/usr/bin/env python3
"""Slack REST fetchers (no LLM).

⚠️ search.messages requires a USER token (xoxp-…) with search:read — bot
tokens 403 on it (POC_SPEC §13.1). conversations.history/replies need the
history scopes on the same user token.

Follow-up "resolved?" detection (§9): for each inbound to:me message, read the
channel/thread history after that ts; if the owner replied later, the item is
resolved and is dropped. A small {channelId: last_handled_ts} store persists
between runs so answered items don't re-surface each morning.
"""
import datetime
import json
import os
import re
from urllib.parse import urlparse, parse_qs
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Europe/London")
API = "https://slack.com/api"
TIMEOUT = 30

OWNER_SLACK_ID = os.environ.get("SLACK_USER_ID", "U018YJT1S7L")
STATE_DIR = os.environ.get("STATE_DIR", "/app/state")
HANDLED_PATH = os.path.join(STATE_DIR, "handled.json")

# Self-noted tasks (§ tasks): DM yourself "Task: <details>, due <phrase>" and it
# surfaces on the dashboard. Reply "done" in-thread to drop it off next refresh.
TASKS_CHANNEL_ID = os.environ.get("TASKS_CHANNEL_ID", "D019B7STDQR")
TASKS_LOOKBACK_DAYS = 60
TASKS_MAX = 100

FOLLOWUP_LOOKBACK_DAYS = 14
SAVED_MAX = 20

URGENT_RX = re.compile(
    r"urgent|asap|deadline|by (eod|end of day|tomorrow|today|mon|tue|wed|thu|fri)"
    r"|before (the )?\d|review|blocked|chase", re.I)

TASK_RX = re.compile(r"^\s*task\s*:\s*(.+)$", re.I | re.S)
DUE_RX = re.compile(r",?\s*due\s+(.+)$", re.I | re.S)
DONE_RX = re.compile(r"^\s*(done|complete|completed|finished)\b|✅", re.I)

_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_MONTHS = {"jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
           "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
           "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
           "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12}
URL_RX = re.compile(r"<(https?://[^|>]+)(?:\|[^>]*)?>")

_user_cache = {}


def _token():
    tok = os.environ.get("SLACK_USER_TOKEN")
    if not tok:
        raise RuntimeError("SLACK_USER_TOKEN not set")
    if tok.startswith("xoxb-"):
        raise RuntimeError("SLACK_USER_TOKEN is a bot token — search.messages "
                           "needs a user (xoxp-) token with search:read")
    return tok


def _call(method, params):
    r = requests.get("%s/%s" % (API, method), params=params,
                     headers={"Authorization": "Bearer " + _token()},
                     timeout=TIMEOUT)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError("Slack %s failed: %s" % (method, data.get("error")))
    return data


def _user_name(user_id):
    if not user_id:
        return "Unknown"
    if user_id in _user_cache:
        return _user_cache[user_id]
    try:
        u = _call("users.info", {"user": user_id})["user"]
        name = (u.get("profile") or {}).get("real_name") or u.get("real_name") \
            or u.get("name") or user_id
    except Exception:
        name = user_id
    _user_cache[user_id] = name
    return name


def _channel_label(ch):
    cid = (ch or {}).get("id") or ""
    name = (ch or {}).get("name")
    if cid.startswith("D") or not name:
        return "DM"
    return "#" + name


def _iso(ts):
    return datetime.datetime.fromtimestamp(float(ts), TZ).isoformat()


def _clean_text(text):
    """Un-escape Slack markup enough to be readable."""
    text = URL_RX.sub(lambda m: m.group(1), text or "")
    text = re.sub(r"<@([A-Z0-9]+)>", lambda m: "@" + _user_name(m.group(1)), text)
    text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    return text.strip()


def _need_from(text):
    """Deterministic one-line 'need' — first meaningful sentence, trimmed."""
    t = re.sub(r"https?://\S+", "", text)
    t = re.sub(r"\s+", " ", t).strip()
    m = re.split(r"(?<=[.!?])\s", t, maxsplit=1)
    need = (m[0] if m else t).strip()
    return need[:140] or t[:140]


# ----------------------------------------------------------- handled store --
def load_handled():
    try:
        with open(HANDLED_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_handled(handled):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = HANDLED_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(handled, f, indent=1)
    os.replace(tmp, HANDLED_PATH)


# --------------------------------------------------------- resolved? (§9) ---
def _thread_ts(match):
    """If the message lives in a thread, its permalink carries thread_ts."""
    try:
        q = parse_qs(urlparse(match.get("permalink") or "").query)
        return (q.get("thread_ts") or [None])[0]
    except Exception:
        return None


def owner_replied_after(channel_id, ts, thread_ts=None):
    """True if the owner posted in this channel/thread after ts (§9)."""
    if thread_ts:
        data = _call("conversations.replies",
                     {"channel": channel_id, "ts": thread_ts,
                      "oldest": ts, "limit": 100})
    else:
        data = _call("conversations.history",
                     {"channel": channel_id, "oldest": ts, "limit": 100})
    for msg in data.get("messages") or []:
        if msg.get("user") == OWNER_SLACK_ID and float(msg.get("ts", 0)) > float(ts):
            return True
    return False


# ----------------------------------------------------------- followups ------
def fetch_followups(today=None):
    """search 'to:me' over the last 14d, drop resolved items (§9)."""
    today = today or datetime.datetime.now(TZ).date()
    after = today - datetime.timedelta(days=FOLLOWUP_LOOKBACK_DAYS)
    data = _call("search.messages",
                 {"query": "to:me after:%s" % after.isoformat(),
                  "sort": "timestamp", "sort_dir": "desc", "count": 50})
    matches = ((data.get("messages") or {}).get("matches")) or []

    handled = load_handled()
    items = []
    for m in matches:
        user = m.get("user")
        if not user or user == OWNER_SLACK_ID:
            continue  # only inbound human messages
        ch = m.get("channel") or {}
        cid, ts = ch.get("id"), m.get("ts")
        if not cid or not ts:
            continue
        if float(handled.get(cid, 0)) >= float(ts):
            continue  # already answered on a previous run
        try:
            resolved = owner_replied_after(cid, ts, _thread_ts(m))
        except Exception:
            resolved = False  # can't tell -> keep it visible (safer)
        if resolved:
            if float(handled.get(cid, 0)) < float(ts):
                handled[cid] = ts
            continue
        text = _clean_text(m.get("text"))
        items.append({
            "fromName": _user_name(user),
            "channel": _channel_label(ch),
            "urgency": "high" if URGENT_RX.search(text) else "normal",
            "need": _need_from(text),
            "text": text,
            "date": _iso(ts),
            "permalink": m.get("permalink"),
        })
    save_handled(handled)
    items.sort(key=lambda i: (0 if i["urgency"] == "high" else 1, i["date"]))
    return {"source": "slack_followups", "total": len(items), "items": items}


# ----------------------------------------------------------- tasks ----------
def _parse_due(phrase, today):
    """Deterministic due-date parse. Returns (iso_date|None, label=original phrase)."""
    label = phrase.strip().rstrip(".!")
    p = label.lower().strip()

    if p in ("today", "eod", "eod today", "end of day", "end of day today"):
        return today.isoformat(), label
    if p == "tomorrow":
        return (today + datetime.timedelta(days=1)).isoformat(), label

    m = re.match(r"(?:next\s+)?(mon|tue|wed|thu|fri|sat|sun)[a-z]*\b", p)
    if m:
        target = _WEEKDAYS.index(next(w for w in _WEEKDAYS if w.startswith(m.group(1))))
        delta = (target - today.weekday()) % 7
        if delta == 0 or p.startswith("next"):
            delta = delta or 7
        return (today + datetime.timedelta(days=delta)).isoformat(), label

    if p == "next week":
        return (today + datetime.timedelta(days=7)).isoformat(), label

    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", p)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return datetime.date(y, mo, d).isoformat(), label
        except ValueError:
            return None, label

    m = re.match(r"(\d{1,2})[/.](\d{1,2})(?:[/.](\d{2,4}))?", p)
    if m:
        d, mo = int(m.group(1)), int(m.group(2))
        y = int(m.group(3)) if m.group(3) else today.year
        if y < 100:
            y += 2000
        try:
            due = datetime.date(y, mo, d)
        except ValueError:
            return None, label
        if not m.group(3) and due < today:
            due = due.replace(year=y + 1)
        return due.isoformat(), label

    m = re.match(r"(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]+)(?:\s+(\d{4}))?", p)
    if m and m.group(2) in _MONTHS:
        d, mo = int(m.group(1)), _MONTHS[m.group(2)]
        y = int(m.group(3)) if m.group(3) else today.year
        try:
            due = datetime.date(y, mo, d)
        except ValueError:
            return None, label
        if not m.group(3) and due < today:
            due = due.replace(year=y + 1)
        return due.isoformat(), label

    m = re.match(r"([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", p)
    if m and m.group(1) in _MONTHS:
        mo, d = _MONTHS[m.group(1)], int(m.group(2))
        y = int(m.group(3)) if m.group(3) else today.year
        try:
            due = datetime.date(y, mo, d)
        except ValueError:
            return None, label
        if not m.group(3) and due < today:
            due = due.replace(year=y + 1)
        return due.isoformat(), label

    return None, label


def _task_done(channel_id, ts):
    """A task is done once you've replied 'done'/'complete'/✅ in its thread (§ tasks)."""
    try:
        data = _call("conversations.replies", {"channel": channel_id, "ts": ts, "limit": 50})
    except Exception:
        return False  # can't tell -> keep it visible (safer)
    for msg in (data.get("messages") or [])[1:]:  # [0] is the parent itself
        if msg.get("user") == OWNER_SLACK_ID and DONE_RX.search(msg.get("text") or ""):
            return True
    return False


def fetch_tasks(today=None):
    """Self-noted tasks: DM yourself 'Task: <details>, due <phrase>' (§ tasks)."""
    today = today or datetime.datetime.now(TZ).date()
    oldest = today - datetime.timedelta(days=TASKS_LOOKBACK_DAYS)
    data = _call("conversations.history",
                 {"channel": TASKS_CHANNEL_ID,
                  "oldest": str(int(datetime.datetime(oldest.year, oldest.month, oldest.day, tzinfo=TZ).timestamp())),
                  "limit": TASKS_MAX})
    messages = data.get("messages") or []

    items = []
    for m in messages:
        text = m.get("text") or ""
        tm = TASK_RX.match(text)
        if not tm:
            continue
        ts = m.get("ts")
        if m.get("reply_count") and _task_done(TASKS_CHANNEL_ID, ts):
            continue

        body = tm.group(1).strip()
        due_iso, due_label = None, None
        dm = DUE_RX.search(body)
        if dm:
            due_iso, due_label = _parse_due(dm.group(1), today)
            body = body[:dm.start()].strip().rstrip(",")

        items.append({
            "text": body,
            "due": due_iso,
            "dueLabel": due_label,
            "overdue": bool(due_iso and due_iso < today.isoformat()),
            "date": _iso(ts),
            "ts": ts,
        })

    items.sort(key=lambda i: (i["due"] is None, i["due"] or "", i["date"]))
    return {"source": "slack_tasks", "total": len(items), "items": items}


# ----------------------------------------------------------- saved ----------
def fetch_saved():
    """search 'is:saved' (~20 max). Text is scrubbed later by build_data.py —
    do NOT pre-scrub here (spec C4 / §13.7)."""
    data = _call("search.messages",
                 {"query": "is:saved", "sort": "timestamp",
                  "sort_dir": "desc", "count": SAVED_MAX})
    matches = ((data.get("messages") or {}).get("matches")) or []
    items = []
    for m in matches[:SAVED_MAX]:
        ch = m.get("channel") or {}
        items.append({
            "channel": _channel_label(ch),
            "channelId": ch.get("id"),
            "fromName": _user_name(m.get("user")) if m.get("user") else m.get("username") or "Unknown",
            "fromId": m.get("user"),
            "ts": m.get("ts"),
            "date": _iso(m.get("ts")) if m.get("ts") else None,
            "text": _clean_text(m.get("text")),
            "permalink": m.get("permalink"),
        })
    return {"source": "slack_saved", "total": len(items), "items": items}
