#!/usr/bin/env python3
"""Assemble data.js for the Daily Review mission-control dashboard.

Reads staged source JSON (produced by the refresh-dashboard skill) and emits a
syntactically-valid data.js that index.html consumes.

Resilient by design — the page must NEVER break:
  * A missing / unreadable / offline-flagged source is marked OFFLINE and its
    last-known-good panel data is carried over from the previous data.js.
  * data.js is written atomically and is ALWAYS valid JavaScript, even when
    every input is missing.

A source is considered OFFLINE if its staged file is absent, is not valid JSON,
or contains {"status":"offline"} or an "error" key (this is how the skill signals
a failed live query without having to delete anything).

Usage:
  build_data.py --staging <dir> --out <path/to/data.js> [--prev <path>]
"""
import argparse
import datetime
import json
import os
import re
import sys
import tempfile

# --- credential scrubbing for raw saved-message text -------------------------
# Saved Slack messages sometimes contain pasted passwords / tokens. Never render
# those on the dashboard (or into screenshots). The permalink still opens the
# original in Slack, so nothing is lost.
_SECRET_KW = re.compile(r'(password|passwd|passcode|pwd|secret|api[\s_-]?key|access[\s_-]?token|auth[\s_-]?token|credential)', re.I)
# A "token" = an 8–40 char run mixing letters/digits with a password-style symbol
# (% * $). Slack entity refs (<#C…>, <@U…>) and URL-encoded params use #/!/&/= and
# are deliberately excluded to avoid masking legitimate references.
_TOKEN = re.compile(r'(?<![\w/@.:%$*-])(?=[^\s]*\d)(?=[^\s]*[%*$])[A-Za-z0-9%*$]{8,40}(?![\w/@.:%$*-])')


def scrub(text):
    """Redact credential-like content from a free-text string."""
    if not text:
        return text
    if _SECRET_KW.search(text):
        return "\U0001F512 [saved credential — hidden; open in Slack]"
    return _TOKEN.sub("••••••", text)


def scrub_saved(saved):
    """Return the saved-items object with each item's text scrubbed."""
    if isinstance(saved, dict) and isinstance(saved.get("items"), list):
        for it in saved["items"]:
            if isinstance(it, dict) and "text" in it:
                it["text"] = scrub(it.get("text"))
    return saved

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("Europe/London")
except Exception:
    _TZ = None


def now_parts():
    dt = datetime.datetime.now(_TZ) if _TZ else datetime.datetime.now()
    label = dt.strftime("%d %b %Y · %H:%M %Z").strip()
    return dt.isoformat(), label


def load_json(path):
    """Return (data, ok, err). ok=False if missing / unreadable / flagged offline."""
    if not path or not os.path.exists(path):
        return None, False, "no data staged (source did not report in)"
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception as e:
        return None, False, "unreadable staged data: %s" % e
    if isinstance(d, dict) and (d.get("status") == "offline" or d.get("error")):
        return d, False, d.get("error") or "source reported offline"
    return d, True, None


