#!/usr/bin/env python3
"""briefing.json author (POC_SPEC §8).

Banding + ranking are ALWAYS deterministic (§8.1). The prose (lede / why /
nextAction / drafts) comes from either:
  * BRIEFING_MODE=template — string templates, zero LLM calls (Option A), or
  * BRIEFING_MODE=llm      — ONE structured OpenAI chat.completions call
                             (Option B). Any failure falls back to templates,
                             so the pipeline never breaks (C1).
"""
import datetime
import json
import os
import time

import requests

from logconfig import get_logger

BANDS = ("critical", "important", "quickwin", "waiting")
URGENCIES = ("critical", "high", "normal")

CAPS = {"critical": 6, "important": 5, "quickwin": 5, "waiting": 4}

OPENAI_URL = "https://api.openai.com/v1/chat/completions"
OPENAI_TIMEOUT = int(os.environ.get("OPENAI_TIMEOUT", 120))

_logger = get_logger("author_briefing")


def _log(msg):
    _logger.info(msg)


# ------------------------------------------------- deterministic banding ----
def band_ticket(t, today_iso):
    """§8.1 banding rules; None = ticket doesn't make the briefing.

    Blocked-elsewhere tickets (waitingOn customer/internal) never get "critical" —
    an overdue/breached-SLA due date doesn't mean Tom has an action; it means the
    ball is in someone else's court. They fall through to "waiting" instead.
    """
    fl = t.get("flags") or {}
    sla = (t.get("sla") or {}).get("state")
    waiting_on = t.get("waitingOn")
    blocked_elsewhere = waiting_on in ("customer", "internal")
    if not blocked_elsewhere and (sla == "breached" or fl.get("overdue")
                                  or (t.get("duedate") == today_iso)):
        return "critical"
    if waiting_on == "me" and (fl.get("highImpact") or fl.get("dueSoon")
                               or sla == "at_risk"):
        return "important"
    if waiting_on == "me" and fl.get("quickWin"):
        return "quickwin"
    if blocked_elsewhere and (fl.get("stalled") or fl.get("noUpdate3d")
                             or fl.get("overdue") or (sla == "breached")):
        return "waiting"
    return None


def rank_key(t):
    """Same ordering build_data.py applies to waitingMe:
    breached < at_risk < other, needsReply first, most-idle first."""
    sla = (t.get("sla") or {}).get("state")
    lc = t.get("lastComment") or {}
    return (0 if sla == "breached" else 1 if sla == "at_risk" else 2,
            0 if lc.get("needsReply") else 1,
            -(t.get("idleDays") or 0))


def select_candidates(assigned, mentions, followups, today_iso):
    """Deterministically pick + order what goes in the briefing.
    Returns ordered list of ("ticket"|"mention"|"followup", obj, band)."""
    out = {b: [] for b in BANDS}

    # Colleagues blocked on you = critical (§8.1)
    for m in (mentions or {}).get("mentions") or []:
        if m.get("needsReply") and m.get("status") not in ("Done", "Closed", "Resolved"):
            out["critical"].append(("mention", m))
    for fu in (followups or {}).get("items") or []:
        out["critical" if fu.get("urgency") == "high" else "important"].append(("followup", fu))

    tickets = sorted((assigned or {}).get("tickets") or [], key=rank_key)
    for t in tickets:
        # Pending with a reason set = waiting on another team/org, not actionable by Tom.
        if t.get("status") == "Pending" and t.get("pendingReason"):
            continue
        b = band_ticket(t, today_iso)
        if b:
            out[b].append(("ticket", t))

    ordered = []
    for b in BANDS:
        for kind, obj in out[b][:CAPS[b]]:
            ordered.append((kind, obj, b))
    return ordered


def workload_band(actionable):
    return "Heavy" if actionable >= 12 else "Moderate" if actionable >= 5 else "Light"


# ----------------------------------------------------- Option A: template ---
def _ticket_ref(t):
    return {"type": "jira", "label": t.get("key"), "url": t.get("url")}


def _first_name(full):
    return (full or "there").split()[0].split("@")[0].split(".")[0].capitalize()


