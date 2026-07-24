# Daily Review — containerised morning refresh

Implements [POC_SPEC.md](../POC_SPEC.md): a Docker container that rebuilds
`data.js` for the static dashboard every morning at 07:00 Europe/London —
REST only, no Claude agent run. The only (optional) LLM use is **one**
structured OpenAI call for the briefing prose (`BRIEFING_MODE=llm`);
`BRIEFING_MODE=template` runs the whole pipeline with zero LLM calls.

## Layout

| File | Role |
|------|------|
| `orchestrator.py` | sequences the run; owns C1 (never break) + offline sentinels |
| `fetch_jira.py` | Jira REST: assigned queue + mentions (enhanced search, paginated) |
| `fetch_slack.py` | Slack REST: `to:me` / `is:saved`; §9 resolved-detection + handled store |
| `enrich.py` | §6 deterministic rules → `jira_assigned.json` / `jira_mentions.json` |
| `author_briefing.py` | §8 briefing: deterministic banding/ranking; template or one OpenAI call |
| `author_patterns.py` | §8.3 heuristic clusters, no LLM |
| `build_data.py` | assembles staged JSON → `data.js` (C2); resilient, scrubs secrets |
| `verify.js` | §10 sanity + credential-shape check; nonzero exit blocks publish |
| `scheduler.py` / `entrypoint.sh` | `RUN_MODE=once` or `daily` at `REFRESH_TIME` |

## Run

```sh
cp .env.example .env        # fill in ATLASSIAN_API_TOKEN, SLACK_USER_TOKEN, OPENAI_API_KEY
docker compose up -d --build
docker compose logs -f      # watch a run
```

`data.js` is published atomically next to `index.html` (repo root is mounted
as `/out`). One-off run: `docker compose run --rm -e RUN_MODE=once dailyreview`.

## Logs

Every module (`orchestrator`, `scheduler`, `author_briefing`, …) logs through
`logconfig.py` to two places: stderr (`docker compose logs`) and a rotating
file at `container/log/dailyreview.log` on the host (5MB × 5 backups),
mounted via the `dailyreview` service's `./container/log:/app/log` volume so
history survives restarts. Override the in-container path with `LOG_DIR`.

The OpenAI call in `author_briefing.py` (`BRIEFING_MODE=llm`) logs before
each request (model, timeout, candidate count, payload size) and after
(elapsed time, success/timeout/HTTP error) — check `dailyreview.log` for the
`[author_briefing]` lines around a "falling back to templates" message to see
how long the call ran before it failed and whether it was a timeout,
connection error, or bad response. Tune the timeout with `OPENAI_TIMEOUT`
(default 120s).

## Guarantees (spec §2)

- A failing source writes `{"status":"offline","error":…}` and the run
  continues; `build_data.py` marks it OFFLINE and carries last-known-good.
- `data.js` is only replaced after the candidate passes `verify.js`
  (loadable JS, panels+summary present, no credential-shaped strings).
- Publish is an atomic `rename()` — the page can never observe a half-written feed.
- The Slack handled-store (`/app/state/handled.json`, a named volume) stops
  answered follow-ups re-surfacing each morning.
