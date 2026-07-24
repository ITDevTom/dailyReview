#!/usr/bin/env python3
"""Deterministic enrichment rules (POC_SPEC §6) — NO LLM.

Takes raw Jira REST issue payloads and produces the enriched objects that
build_data.py consumes (jira_assigned.json / jira_mentions.json shapes).
The field names and values here are a contract with the front-end — do not
change them without changing index.html.
"""
import datetime
import os
import re

from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/London")

SITE = os.environ.get("ATLASSIAN_SITE", "https://sortedgroup.atlassian.net").rstrip("/")
OWNER_NAME = os.environ.get("OWNER_NAME", "Tom Dootson")
OWNER_ACCOUNT_ID = os.environ.get("JIRA_ACCOUNT_ID", "5f3e91cf6db35e0039630ee8")

AUTOMATION_AUTHOR = "Automation for Jira"

SLA_AT_RISK_MILLIS = 4 * 60 * 60 * 1000  # 4h

NEEDS_REPLY_RX = re.compile(
    r"\?|\bplease\b|\bconfirm\b|\badvise\b|any update|could you|can you|let me know|\bthoughts\b",
    re.I)
WAIT_CUSTOMER_RX = re.compile(r"waiting for customer", re.I)
WAIT_INTERNAL_RX = re.compile(
    r"waiting for support|ready for development|awaiting implementation|blocked"
    r"|under investigation|discovery|carrier details|impact", re.I)
BLOCKED_RX = re.compile(r"\bblocked\b", re.I)
QUICKWIN_SUMMARY_RX = re.compile(
    r"\b(access|reset|rename|whitelist|allow.?list|permission|licen[cs]e)\b", re.I)
QUICKWIN_STATUSES = {"waiting review", "new submission"}
# CO (carrier onboarding) tickets in these statuses sit with an external carrier,
# not Tom — never quick-win/actionable-today, waitingOn is "customer".
CO_CARRIER_STATUSES = {"waiting review", "blocked"}
# Key customers incl. carrier-code tokens (JDIESFS -> JD, FCUK -> French Connection)
KEY_CUSTOMER_RX = re.compile(
    r"marks\s*&\s*spencer|\bm\s*&?\s*s\b|\bgxo\b|jd\s*sports|\bjdiesfs\b|\bjd\b"
    r"|cygnia|independent\s+pharmacy|mint\s+velvet|french\s+connection|\bfcuk\b", re.I)

DONE_STATUSES = {"done", "closed", "resolved"}


# ---------------------------------------------------------------- helpers ---
def today_london():
    return datetime.datetime.now(TZ).date()


def _date(iso):
    """'2026-06-22T10:00:00.000+0100' -> date; None-safe."""
    if not iso:
        return None
    try:
        return datetime.date.fromisoformat(str(iso)[:10])
    except ValueError:
        return None


def _dstr(d):
    return d.isoformat() if d else None


def business_days_between(start, end):
    """Mon-Fri days in (start, end]; 0 if start is None or start >= end."""
    if not start or not end or start >= end:
        return 0
    n = 0
    d = start + datetime.timedelta(days=1)
    while d <= end:
        if d.weekday() < 5:
            n += 1
        d += datetime.timedelta(days=1)
    return n


def opt_value(v):
    """Extract a display value from a Jira custom field (string/object/list)."""
    if v is None:
        return None
    if isinstance(v, str):
        return v.strip() or None
    if isinstance(v, list):
        return opt_value(v[0]) if v else None
    if isinstance(v, dict):
        for k in ("value", "name", "displayName", "label"):
            if v.get(k):
                return opt_value(v[k])
    return None