def _template_priority(kind, obj, band, rank):
    urgency = ("critical" if band == "critical"
               else "high" if band == "important" else "normal")
    if kind == "ticket":
        t = obj
        fl = t.get("flags") or {}
        lc = t.get("lastComment") or {}
        org = t.get("org")
        why_bits = []
        if (t.get("sla") or {}).get("state") == "breached":
            why_bits.append("SLA is breached")
        if fl.get("overdue"):
            why_bits.append("past its due date (%s)" % t.get("duedate"))
        elif fl.get("dueSoon"):
            why_bits.append("due %s" % t.get("duedate"))
        if lc.get("needsReply"):
            why_bits.append("%s asked a question on %s and is waiting on you"
                            % (lc.get("author"), lc.get("date")))
        if fl.get("highImpact") and org:
            why_bits.append("%s is a key account" % org)
        if (t.get("idleDays") or 0) >= 3:
            why_bits.append("no movement for %s days" % t.get("idleDays"))
        why = ("; ".join(why_bits) or "In your queue and actionable today") + "."

        if band == "waiting":
            who = "the customer" if t.get("waitingOn") == "customer" else "the internal owner"
            action = "Nudge %s for an update — idle %s days." % (who, t.get("idleDays"))
        elif lc.get("needsReply"):
            action = "Reply to %s's last comment." % lc.get("author")
        elif band == "quickwin":
            action = "Small clear — do it now and close it out."
        else:
            action = "Progress it today and update the ticket."

        p = {
            "rank": rank, "band": band, "urgency": urgency,
            "title": "%s — %s" % (t.get("key"), t.get("summary")),
            "why": why, "nextAction": action,
            "effort": "~10 min" if band == "quickwin" else "~15 min",
            "refs": [_ticket_ref(t)],
        }
        if lc.get("needsReply") and t.get("waitingOn") == "me":
            p["draft"] = {
                "to": lc.get("author"),
                "body": ("Hi %s,\n\nThanks for the nudge on %s — I'm picking this up "
                         "today and will come back to you by [ETA].\n\nTom"
                         % (_first_name(lc.get("author")), t.get("key"))),
            }
        return p

    if kind == "mention":
        m = obj
        return {
            "rank": rank, "band": band, "urgency": urgency,
            "title": "%s — %s: %s is waiting on your answer"
                     % (m.get("key"), m.get("summary"), m.get("mentionedBy")),
            "why": "%s @mentioned you on %s: “%s”"
                   % (m.get("mentionedBy"), m.get("mentionDate"),
                      (m.get("snippet") or "")[:120]),
            "nextAction": "Answer %s's comment so they can move on."
                          % m.get("mentionedBy"),
            "effort": "~10 min",
            "refs": [{"type": "jira", "label": m.get("key"), "url": m.get("url")}],
            "draft": {
                "to": m.get("mentionedBy"),
                "body": ("Hi %s,\n\n[answer to your question on %s]\n\nTom"
                         % (_first_name(m.get("mentionedBy")), m.get("key"))),
            },
        }

    fu = obj  # followup
    return {
        "rank": rank, "band": band, "urgency": urgency,
        "title": "Slack — %s: %s" % (fu.get("fromName"), fu.get("need")),
        "why": "%s messaged you on %s and hasn't had a reply yet."
               % (fu.get("fromName"), (fu.get("date") or "")[:10]),
        "nextAction": "Reply to %s in Slack." % fu.get("fromName"),
        "effort": "~10 min",
        "refs": [{"type": "slack",
                  "label": "%s — Slack" % fu.get("fromName"),
                  "url": fu.get("permalink")}],
        "draft": {
            "to": fu.get("fromName"),
            "body": "Hi %s,\n\nOn this — [answer]. Sorry for the wait.\n\nTom"
                    % _first_name(fu.get("fromName")),
        },
    }


