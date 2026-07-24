#!/usr/bin/env python3
"""Daily Review morning refresh — orchestrator (POC_SPEC §4, §12).

Sequences: fetch (Jira + Slack) -> enrich -> author -> build_data.py ->
node verify -> publish. Owns constraint C1: the page must NEVER be left
broken. Any source that fails gets an offline sentinel and the run continues;
build_data.py then carries last-known-good for that source. The published
data.js is only replaced after the freshly-built candidate passes verify.

Exit code: 0 = published (possibly with offline sources); nonzero = build or
verify failed and the existing data.js was left untouched.
"""
import json
import os
import subprocess
import sys

from logconfig import get_logger

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STAGING = os.environ.get("STAGING_DIR", os.path.join(APP_DIR, "staging"))
OUT_DIR = os.environ.get("OUT_DIR", "/out")

_logger = get_logger("orchestrator")


def log(msg):
    _logger.info(msg)


def write_json(name, obj):
    path = os.path.join(STAGING, name)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def sentinel(name, err):
    """C1: a failed source writes {"status":"offline"} and the run continues."""
    reason = str(err)[:300] or "unknown error"
    log("OFFLINE %s: %s" % (name, reason))
    write_json(name, {"status": "offline", "error": reason})


def main():
    os.makedirs(STAGING, exist_ok=True)
    import enrich  # noqa: E402 (needs env at import time)
    import fetch_jira
    import fetch_oncall
    import fetch_slack
    import author_briefing
    import author_patterns

    today = enrich.today_london()
    log("run start — today=%s briefing_mode=%s"
        % (today, os.environ.get("BRIEFING_MODE", "template")))

    # ---- operator.json (static, §7) ----
    try:
        with open(os.path.join(APP_DIR, "operator.json"), encoding="utf-8") as f:
            write_json("operator.json", json.load(f))
    except Exception as e:
        sentinel("operator.json", e)

    # ---- Jira: assigned queue (primary feed) ----
    assigned = None
    try:
        assigned = enrich.enrich_assigned(fetch_jira.fetch_assigned(), today)
        write_json("jira_assigned.json", assigned)
        log("jira_assigned: %s tickets" % assigned["total"])
    except Exception as e:
        _logger.exception("unhandled exception")
        sentinel("jira_assigned.json", e)

    # ---- Jira: @mentions ----
    mentions = None
    try:
        mentions = enrich.enrich_mentions(fetch_jira.fetch_mentions(), today)
        write_json("jira_mentions.json", mentions)
        log("jira_mentions: %s" % mentions["total"])
    except Exception as e:
        sentinel("jira_mentions.json", e)

    # ---- Jira: on-call rota + team alerts ----
    try:
        oncall = fetch_oncall.fetch_oncall()
        write_json("oncall.json", oncall)
        log("oncall: %s on shift, %s alerts" % (len(oncall.get("current") or []), len(oncall.get("alerts") or [])))
    except Exception as e:
        sentinel("oncall.json", e)

    # ---- Slack: follow-ups (with §9 resolved-detection) + saved ----
    followups = None
    try:
        followups = fetch_slack.fetch_followups(today)
        write_json("slack_followups.json", followups)
        log("slack_followups: %s" % followups["total"])
    except Exception as e:
        sentinel("slack_followups.json", e)
    try:
        saved = fetch_slack.fetch_saved()
        write_json("slack_saved.json", saved)  # scrubbed later by build_data (C4)
        log("slack_saved: %s" % saved["total"])
    except Exception as e:
        sentinel("slack_saved.json", e)
    try:
        tasks = fetch_slack.fetch_tasks(today)
        write_json("slack_tasks.json", tasks)
        log("slack_tasks: %s" % tasks["total"])
    except Exception as e:
        sentinel("slack_tasks.json", e)

    # ---- Authoring (only meaningful when the primary feed is fresh) ----
    if assigned:
        try:
            briefing = author_briefing.build(assigned, mentions, followups, today)
            write_json("briefing.json", briefing)
            log("briefing: %s priorities" % len(briefing.get("priorities") or []))
        except Exception as e:
            _logger.exception("unhandled exception")
            sentinel("briefing.json", e)
        try:
            patterns = author_patterns.build(assigned)
            write_json("patterns.json", patterns)
            log("patterns: %s" % len(patterns))
        except Exception as e:
            sentinel("patterns.json", e)
    else:
        # Stale prose over fresh-looking prose about old data: force
        # build_data to carry last-known-good briefing/patterns.
        sentinel("briefing.json", "jira offline — briefing not regenerated")
        sentinel("patterns.json", "jira offline — patterns not regenerated")

    # ---- Assemble (existing build_data.py, unchanged — C2) ----
    os.makedirs(OUT_DIR, exist_ok=True)
    published = os.path.join(OUT_DIR, "data.js")
    candidate = os.path.join(OUT_DIR, "data.js.new")
    rc = subprocess.call([sys.executable, os.path.join(APP_DIR, "build_data.py"),
                          "--staging", STAGING, "--out", candidate,
                          "--prev", published])
    if rc != 0:
        log("FATAL: build_data.py exited %s — existing data.js untouched" % rc)
        return rc

    # ---- Verify, then publish atomically (§10) ----
    rc = subprocess.call(["node", os.path.join(APP_DIR, "verify.js"), candidate])
    if rc != 0:
        log("FATAL: verify failed — existing data.js untouched")
        try:
            os.unlink(candidate)
        except OSError:
            pass
        return rc

    os.replace(candidate, published)
    log("published %s" % published)
    return 0


if __name__ == "__main__":
    sys.exit(main())