def adf_to_text(node):
    """Flatten an Atlassian Document Format body (or plain string) to text."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return ""
    t = node.get("type")
    if t == "text":
        return node.get("text", "")
    if t == "mention":
        return "@" + str((node.get("attrs") or {}).get("text", "")).lstrip("@")
    if t == "hardBreak":
        return "\n"
    if t == "inlineCard":
        return str((node.get("attrs") or {}).get("url", ""))
    parts = [adf_to_text(c) for c in node.get("content") or []]
    text = "".join(parts)
    if t in ("paragraph", "heading", "listItem", "blockquote"):
        text += "\n"
    return text


def gist(text, limit=180):
    text = re.sub(r"\s+", " ", text or "").strip()
    return text[:limit]


# ------------------------------------------------------------ SLA (§6) -----
def derive_sla(cf_10128):
    """ongoingCycle == null means NO ACTIVE CYCLE, not healthy (spec §13.2)."""
    cycle = (cf_10128 or {}).get("ongoingCycle") if isinstance(cf_10128, dict) else None
    if not cycle:
        return {"state": "none", "label": "No active SLA cycle"}
    if cycle.get("breached") is True:
        return {"state": "breached", "label": "SLA breached"}
    millis = ((cycle.get("remainingTime") or {}).get("millis"))
    if isinstance(millis, (int, float)) and millis < SLA_AT_RISK_MILLIS:
        return {"state": "at_risk", "label": "SLA due <4h"}
    return {"state": "ok", "label": "SLA healthy"}


# ----------------------------------------------------------- comments ------
def _comment_author(c):
    return ((c.get("author") or {}).get("displayName")) or "Unknown"


def _comment_text(c):
    body = c.get("body")
    return adf_to_text(body)


def derive_last_comment(comments):
    if not comments:
        return None
    c = max(comments, key=lambda x: x.get("created") or "")
    author = _comment_author(c)
    text = _comment_text(c)
    by_me = author == OWNER_NAME
    needs_reply = (not by_me
                   and author != AUTOMATION_AUTHOR
                   and bool(NEEDS_REPLY_RX.search(text)))
    return {
        "author": author,
        "date": _dstr(_date(c.get("created"))),
        "gist": gist(text),
        "byMe": by_me,
        "needsReply": needs_reply,
    }


# -------------------------------------------------------- per ticket -------
def enrich_ticket(issue, today):
    f = issue.get("fields") or {}
    key = issue.get("key")
    project_key = (f.get("project") or {}).get("key")
    status_obj = f.get("status") or {}
    status = status_obj.get("name") or ""
    summary = f.get("summary") or ""
    created = _date(f.get("created"))
    updated = _date(f.get("updated"))
    duedate = _date(f.get("duedate"))
    org = opt_value(f.get("customfield_10002"))
    pillar = opt_value(f.get("customfield_10078"))
    pending_reason = opt_value(f.get("customfield_10111"))
    carrier = opt_value(f.get("customfield_10159"))
    environment = opt_value(f.get("customfield_10073"))
    sentiment = opt_value(f.get("customfield_10329"))
    labels = f.get("labels") or []

    age_days = (today - created).days if created else None
    idle_days = (today - updated).days if updated else None
    idle_working = business_days_between(updated, today)

    sla = derive_sla(f.get("customfield_10128"))
    last_comment = derive_last_comment(((f.get("comment") or {}).get("comments")))
    needs_reply = bool(last_comment and last_comment["needsReply"])

    if project_key == "CO" and status.lower() in CO_CARRIER_STATUSES:
        waiting_on = "customer"  # external carrier, not Tom
    elif WAIT_CUSTOMER_RX.search(status):
        waiting_on = "customer"
    elif WAIT_INTERNAL_RX.search(status):
        waiting_on = "internal"
    else:
        waiting_on = "me"
    if needs_reply:
        waiting_on = "me"  # OVERRIDE (§6)

    subtasks = f.get("subtasks") or []
    open_subtasks = sum(
        1 for s in subtasks
        if ((s.get("fields") or {}).get("status") or {}).get("name", "").lower()
        not in DONE_STATUSES)
    subtask_keys = [s.get("key") for s in subtasks if s.get("key")]

    blocked = bool(BLOCKED_RX.search(status)
                   or any(BLOCKED_RX.search(str(l)) for l in labels))
    overdue = bool(duedate and duedate < today)
    due_soon = bool(duedate and duedate <= today + datetime.timedelta(days=3))
    high_impact = bool((org and KEY_CUSTOMER_RX.search(org))
                       or KEY_CUSTOMER_RX.search(summary))
    quick_win = (open_subtasks == 0 and not blocked and not overdue
                 and not (project_key == "CO" and status.lower() in CO_CARRIER_STATUSES)
                 and (bool(QUICKWIN_SUMMARY_RX.search(summary))
                      or status.lower() in QUICKWIN_STATUSES))

    return {
        "key": key,
        "summary": summary,
        "status": status,
        "statusCategory": (status_obj.get("statusCategory") or {}).get("name"),
        "priority": (f.get("priority") or {}).get("name"),
        "issuetype": (f.get("issuetype") or {}).get("name"),
        "project": (f.get("project") or {}).get("name"),
        "projectKey": (f.get("project") or {}).get("key"),
        "created": _dstr(created),
        "updated": _dstr(updated),
        "duedate": _dstr(duedate),
        "labels": labels,
        "components": [c.get("name") for c in f.get("components") or [] if c.get("name")],
        "org": org,
        "pillar": pillar,
        "pendingReason": pending_reason,
        "carrier": carrier,
        "environment": environment,
        "sentiment": sentiment,
        "url": "%s/browse/%s" % (SITE, key),
        "ageDays": age_days,
        "idleDays": idle_days,
        "idleDaysSinceUpdate": idle_days,
        "idleWorkingDays": idle_working,
        "sla": sla,
        "lastComment": last_comment,
        "waitingOn": waiting_on,
        "flags": {
            "overdue": overdue,
            "dueSoon": due_soon,
            "stalled": idle_working >= 10,
            "noUpdate3d": (idle_days or 0) >= 3,
            "highImpact": high_impact,
            "quickWin": quick_win,
            "blocked": blocked,
        },
        "linksCount": len(f.get("issuelinks") or []),
        "openSubtasks": open_subtasks,
        # internal extra (used by author_patterns; front-end ignores it)
        "subtaskKeys": subtask_keys,
    }


def enrich_assigned(issues, today=None):
    """Raw Jira issues -> jira_assigned.json top-level shape (§6)."""
    today = today or today_london()
    tickets = [enrich_ticket(i, today) for i in issues]
    tickets.sort(key=lambda t: (t.get("updated") or "", t.get("key") or ""), reverse=True)

    def tally(keyfn):
        out = {}
        for t in tickets:
            k = keyfn(t) or "None"
            out[k] = out.get(k, 0) + 1
        return out

    counts = {
        "waitingMe": sum(1 for t in tickets if t["waitingOn"] == "me"),
        "waitingCustomer": sum(1 for t in tickets if t["waitingOn"] == "customer"),
        "waitingInternal": sum(1 for t in tickets if t["waitingOn"] == "internal"),
        "stalled": sum(1 for t in tickets if t["flags"]["stalled"]),
        "noUpdate3d": sum(1 for t in tickets if t["flags"]["noUpdate3d"]),
        "overdue": sum(1 for t in tickets if t["flags"]["overdue"]),
        "dueSoon": sum(1 for t in tickets if t["flags"]["dueSoon"]),
        "slaBreached": sum(1 for t in tickets if t["sla"]["state"] == "breached"),
        "slaAtRisk": sum(1 for t in tickets if t["sla"]["state"] == "at_risk"),
        "highImpact": sum(1 for t in tickets if t["flags"]["highImpact"]),
        "quickWins": sum(1 for t in tickets if t["flags"]["quickWin"]),
    }
    return {
        "source": "jira",
        "total": len(tickets),
        "by_status": tally(lambda t: t["status"]),
        "by_priority": tally(lambda t: t["priority"]),
        "by_project": tally(lambda t: t["projectKey"]),
        "stale_count_over_30d": sum(1 for t in tickets if (t["idleDays"] or 0) > 30),
        "counts": counts,
        "tickets": tickets,
    }


# ----------------------------------------------------------- mentions ------
def _adf_has_real_mention(node):
    """True if the ADF tree contains an actual @mention of the owner."""
    if not isinstance(node, dict):
        return False
    if node.get("type") == "mention":
        attrs = node.get("attrs") or {}
        if attrs.get("id") == OWNER_ACCOUNT_ID or OWNER_NAME in str(attrs.get("text", "")):
            return True
    return any(_adf_has_real_mention(c) for c in node.get("content") or [])


def _text_has_real_mention(text):
    """Fallback: owner name present, but not inside a quoted From:/commented: header."""
    for m in re.finditer(re.escape(OWNER_NAME), text):
        pre = text[max(0, m.start() - 120):m.start()]
        if re.search(r"From:|commented:", pre):
            continue
        return True
    return False


def _mention_snippet(text, limit=200):
    text = re.sub(r"\s+", " ", text).strip()
    at = "@" + OWNER_NAME
    pos = text.find(at)
    if pos < 0:
        pos = text.find(OWNER_NAME)
    if pos < 0:
        pos = 0
    start = max(0, pos - 60)
    return text[start:start + limit].strip()


def enrich_mentions(issues, today=None):
    """Query-2 issues -> jira_mentions.json shape (§7)."""
    today = today or today_london()
    cutoff = today - datetime.timedelta(days=30)
    mentions = []
    for issue in issues:
        f = issue.get("fields") or {}
        key = issue.get("key")
        best = None
        for c in ((f.get("comment") or {}).get("comments")) or []:
            author = _comment_author(c)
            cdate = _date(c.get("created"))
            if not cdate or cdate < cutoff:
                continue
            if author == OWNER_NAME or author == AUTOMATION_AUTHOR:
                continue
            body = c.get("body")
            text = adf_to_text(body)
            real = (_adf_has_real_mention(body) if isinstance(body, dict)
                    else _text_has_real_mention(text))
            if not real:
                continue
            if best is None or (c.get("created") or "") > (best[0].get("created") or ""):
                best = (c, author, cdate, text)
        if not best:
            continue
        c, author, cdate, text = best
        mentions.append({
            "key": key,
            "summary": f.get("summary"),
            "status": ((f.get("status") or {}).get("name")),
            "priority": (f.get("priority") or {}).get("name"),
            "projectKey": (key or "").split("-")[0] or None,
            "org": opt_value(f.get("customfield_10002")),
            "mentionedBy": author,
            "mentionDate": _dstr(cdate),
            "snippet": _mention_snippet(text),
            "needsReply": bool(NEEDS_REPLY_RX.search(text)),
            "url": "%s/browse/%s" % (SITE, key),
        })
    mentions.sort(key=lambda m: m["mentionDate"] or "", reverse=True)
    return {"source": "jira_mentions", "total": len(mentions), "mentions": mentions}