def template_briefing(assigned, mentions, followups, today_iso):
    counts = (assigned or {}).get("counts") or {}
    total = (assigned or {}).get("total") or 0
    ordered = select_candidates(assigned, mentions, followups, today_iso)
    priorities = [_template_priority(kind, obj, band, i + 1)
                  for i, (kind, obj, band) in enumerate(ordered)]

    bits = ["%s tickets in your queue and <b>%s sit with you</b>."
            % (total, counts.get("waitingMe", 0))]
    if counts.get("slaBreached"):
        bits.append("<b>%s SLA breached</b>." % counts["slaBreached"])
    if counts.get("overdue"):
        bits.append("%s overdue." % counts["overdue"])
    fu_total = (followups or {}).get("total") or 0
    if fu_total:
        bits.append("%s Slack follow-up%s waiting on a reply."
                    % (fu_total, "" if fu_total == 1 else "s"))
    bits.append("Workload: %s." % workload_band(counts.get("waitingMe", 0)))

    top3 = [{"label": p["title"], "ref": p["refs"][0]} for p in priorities[:3]]
    return {"lede": " ".join(bits), "top3": top3, "priorities": priorities}


# ------------------------------------------------ Option B: OpenAI (1 call) -
BRIEFING_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "lede": {"type": "string",
                 "description": "1-2 sentences, <b>..</b> HTML bold allowed"},
        "top3": {"type": "array",
                 "items": {"type": "object", "additionalProperties": False,
                           "properties": {
                               "label": {"type": "string"},
                               "ref": {"type": "object", "additionalProperties": False,
                                       "properties": {
                                           "type": {"type": "string",
                                                    "enum": ["jira", "slack", "src"]},
                                           "label": {"type": "string"},
                                           "url": {"type": "string"}},
                                       "required": ["type", "label", "url"]}},
                           "required": ["label", "ref"]}},
        "priorities": {"type": "array",
                       "items": {"type": "object", "additionalProperties": False,
                                 "properties": {
                                     "rank": {"type": "integer"},
                                     "band": {"type": "string", "enum": list(BANDS)},
                                     "urgency": {"type": "string", "enum": list(URGENCIES)},
                                     "title": {"type": "string"},
                                     "why": {"type": "string"},
                                     "nextAction": {"type": "string"},
                                     "effort": {"type": "string"},
                                     "refs": {"type": "array",
                                              "items": {"type": "object",
                                                        "additionalProperties": False,
                                                        "properties": {
                                                            "type": {"type": "string",
                                                                     "enum": ["jira", "slack", "src"]},
                                                            "label": {"type": "string"},
                                                            "url": {"type": "string"}},
                                                        "required": ["type", "label", "url"]}},
                                     "draft": {"anyOf": [
                                         {"type": "null"},
                                         {"type": "object", "additionalProperties": False,
                                          "properties": {"to": {"type": "string"},
                                                         "body": {"type": "string"}},
                                          "required": ["to", "body"]}]}},
                                 "required": ["rank", "band", "urgency", "title", "why",
                                              "nextAction", "effort", "refs", "draft"]}},
    },
    "required": ["lede", "top3", "priorities"],
}

SYSTEM_PROMPT = """You are writing the morning briefing for Tom Dootson, Product Service Manager at Sorted (a delivery-tech company). You get his enriched Jira queue, Jira @mentions and unanswered Slack messages as JSON, plus a pre-computed candidate list that fixes which items appear, in which band, in what order.

Rules — non-negotiable:
- Use ONLY the items in `candidates`, in the given order, with the given band. One priority per candidate; rank = its position (1..N).
- Bands: critical = SLA breached / overdue / colleague blocked on you / due today; important = finish today; quickwin = <10-20 min clears; waiting = blocked on customer/dev, action is a nudge.
- urgency: "critical" for critical band, "high" for important, else "normal".
- refs: use ONLY urls that appear in the input data. Never invent a URL or ticket key.
- title: concise, lead with the ticket key where there is one.
- why: 1-2 grounded sentences citing the actual facts (SLA state, dates, who asked what, idle days).
- nextAction: one concrete instruction Tom can do today.
- effort: like "~10 min" / "~15 min" / "~30 min".
- draft: ONLY for customer/colleague-facing replies — short, warm, plain-English, signed "Tom". Ground it in the real question asked; use [placeholders] for anything you can't know (ETAs, answers). Otherwise set draft to null.
- lede: 1-2 punchy sentences summarising the day (may use <b>..</b>), citing real numbers from `counts`.
- top3: the three most important moves of the day, each pointing at a real ref.
Write naturally — a sharp chief-of-staff, not a robot."""


