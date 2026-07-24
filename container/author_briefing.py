#!/usr/bin/env python3
"""briefing.json author (POC_SPEC §8).

Banding + ranking are ALWAYS deterministic (§8.1). The prose (lede / why /
nextAction / drafts) comes from either:
  * BRIEFING_MODE=template — string templates, zero LLM calls (Option A), or
  * BRIEFING_MODE=llm      — ONE structured chat.completions call against
                             either OpenAI or a local Ollama model, per
                             LLM_PROVIDER (Option B). Any failure falls back
                             to templates, so the pipeline never breaks (C1).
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
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://host.docker.internal:11434/v1/chat/completions")
# A 14B+ model on modest local hardware can comfortably exceed OPENAI_TIMEOUT
# for a single briefing call; this only runs once/day so slack is cheap.
OLLAMA_TIMEOUT = int(os.environ.get("OLLAMA_TIMEOUT", 600))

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


def _trim_ticket(t):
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


def _item_ref(kind, obj):
    if kind == "ticket":
        return _ticket_ref(obj)
    if kind == "mention":
        return {"type": "jira", "label": obj.get("key"), "url": obj.get("url")}
    return {"type": "slack", "label": "%s — Slack" % obj.get("fromName"),
            "url": obj.get("permalink")}


def _llm_context(assigned, mentions, followups, candidates, today_iso):
    cand = []
    for kind, obj, band in candidates:
        entry = {"kind": kind, "band": band}
        entry["item"] = _trim_ticket(obj) if kind == "ticket" else obj
        cand.append(entry)

    return {
        "today": today_iso,
        "counts": (assigned or {}).get("counts"),
        "total": (assigned or {}).get("total"),
        "workload": workload_band(((assigned or {}).get("counts") or {}).get("waitingMe", 0)),
        "candidates": cand,
        "queue": [_trim_ticket(t) for t in ((assigned or {}).get("tickets") or [])[:50]],
        "mentions": (mentions or {}).get("mentions") or [],
        "slackFollowups": (followups or {}).get("items") or [],
    }


def _llm_config():
    """Resolve provider/model/endpoint once per briefing run."""
    provider = os.environ.get("LLM_PROVIDER", "openai").lower()
    if provider == "ollama":
        return {
            "provider": "ollama", "url": OLLAMA_URL,
            "model": os.environ.get("OLLAMA_MODEL", "llama3.1:8b-instruct-q8_0"),
            "headers": {"Content-Type": "application/json"},
            "timeout": OLLAMA_TIMEOUT,
            # Ollama's default num_ctx (2048) silently truncates any prompt
            # bigger than that — the model then answers against a truncated
            # fragment instead of the real data. Must be set explicitly.
            "num_ctx": int(os.environ.get("OLLAMA_NUM_CTX", 16384)),
            "label": "Ollama",
        }
    api_key = os.environ.get("OPENAI_API_KEY") or os.environ.get("LLM_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY not set")
    return {
        "provider": "openai", "url": OPENAI_URL,
        "model": os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
        "headers": {"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
        "timeout": OPENAI_TIMEOUT, "num_ctx": None, "label": "OpenAI",
    }


def _chat_json(cfg, system_prompt, user_content, schema_name, schema, label_suffix=""):
    """One structured chat.completions call. Returns the parsed JSON object."""
    body = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_content, ensure_ascii=False)},
        ],
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": schema_name, "strict": True,
                                            "schema": schema}},
    }
    if cfg["provider"] == "ollama":
        body["options"] = {"num_ctx": cfg["num_ctx"]}
    tag = "%s/%s%s" % (cfg["label"], schema_name, (" " + label_suffix) if label_suffix else "")
    payload_bytes = len(json.dumps(body, ensure_ascii=False).encode("utf-8"))
    _logger.info("calling %s model=%s timeout=%ss payload=%sB"
                 % (tag, cfg["model"], cfg["timeout"], payload_bytes))

    start = time.monotonic()
    try:
        r = requests.post(cfg["url"], json=body, timeout=cfg["timeout"], headers=cfg["headers"])
    except requests.exceptions.Timeout:
        elapsed = time.monotonic() - start
        _logger.warning("%s call timed out after %.1fs (limit %ss)" % (tag, elapsed, cfg["timeout"]))
        raise
    except requests.exceptions.RequestException:
        elapsed = time.monotonic() - start
        _logger.warning("%s call errored after %.1fs" % (tag, elapsed))
        raise
    elapsed = time.monotonic() - start

    if r.status_code != 200:
        _logger.warning("%s call failed after %.1fs: HTTP %s" % (tag, elapsed, r.status_code))
        raise RuntimeError("%s call failed: HTTP %s %s" % (tag, r.status_code, r.text[:300]))

    _logger.info("%s call succeeded in %.1fs" % (tag, elapsed))
    content = r.json()["choices"][0]["message"]["content"]
    return json.loads(content)


def llm_briefing(assigned, mentions, followups, today_iso):
    """Option B1: ONE structured call covering the whole briefing."""
    cfg = _llm_config()
    candidates = select_candidates(assigned, mentions, followups, today_iso)
    context = _llm_context(assigned, mentions, followups, candidates, today_iso)
    briefing = _chat_json(cfg, SYSTEM_PROMPT, context, "briefing", BRIEFING_SCHEMA)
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


# ---------------------------------------- Option B2: scoped calls (local) ---
# Smaller local models (e.g. Ollama 8-14B) hold a narrow, single-purpose
# prompt together far better than one big call covering the whole briefing —
# the giant-payload version was seen to cross-contaminate ticket keys between
# unrelated priorities. Each call below sees only the one thing it's writing
# about; band/rank/refs stay 100% deterministic (§8.1), same as Option B1.

LEDE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"lede": {"type": "string"}},
    "required": ["lede"],
}

PRIORITY_TEXT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "title": {"type": "string"},
        "why": {"type": "string"},
        "nextAction": {"type": "string"},
        "effort": {"type": "string"},
        "draft": {"anyOf": [
            {"type": "null"},
            {"type": "object", "additionalProperties": False,
             "properties": {"to": {"type": "string"}, "body": {"type": "string"}},
             "required": ["to", "body"]}]},
    },
    "required": ["title", "why", "nextAction", "effort", "draft"],
}

TOP3_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"top3": BRIEFING_SCHEMA["properties"]["top3"]},
    "required": ["top3"],
}

SLACK_REVIEW_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "outstanding": {"type": "array",
                        "items": {"type": "object", "additionalProperties": False,
                                  "properties": {
                                      "label": {"type": "string"},
                                      "note": {"type": "string"},
                                      "ref": {"type": "object", "additionalProperties": False,
                                              "properties": {
                                                  "type": {"type": "string", "enum": ["slack"]},
                                                  "label": {"type": "string"},
                                                  "url": {"type": "string"}},
                                              "required": ["type", "label", "url"]}},
                                  "required": ["label", "note", "ref"]}},
    },
    "required": ["outstanding"],
}

PRIORITY_ITEM_SYSTEM_PROMPT = """You are writing ONE priority item for Tom Dootson's morning briefing at Sorted (a delivery-tech company). You are given exactly one item — a Jira ticket, a Jira @mention, or an unanswered Slack message — plus the band it has already been placed in. Band and rank are fixed; you are not ranking or banding anything.