def load_prev(path):
    """Extract the previous DASHBOARD_DATA object from an existing data.js (best effort)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            txt = f.read()
        i, j = txt.index("{"), txt.rindex("}")
        return json.loads(txt[i:j + 1])
    except Exception:
        return None


def prev_sync(prev, key):
    try:
        return prev.get("sources", {}).get(key, {}).get("lastSync")
    except Exception:
        return None


def derive_analysis(assigned):
    """Compute triage groups + summary from the enriched assigned-tickets object."""
    tickets = (assigned or {}).get("tickets") or []

    def mini(t):
        sla = t.get("sla") or {}
        lc = t.get("lastComment") or {}
        return {"key": t.get("key"), "summary": t.get("summary"), "status": t.get("status"),
                "org": t.get("org"), "url": t.get("url"),
                "slaState": sla.get("state"), "slaLabel": sla.get("label"),
                "idleDays": t.get("idleDays"), "needsReply": lc.get("needsReply")}

    tg = {"waitingMe": [], "waitingCustomer": [], "waitingInternal": [], "stalled": [], "slaRisk": []}
    for t in tickets:
        w = t.get("waitingOn")
        if w == "me":
            tg["waitingMe"].append(mini(t))
        elif w == "customer":
            tg["waitingCustomer"].append(mini(t))
        elif w == "internal":
            tg["waitingInternal"].append(mini(t))
        fl = t.get("flags") or {}
        if fl.get("stalled"):
            tg["stalled"].append(mini(t))
        if (t.get("sla") or {}).get("state") in ("breached", "at_risk"):
            tg["slaRisk"].append(mini(t))

    def rank_me(m):
        s = m.get("slaState")
        return (0 if s == "breached" else 1 if s == "at_risk" else 2,
                0 if m.get("needsReply") else 1,
                -(m.get("idleDays") or 0))
    tg["waitingMe"].sort(key=rank_me)
    tg["slaRisk"].sort(key=lambda m: 0 if m.get("slaState") == "breached" else 1)

    actionable = len(tg["waitingMe"])
    workload = "Heavy" if actionable >= 12 else "Moderate" if actionable >= 5 else "Light"
    summary = {
        "totalAssigned": (assigned or {}).get("total"),
        "actionableToday": actionable,
        "waitingCustomer": len(tg["waitingCustomer"]),
        "waitingInternal": len(tg["waitingInternal"]),
        "slaAtRisk": len(tg["slaRisk"]),
        "workload": workload,
    }
    return tg, summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--staging", required=True, help="directory of staged source JSON")
    ap.add_argument("--out", required=True, help="path to data.js to write")
    ap.add_argument("--prev", default=None, help="previous data.js for last-known-good (defaults to --out)")
    args = ap.parse_args()

    S = args.staging
    prev = load_prev(args.prev or args.out) or {}
    prev_panels = prev.get("panels", {}) if isinstance(prev, dict) else {}

    iso, label = now_parts()

    assigned, a_ok, a_err = load_json(os.path.join(S, "jira_assigned.json"))
    mentions, m_ok, _     = load_json(os.path.join(S, "jira_mentions.json"))
    slack,    s_ok, s_err = load_json(os.path.join(S, "slack_followups.json"))
    saved,    sv_ok, _    = load_json(os.path.join(S, "slack_saved.json"))
    tasks,    tk_ok, tk_err = load_json(os.path.join(S, "slack_tasks.json"))
    briefing, b_ok, _     = load_json(os.path.join(S, "briefing.json"))
    patterns, p_ok, _     = load_json(os.path.join(S, "patterns.json"))
    operator, _,    _     = load_json(os.path.join(S, "operator.json"))
    oncall,   o_ok, o_err = load_json(os.path.join(S, "oncall.json"))

    sources, panels = {}, {}
    empty_mentions = {"source": "jira_mentions", "total": 0, "mentions": []}

    # ---------------- JIRA (assigned queue is the primary feed) ----------------
    if a_ok:
        panels["assignedTickets"] = assigned
        panels["mentions"] = mentions if m_ok else (prev_panels.get("mentions") or empty_mentions)
        sources["jira"] = {"label": "Jira · Atlassian", "status": "online", "lastSync": label, "error": None}
    else:
        if prev_panels.get("assignedTickets"):
            panels["assignedTickets"] = prev_panels["assignedTickets"]
        if prev_panels.get("mentions"):
            panels["mentions"] = prev_panels["mentions"]
        sources["jira"] = {"label": "Jira · Atlassian", "status": "offline",
                            "lastSync": prev_sync(prev, "jira"), "error": a_err or "Jira query failed"}

    # ---------------- SLACK (follow-ups + saved) ----------------
    empty_saved = {"source": "slack_saved", "total": 0, "items": []}
    if s_ok:
        panels["slackFollowups"] = slack
        panels["slackSaved"] = scrub_saved(saved) if sv_ok else (prev_panels.get("slackSaved") or empty_saved)
        sources["slack"] = {"label": "Slack", "status": "online", "lastSync": label, "error": None}
    else:
        if prev_panels.get("slackFollowups"):
            panels["slackFollowups"] = prev_panels["slackFollowups"]
        if prev_panels.get("slackSaved"):
            panels["slackSaved"] = prev_panels["slackSaved"]
        sources["slack"] = {"label": "Slack", "status": "offline",
                            "lastSync": prev_sync(prev, "slack"), "error": s_err or "Slack query failed"}

    # ---------------- SLACK · SELF-NOTED TASKS ----------------
    empty_tasks = {"source": "slack_tasks", "total": 0, "items": []}
    if tk_ok:
        panels["tasks"] = tasks
        sources["tasks"] = {"label": "Slack · Tasks", "status": "online", "lastSync": label, "error": None}
    else:
        panels["tasks"] = prev_panels.get("tasks") or empty_tasks
        sources["tasks"] = {"label": "Slack · Tasks", "status": "offline",
                            "lastSync": prev_sync(prev, "tasks"), "error": tk_err or "Task query failed"}

    # ---------------- JIRA ALERTS (on-call rota + team alerts) ----------------
    if o_ok:
        panels["oncall"] = oncall
        sources["oncall"] = {"label": "Jira · Alerts", "status": "online", "lastSync": label, "error": None}
    else:
        if prev_panels.get("oncall"):
            panels["oncall"] = prev_panels["oncall"]
        sources["oncall"] = {"label": "Jira · Alerts", "status": "offline",
                              "lastSync": prev_sync(prev, "oncall"), "error": o_err or "On-call query failed"}

    # ---------------- derived analysis (triage + summary) + patterns ----------------
    if a_ok:
        triage, summary = derive_analysis(assigned)
        patterns_out = patterns if p_ok else (prev.get("patterns") or [])
    else:
        triage = prev.get("triage")
        summary = prev.get("summary")
        patterns_out = prev.get("patterns") or []

    data = {
        "generatedAt": iso,
        "generatedAtLabel": label,
        "operator": operator or prev.get("operator") or {"name": "Tom Dootson", "role": "Product Service Manager"},
        "sources": sources,
        "briefing": briefing if b_ok else prev.get("briefing"),
        "summary": summary,
        "triage": triage,
        "patterns": patterns_out,
        "panels": panels,
    }

    payload = ("// Daily Review — data feed. Auto-generated by the refresh-dashboard skill.\n"
               "// Do not edit by hand; run /refresh-dashboard to regenerate.\n"
               "window.DASHBOARD_DATA = " + json.dumps(data, ensure_ascii=False, indent=2) + ";\n")

    out_dir = os.path.dirname(os.path.abspath(args.out))
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out_dir, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, args.out)  # atomic
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise

    # ---- human-readable summary to stdout ----
    print("[build_data] wrote", args.out)
    for k, v in sources.items():
        line = "  %-6s %s" % (k, v["status"].upper())
        if v.get("error"):
            line += "  (%s)" % v["error"]
        print(line)
    print("  tickets :", (panels.get("assignedTickets") or {}).get("total"))
    print("  mentions:", (panels.get("mentions") or {}).get("total"))
    print("  slack   :", (panels.get("slackFollowups") or {}).get("total"), "follow-ups /",
          (panels.get("slackSaved") or {}).get("total"), "saved /",
          (panels.get("tasks") or {}).get("total"), "tasks")
    oc = panels.get("oncall") or {}
    print("  oncall  :", len(oc.get("windows") or []), "windows today /", len(oc.get("alerts") or []), "alerts")
    if summary:
        print("  triage  : actionable=%s waitCust=%s waitInt=%s slaRisk=%s workload=%s" % (
            summary.get("actionableToday"), summary.get("waitingCustomer"),
            summary.get("waitingInternal"), summary.get("slaAtRisk"), summary.get("workload")))
    print("  patterns:", len(patterns_out or []))
    return 0


if __name__ == "__main__":
    sys.exit(main())