def _llm_context(assigned, mentions, followups, candidates, today_iso):
    def trim_ticket(t):
        fl = t.get("flags") or {}
        return {"key": t.get("key"), "summary": t.get("summary"),
                "status": t.get("status"), "priority": t.get("priority"),
                "org": t.get("org"), "url": t.get("url"),
                "duedate": t.get("duedate"), "ageDays": t.get("ageDays"),
                "idleDays": t.get("idleDays"),
                "sla": (t.get("sla") or {}).get("state"),
                "waitingOn": t.get("waitingOn"),
                "flags": [k for k, v in fl.items() if v],
                "lastComment": t.get("lastComment")}

    cand = []
    for kind, obj, band in candidates:
        entry = {"kind": kind, "band": band}
        if kind == "ticket":
            entry["item"] = trim_ticket(obj)
        else:
            entry["item"] = obj
        cand.append(entry)

    return {
        "today": today_iso,
        "counts": (assigned or {}).get("counts"),
        "total": (assigned or {}).get("total"),
        "workload": workload_band(((assigned or {}).get("counts") or {}).get("waitingMe", 0)),
        "candidates": cand,
        "queue": [trim_ticket(t) for t in ((assigned or {}).get("tickets") or [])[:50]],
        "mentions": (mentions or {}).get("mentions") or [],
        "slackFollowups": (followups or {}).get("items") or [],
    }


def llm_briefing(assigned, mentions, followups, today_iso):
    api_key = os.environ.get("OPENAI_API_KEY") or os.environ.get("LLM_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY not set")
    model = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")

    candidates = select_candidates(assigned, mentions, followups, today_iso)
    context = _llm_context(assigned, mentions, followups, candidates, today_iso)

    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
        ],
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "briefing", "strict": True,
                                            "schema": BRIEFING_SCHEMA}},
    }
    payload_bytes = len(json.dumps(body, ensure_ascii=False).encode("utf-8"))
    _logger.info("calling OpenAI model=%s timeout=%ss candidates=%s payload=%sB"
                 % (model, OPENAI_TIMEOUT, len(candidates), payload_bytes))

    start = time.monotonic()
    try:
        r = requests.post(OPENAI_URL, json=body, timeout=OPENAI_TIMEOUT,
                          headers={"Authorization": "Bearer " + api_key,
                                   "Content-Type": "application/json"})
    except requests.exceptions.Timeout:
        elapsed = time.monotonic() - start
        _logger.warning("OpenAI call timed out after %.1fs (limit %ss, model=%s)"
                        % (elapsed, OPENAI_TIMEOUT, model))
        raise
    except requests.exceptions.RequestException:
        elapsed = time.monotonic() - start
        _logger.warning("OpenAI call errored after %.1fs (model=%s)"
                        % (elapsed, model))
        raise
    elapsed = time.monotonic() - start

    if r.status_code != 200:
        _logger.warning("OpenAI call failed after %.1fs: HTTP %s"
                        % (elapsed, r.status_code))
        raise RuntimeError("OpenAI call failed: HTTP %s %s"
                           % (r.status_code, r.text[:300]))

    _logger.info("OpenAI call succeeded in %.1fs (model=%s)" % (elapsed, model))
    content = r.json()["choices"][0]["message"]["content"]
    briefing = json.loads(content)
    return _validate(briefing)


def _validate(b):
    """Belt-and-braces on top of strict structured output."""
    if not isinstance(b, dict) or not b.get("lede") or not b.get("priorities"):
        raise ValueError("LLM briefing missing lede/priorities")
    for i, p in enumerate(b["priorities"]):
        if p.get("band") not in BANDS:
            raise ValueError("bad band: %r" % p.get("band"))
        p["rank"] = i + 1
        if p.get("draft") is None:
            p.pop("draft", None)
    b["top3"] = (b.get("top3") or [])[:3]
    return b


# ------------------------------------------------------------- entrypoint ---
def build(assigned, mentions, followups, today=None):
    today_iso = (today or datetime.date.today()).isoformat()
    mode = os.environ.get("BRIEFING_MODE", "template").lower()
    if mode == "llm":
        try:
            return llm_briefing(assigned, mentions, followups, today_iso)
        except Exception as e:
            _log("LLM briefing failed (%s) — falling back to templates" % e)
    return template_briefing(assigned, mentions, followups, today_iso)
