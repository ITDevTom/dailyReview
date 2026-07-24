# Daily Review — Mission Control

A single-page, local **mission-control dashboard** for Tom Dootson's morning triage.
It pulls **real data** from Atlassian (Jira) and Slack, then produces an **analyst-grade
action plan** — not a data dump: SLA-breach and overdue risk, who each ticket is waiting
on, batchable patterns, and ready-to-send draft replies. It leads with a banded
**Today's Priorities** (🔴 Critical / 🟠 Important / 🟢 Quick Wins / ⏳ Waiting) whose
actions cross-reference both tools. Styled in the **Sorted Group brand** — light, clean,
spacious, rounded (Sorted Orange accent; Figtree headings, Open Sans body).

No mocked numbers: every panel is driven by data that was actually returned from
your tools. If a source has nothing to show, the panel says so honestly.

---

## Quick start

```bash
cd ~/Projects/dailyreview
python3 -m http.server 8787          # any static server works
# then open http://127.0.0.1:8787 in a browser
```

Opening `index.html` directly (double-click / `file://`) also works in most
browsers. A tiny web server is just the most reliable way to load `data.js`.

---

## What you're looking at

| Panel | Source | Shows |
|-------|--------|-------|
| **Summary tiles** | both | Open tickets · actionable today · overdue · SLA at-risk · waiting (customer / internal) · workload (Light/Moderate/Heavy) |
| **Today's Priorities** | cross-source | Ranked actions in 🔴 Critical / 🟠 Important / 🟢 Quick Wins / ⏳ Waiting bands; each with *why now*, a **Next action**, an effort estimate, and an expandable **draft reply** |
| **Top 3 Before End of Day** | cross-source | The three highest-leverage things to finish today |
| **Systems Status** | — | Live online/offline state of each source + last sync time |
| **My Assigned Tickets** | Jira | Every unresolved ticket, enriched: customer/org, SLA badge, "last comment by X — needs your reply", links/subtasks, overdue/idle, plus status & priority breakdowns |
| **Triage · Who's It Waiting On** | Jira | Grouped: waiting on you / SLA risk / stalled (10+ working days) / waiting on customer / waiting on another team |
| **Slack Follow-ups** | Slack | Open loops from the last ~2 weeks where someone is waiting on you |
| **Slack · Saved for Later** | Slack | Messages you bookmarked (credential-scrubbed — see below) |
| **Comment Tags** | Jira | Issues where a colleague @mentioned you in a recent comment |
| **Patterns & Batch Opportunities** | Jira | Duplicates, batchable alert clusters, same-customer groupings, and possible unsent draft replies |

The mission clock (top-right) is live. `DATA SYNC` shows when the feed was last
rebuilt; it flips to **STALE** if the data is over 24h old.

---

## How it works

```
index.html   ── render engine (defensive; a bad panel or missing data can't blank the page)
    │  reads
    ▼
data.js      ── window.DASHBOARD_DATA  (the feed; auto-generated — do not hand-edit)
    ▲  built by
    │
container/   ── Dockerised refresh pipeline (REST only, no Claude agent run)
    ├── orchestrator.py    ── sequences the run; never lets a failure break the page
    ├── fetch_jira.py      ── Jira REST: assigned queue + mentions
    ├── fetch_slack.py     ── Slack REST: follow-ups + saved items
    ├── enrich.py          ── SLA/org/last-comment/waiting-on rules → jira_*.json
    ├── author_briefing.py ── banded priorities + top 3 + next actions + drafts
    ├── author_patterns.py ── batch/duplicate/cluster detection, no LLM
    ├── build_data.py      ── assembles staged JSON → data.js (resilient; scrubs secrets)
    ├── verify.js          ── sanity + credential-shape check; blocks a bad publish
    └── scheduler.py / entrypoint.sh ── RUN_MODE=once or daily at REFRESH_TIME
```

Staged JSON (`jira_assigned.json`, `jira_mentions.json`, `slack_followups.json`,
`slack_saved.json`, `briefing.json`, `patterns.json`, `operator.json`) is written to
a Docker volume each run — see `container/README.md` for details.

`build_data.py` **derives** the Triage groups and the summary tiles (actionable /
waiting / SLA-at-risk counts and the Light/Moderate/Heavy workload) from the enriched
`jira_assigned.json`, so those always stay consistent with the queue.

**The page is a dumb, safe renderer.** It only reads `data.js`. All intelligence
(querying sources, cross-referencing, writing the briefing) happens at refresh time,
inside the container.

---

## Refreshing the data

The refresh runs entirely in Docker — no Claude Code session or tokens involved.

```bash
cp .env.example .env        # fill in Atlassian/Slack/OpenAI secrets
docker compose up -d --build   # RUN_MODE=daily refreshes every morning at REFRESH_TIME
docker compose logs -f         # watch a run
```

One-off run without the long-lived scheduler:

```bash
docker compose run --rm -e RUN_MODE=once dailyreview
```

See [container/README.md](container/README.md) for the full pipeline layout,
logging, and guarantees.

---

## Resilience — the page never breaks

This is a hard requirement, enforced in `build_data.py` and the render engine:

- **A failed source is marked OFFLINE**, not omitted. Its badge goes red, its error
  and last-good-sync time are shown, and its **last-known-good data is preserved**.
- `data.js` is written **atomically** and is **always valid JavaScript**, even if
  every source failed on a given run.
- If `data.js` itself is missing or malformed, the page shows a **STANDBY** console
  instead of a blank screen.
- Each panel renders inside its own guard — a fault in one can't take down the others.

You can see this by opening `data.js` and setting a source's `status` to `"offline"`;
the page degrades cleanly to **DEGRADED** and keeps working.

---

## Security note — saved-item scrubbing

Some saved Slack messages contain pasted passwords or tokens. `build_data.py`
(`scrub`/`scrub_saved`) redacts credential-like text before it ever reaches
`data.js`, so secrets are **not rendered and not written to disk**. The Slack
permalink on each saved item still opens the untouched original in Slack.

---

## Data / privacy

All data stays **local** on this machine — no scripts, trackers, or analytics. The
only outbound request is for the Figtree / Open Sans webfonts (Google Fonts); if
you're offline they fall back to system fonts and the page is unaffected. Otherwise
the dashboard only reflects data your Atlassian and Slack accounts already return to you.