Rules — non-negotiable:
- Use ONLY the facts given in `item`. Never invent a URL, ticket key, name, or date.
- title: concise, lead with the ticket key where there is one.
- why: 1-2 grounded sentences citing the actual facts (SLA state, dates, who asked what, idle days).
- nextAction: one concrete instruction Tom can do today.
- effort: like "~10 min" / "~15 min" / "~30 min".
- draft: ONLY for a customer/colleague-facing reply — short, warm, plain-English, signed "Tom". Ground it in the real question asked; use [placeholders] for anything you can't know (ETAs, answers). Otherwise set draft to null.
Write naturally — a sharp chief-of-staff, not a robot."""


def _lede_call(cfg, assigned, followups, today_iso):
    counts = (assigned or {}).get("counts") or {}
    context = {
        "today": today_iso,
        "total": (assigned or {}).get("total"),
        "counts": counts,
        "workload": workload_band(counts.get("waitingMe", 0)),
        "slackFollowupsTotal": (followups or {}).get("total") or 0,
    }
    system = ("Write the 1-2 sentence opening line (\"lede\") of Tom Dootson's morning "
              "briefing at Sorted, a delivery-tech company. Cite real numbers from `counts` "
              "/ `total` / `workload` / `slackFollowupsTotal`. <b>..</b> HTML bold is allowed "
              "for emphasis. No preamble, no description of the JSON — write like a sharp "
              "chief-of-staff opening the day.")
    return _chat_json(cfg, system, context, "lede", LEDE_SCHEMA)["lede"]


def _priority_call(cfg, kind, obj, band, rank, today_iso):
    urgency = "critical" if band == "critical" else "high" if band == "important" else "normal"
    item = _trim_ticket(obj) if kind == "ticket" else obj
    context = {"today": today_iso, "kind": kind, "band": band, "item": item}
    result = _chat_json(cfg, PRIORITY_ITEM_SYSTEM_PROMPT, context, "priority",
                        PRIORITY_TEXT_SCHEMA, label_suffix="%s#%s" % (kind, rank))
    return {
        "rank": rank, "band": band, "urgency": urgency,
        "title": result["title"], "why": result["why"],
        "nextAction": result["nextAction"], "effort": result["effort"],
        "refs": [_item_ref(kind, obj)], "draft": result.get("draft"),
    }


def _top3_call(cfg, priorities, today_iso):
    if not priorities:
        return []
    slim = [{"rank": p["rank"], "band": p["band"], "title": p["title"], "refs": p["refs"]}
            for p in priorities]
    context = {"today": today_iso, "priorities": slim}
    system = ("Pick the 3 most important moves for Tom to make before end of day, from the "
              "`priorities` already written below — do not invent new ones. Order by true "
              "urgency, not just rank. For each pick, `ref` must be copied EXACTLY from that "
              "priority's own `refs` entry — never alter the url or invent a new one.")
    valid_urls = {r["url"] for p in priorities for r in p["refs"]}
    try:
        top3 = _chat_json(cfg, system, context, "top3", TOP3_SCHEMA)["top3"]
    except Exception:
        top3 = []
    if not top3 or any(t.get("ref", {}).get("url") not in valid_urls for t in top3):
        top3 = [{"label": p["title"], "ref": p["refs"][0]} for p in priorities[:3] if p["refs"]]
    return top3


def _slack_review_call(cfg, followups, covered_urls, today_iso):
    items = (followups or {}).get("items") or []
    if not items:
        return []
    context = {
        "today": today_iso,
        "conversations": [{"fromName": fu.get("fromName"), "need": fu.get("need"),
                            "date": (fu.get("date") or "")[:10], "urgency": fu.get("urgency"),
                            "permalink": fu.get("permalink"),
                            "alreadyInBriefing": fu.get("permalink") in covered_urls}
                           for fu in items],
    }
    system = ("Review Tom's unanswered Slack conversations below. Flag any that are still "
              "genuinely outstanding and NOT already covered elsewhere in the briefing "
              "(`alreadyInBriefing: true` means skip it — it's already a priority item). For "
              "each outstanding one, ref.url must be that conversation's own `permalink` and "
              "ref.label its `fromName` — never invent a url. If nothing is outstanding "
              "beyond what's already covered, return an empty list.")
    valid_urls = {c["permalink"] for c in context["conversations"] if c["permalink"]}
    try:
        outstanding = _chat_json(cfg, system, context, "slack_review",
                                 SLACK_REVIEW_SCHEMA)["outstanding"]
    except Exception:
        return []
    return [o for o in outstanding if o.get("ref", {}).get("url") in valid_urls]


def llm_briefing_scoped(assigned, mentions, followups, today_iso):
    """Option B2: one small call per item instead of one giant call."""
    cfg = _llm_config()
    candidates = select_candidates(assigned, mentions, followups, today_iso)

    lede = _lede_call(cfg, assigned, followups, today_iso)
    priorities = [_priority_call(cfg, kind, obj, band, i + 1, today_iso)
                  for i, (kind, obj, band) in enumerate(candidates)]
    top3 = _top3_call(cfg, priorities, today_iso)

    covered_urls = {r["url"] for p in priorities for r in p["refs"]}
    outstanding = _slack_review_call(cfg, followups, covered_urls, today_iso)

    briefing = {"lede": lede, "top3": top3, "priorities": priorities}
    if outstanding:
        briefing["outstandingSlack"] = outstanding
    return _validate(briefing)


# ------------------------------------------------------------- entrypoint ---
def build(assigned, mentions, followups, today=None):
    today_iso = (today or datetime.date.today()).isoformat()
    mode = os.environ.get("BRIEFING_MODE", "template").lower()
    if mode == "llm":
        call_mode = os.environ.get("LLM_CALL_MODE", "auto").lower()
        if call_mode == "auto":
            call_mode = "scoped" if os.environ.get("LLM_PROVIDER", "openai").lower() == "ollama" else "single"
        fn = llm_briefing_scoped if call_mode == "scoped" else llm_briefing
        try:
            return fn(assigned, mentions, followups, today_iso)
        except Exception as e:
            _log("LLM briefing failed (%s) — falling back to templates" % e)
    return template_briefing(assigned, mentions, followups, today_iso)
