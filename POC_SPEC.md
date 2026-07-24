# Daily Review — Containerised Refresh (POC Build Spec)

> **Purpose of this document.** It is a self-contained build brief for an LLM/engineer to
> implement a Docker container that reproduces the "Daily Review" morning refresh **without a
> Claude Code agent run each morning**. Today the refresh is done by an LLM agent following
> `.claude/skills/refresh-dashboard/SKILL.md`; that costs tokens and is non-deterministic. This
> spec re-expresses the same flow as a deterministic service + (optionally) **one** cheap LLM
> call for the narrative.
>
> **Golden rule inherited from the current system: the dashboard page must NEVER be left broken.**

---

## 1. What we are building

A scheduled container that, every morning (Europe/London), produces a fresh `data.js` for the
existing static dashboard (`index.html`, which is already fully data-driven and self-rendering).

The container's entire job is:

1. **Fetch** from Jira + Slack over REST (no LLM).
2. **Enrich** the raw data with deterministic rules (no LLM).
3. **Author** the briefing + patterns — either from templates (no LLM) or **one** structured LLM call.
4. Write **7 staging JSON files**.
5. Run the **existing** `build_data.py` unchanged to assemble `data.js`.
6. **Verify** the emitted feed, then publish `data.js` next to `index.html`.

### Key reuse decision
`.claude/skills/refresh-dashboard/build_data.py` is **already a pure-Python, zero-LLM assembler**.
It derives triage + summary, ranks tickets, scrubs credentials, handles offline sources with
last-known-good fallback, and writes `data.js` atomically. **Do not rewrite it. Lift it into the
container and keep calling it.** The container only needs to produce the 7 staging files it reads.

---

## 2. Hard constraints (non-negotiable)

| # | Constraint |
|---|-----------|
| C1 | The page must never break. Any source that fails → write its offline sentinel `{"status":"offline","error":"<reason>"}` and continue. `build_data.py` marks it OFFLINE and carries over last-known-good. |
| C2 | Only ever regenerate `data.js` via `build_data.py`. Never hand-write `data.js`. |
| C3 | `data.js` must always be syntactically valid JS, even if every source failed. (build_data.py guarantees this.) |
| C4 | Never render pasted credentials. build_data.py already scrubs saved-Slack text; keep that path. |
| C5 | All timestamps/labels in Europe/London. |
| C6 | The enrichment rules in §6 are the contract — reproduce them exactly; the front-end depends on these field names/values. |

---

## 3. Architecture

```mermaid
flowchart TB
  cron["Cron · 07:00 Europe/London"] --> orch["orchestrator.py"]

  subgraph L1["Layer A — Acquisition + Enrichment (NO LLM)"]
    direction TB
    fj["fetch_jira.py"]
    fs["fetch_slack.py"]
    enr["enrich.py<br/>deterministic rules §6"]
    fj --> enr
    fs --> enr
  end

  subgraph L2["Layer B — Authoring (templates OR 1 cheap LLM call)"]
    direction TB
    brief["author_briefing.py"]
    patt["author_patterns.py"]
  end

  subgraph ASM["Assembler (EXISTING — reuse unchanged)"]
    build["build_data.py"]
  end

  orch --> fj
  orch --> fs
  fj -->|"Jira Cloud REST"| jira[("Atlassian<br/>Jira / JSM")]
  fs -->|"search.messages + conversations.history"| slack[("Slack")]

  enr --> stg["/staging/*.json<br/>(7 files)/"]
  enr --> brief
  enr --> patt
  brief --> stg
  patt --> stg

  stg --> build
  build --> out["data.js<br/>window.DASHBOARD_DATA"]
  build -->|"source failed?"| lkg["carry last-known-good<br/>+ mark OFFLINE"]
  lkg --> out

  out --> verify["verify (node sanity check)"]
  verify --> serve["publish next to index.html"]

  classDef nollm fill:#e8f5e9,stroke:#2e7d32;
  classDef llm fill:#fff3e0,stroke:#e65100;
  classDef existing fill:#e3f2fd,stroke:#1565c0;
  class L1 nollm;
  class L2 llm;
  class ASM,build existing;
```

## 4. Morning run sequence

```mermaid
sequenceDiagram
  autonumber
  participant Cron
  participant Orch as orchestrator.py
  participant Jira as Jira REST
  participant Slack as Slack REST
  participant Enr as enrich.py
  participant Auth as author_*.py
  participant Build as build_data.py
  participant Web as static host

  Cron->>Orch: trigger (07:00 Europe/London)
  Orch->>Jira: JQL assigned queue (fields+comments)
  Orch->>Jira: JQL comment ~ "Tom Dootson" (-30d)
  Orch->>Slack: search to:me after:-14d
  Orch->>Slack: search is:saved
  Orch->>Slack: conversations.history per followup (resolved?)
  Note over Orch,Slack: any call fails → write offline sentinel, keep going (C1)
  Orch->>Enr: raw payloads
  Enr->>Enr: derive sla/flags/waitingOn/lastComment (§6)
  Enr-->>Orch: jira_assigned.json, jira_mentions.json, slack_*.json
  Orch->>Auth: enriched tickets
  Auth-->>Orch: briefing.json, patterns.json
  Orch->>Build: python build_data.py --staging ... --out data.js
  Build-->>Orch: data.js (triage+summary derived, atomic write)
  Orch->>Orch: node verify (panels+summary present)
  Orch->>Web: publish data.js beside index.html
```

---

## 5. External APIs

### 5.1 Atlassian Jira Cloud

- **Site:** `https://sortedgroup.atlassian.net`  **cloudId:** `d007248b-2843-4610-b495-afd81b429515`
- **Owner:** Tom Dootson, accountId `5f3e91cf6db35e0039630ee8`
- **Auth:** Basic auth (`tom.dootson@sorted.com` + API token) **or** OAuth 2.0 bearer.
- **Search endpoint:** `POST /rest/api/3/search/jql` (the enhanced-search endpoint; the old
  `GET /rest/api/3/search` is deprecated). Paginate with `nextPageToken`.
- **Comments:** either request `fields:["comment"]` in the bulk search (cheapest), or per-issue
  `GET /rest/api/3/issue/{key}/comment`.

**Query 1 — assigned queue** (the primary feed):
```
jql:        assignee = currentUser() AND statusCategory != Done ORDER BY priority DESC, updated ASC
maxResults: 100   (paginate if needed)
fields:     summary, status, priority, updated, created, duedate, issuetype, project,
            reporter, assignee, labels, components, comment,
            customfield_10128, customfield_10002, customfield_10078,
            customfield_10111, customfield_10159, customfield_10073, customfield_10329,
            subtasks, issuelinks
```

**Query 2 — comment @mentions:**
```
jql:    comment ~ "Tom Dootson" AND updated >= -30d ORDER BY updated DESC
fields: summary, status, priority, project, comment, customfield_10002
```

**Custom fields (Sorted-specific — must be requested explicitly):**

| Field ID | Meaning | Shape / notes |
|----------|---------|---------------|
| `customfield_10128` | **SLA — time to resolution** | JSM SLA object: `{ongoingCycle?, completedCycles[]}`; each cycle has `breached` (bool) and `remainingTime.millis` (negative = over). |
| `customfield_10002` | **Organisation / customer** | may be string or object; extract display value |
| `customfield_10078` | Pillar (Ship/Track/Carrier/…) | string/option |
| `customfield_10111` | **Pending reason** | option/select; set only when status is "Pending" — means another team/org owns the next action |
| `customfield_10159` | Carrier | option; single carrier this ticket concerns (e.g. "Royal Mail") |
| `customfield_10073` | Environment | option, returned as a list; e.g. "Production" |
| `customfield_10329` | Sentiment | option object `{id, name}`; e.g. "Neutral" |

> Dropped `customfield_10129` (SLA — time to first response) — it was fetched but never
> consumed by `enrich.py`; see `docs/adr/ADR001.md`.

> ⚠️ **SLA nuance:** `ongoingCycle == null` does **not** mean healthy — it means *no active cycle*
> (state `none`). Only `ongoingCycle.breached == true` is a breach.

### 5.2 Slack

- **Auth:** ⚠️ **User token `xoxp-…` with `search:read`.** `search.messages` **cannot** be called
  with a bot token — this is the #1 setup gotcha. `conversations.history`/`conversations.replies`
  need `im:history` / `channels:history` etc. on that same user token.
- **Owner Slack user:** `U018YJT1S7L`

| Call | Query / params | Produces |
|------|----------------|----------|
| `search.messages` | `query = to:@me after:<today-14d>` sort by timestamp | open loops awaiting Tom → `slack_followups.json` |
| `search.messages` | `query = is:saved` (any age, ~20 max) | `slack_saved.json` |
| `conversations.history` | `channel=<dm>`, `oldest=<inbound ts>` | resolved-detection (see §9) |

---

## 6. Deterministic enrichment rules (Layer A — the reusable core)

Put these in a standalone `enrich.py`. Given today = **now in Europe/London**.

**Per-ticket derived fields** (written into each `tickets[]` entry):

```
key, summary, status, statusCategory, priority (or null), issuetype, project, projectKey,
created (YYYY-MM-DD), updated (YYYY-MM-DD), duedate (YYYY-MM-DD or null),
labels[], components[] (names), org (from cf_10002), pillar (cf_10078),
carrier (cf_10159), environment (cf_10073), sentiment (cf_10329),
url = https://sortedgroup.atlassian.net/browse/<key>

ageDays          = today - created                (calendar days)
idleDays         = today - updated                (calendar days; == idleDaysSinceUpdate)
idleWorkingDays  = business days (Mon-Fri) between updated and today

sla:  from customfield_10128.ongoingCycle:
        null                              -> {state:"none",     label:"No active SLA cycle"}
        .breached == true                 -> {state:"breached", label:"SLA breached"}
        .remainingTime.millis < 14400000  -> {state:"at_risk",  label:"SLA due <4h"}   # 4h
        else                              -> {state:"ok",       label:"SLA healthy"}

lastComment (most recent comment, or null):
        {author, date (YYYY-MM-DD), gist (<=180c), byMe (author == "Tom Dootson"), needsReply}
        needsReply = (lastComment exists) AND (author != Tom)
                     AND (body contains "?" OR any of: please/confirm/advise/any update/
                          could you/can you/let me know/thoughts)
        CAVEAT: if author == "Automation for Jira" (bot reminder) -> needsReply = false
                (this means "chase the customer", not "answer a question")

waitingOn:
        status matches /waiting for customer/i                                    -> "customer"
        status matches /waiting for support|ready for development|
                        awaiting implementation|blocked|under investigation|
                        discovery|carrier details|impact/i                        -> "internal"
        else                                                                      -> "me"
        OVERRIDE: if needsReply -> "me"

flags:
        overdue     = duedate != null AND duedate < today
        dueSoon     = duedate != null AND duedate <= today+3
        stalled     = idleWorkingDays >= 10
        noUpdate3d  = idleDays >= 3
        highImpact  = org OR summary matches a KEY_CUSTOMER (see below)
        quickWin    = openSubtasks == 0 AND not blocked AND not overdue
                      AND ( summary looks like small access/reset/rename/small-config
                            OR status in {"Waiting Review","New Submission"} and low-effort )
        blocked     = status/labels indicate blocked

linksCount   = len(issuelinks)
openSubtasks = count(subtasks where status not in {Done, Closed, Resolved})
```

**KEY_CUSTOMER matching (for `highImpact`)** — match on org field *and* summary text, including
carrier-code tokens:
```
Marks & Spencer / M&S            GXO
JD Sports / JD  (code JDIESFS)   Cygnia
The Independent Pharmacy         Mint Velvet
French Connection / FCUK (code FCUK)
```

**Assigned-file top-level shape** (`jira_assigned.json`):
```
{
  source: "jira",
  total, by_status{}, by_priority{}, by_project{},
  stale_count_over_30d,
  counts: { waitingMe, waitingCustomer, waitingInternal, stalled, noUpdate3d,
            overdue, dueSoon, slaBreached, slaAtRisk, highImpact, quickWins },
  tickets: [ ...enriched, sorted by updated DESC... ]
}
```

---

## 7. The 7 staging files (contract for `build_data.py`)

| File | Producer | Notes |
|------|----------|-------|
| `jira_assigned.json` | fetch+enrich | shape above; **primary feed**. On failure → offline sentinel. |
| `jira_mentions.json` | fetch+filter | `{source:"jira_mentions", total, mentions:[{key,summary,status,priority,projectKey,org,mentionedBy,mentionDate,snippet,needsReply,url}]}`. Filter: comment in last 30d by someone ≠ Tom, not "Automation for Jira", and the "Tom Dootson" string is a real mention (not inside a quoted `From:` / `commented:` email header). |
| `slack_followups.json` | fetch+resolve | `{source:"slack_followups", total, items:[{fromName,channel,urgency,need,text,date,permalink}]}` |
| `slack_saved.json` | fetch | `{source:"slack_saved", total, items:[{channel,channelId,fromName,fromId,ts,date,text,permalink}]}`. Text is scrubbed by build_data.py — don't pre-scrub. |
| `briefing.json` | author (§8) | shape in §8 |
| `patterns.json` | author (§8) | array of `{title, detail, refs:[{type,label,url}]}` |
| `operator.json` | static | `{name,role,team,location}` — rarely changes; ship a static file. |

`build_data.py` **derives** `triage` + `summary` from `jira_assigned.json` — you do **not** write those.

---

## 8. Layer B — briefing & patterns (the only judgment)

Everything else is deterministic. This is where you choose how much (if any) LLM to use.

### 8.1 `briefing.json` shape
```
{
  lede: "<1-2 sentences, <b>..</b> HTML bold allowed>",
  top3: [ { label, ref:{type,label,url} } x3 ],
  priorities: [
    { rank(1..N across all bands),
      band: "critical"|"important"|"quickwin"|"waiting",
      urgency: "critical"|"high"|"normal",
      title, why, nextAction, effort: "~15 min",
      refs: [ {type:"jira"|"slack"|"src", label, url} ],
      draft: { to, body } | omit    // only for customer/colleague-facing actions
    }
  ]
}
```
**Banding rules** (deterministic even if prose is templated):
- `critical` = SLA breached / overdue / a colleague blocked on you / due today.
- `important` = finish today (high-impact customer, dueSoon).
- `quickwin` = `<10–20 min` clears (quickWin flag: access/housekeeping, batchable alerts, one-line confirms).
- `waiting` = blocked on customer/dev → action is a nudge.

**Ranking / workload:** reuse the same logic `build_data.py` already applies to `waitingMe`:
sort by `(breached < at_risk < other, needsReply first, most-idle first)`. Workload band:
`actionable >= 12 → Heavy`, `>= 5 → Moderate`, else `Light`.

### 8.2 Two implementation options

**Option A — Zero tokens (templates).** Band + order by rules above; render `why`/`nextAction`/
`draft` from string templates with `[placeholders]` (customer name, ETA). Fully deterministic,
slightly less natural prose. Good enough for a POC.

**Option B — One cheap structured LLM call (recommended for quality).** After enrichment, send the
enriched ticket list + Slack followups to **one** model call (e.g. Claude Haiku) with a JSON schema
matching §8.1, `response_format` = structured output. Stateless, retryable, cacheable. This is a
single request per morning — not an agentic multi-tool run — so cost is a tiny fraction of today's
flow. Draft replies come back grounded in the real data.

> Recommendation: build **Option A first** (proves the pipeline is fully deterministic and free),
> then layer **Option B** behind a flag for nicer narrative + drafts.

### 8.3 `patterns.json` — heuristic clustering (no LLM needed)
Detect and emit:
- **Batchable alert clusters** — group by summary prefix / label (e.g. `Carrier Range Red Alert - *`).
- **Split-across-subtasks** — parent + its subtasks (same work).
- **Same-customer clusters** — group by `org` where count >= 2.
- **LOAF / theme clusters** — shared phrase in summary.
- **Possible unsent drafts** — `lastComment.byMe == true` AND comment looks customer-facing AND
  status is NOT "Waiting for customer" (i.e. a reply was drafted but the ticket wasn't moved).

---

## 9. Follow-up "resolved?" detection (replaces today's manual eyeball)

Today the agent just reads the search-result context and guesses whether Tom replied. Do it
deterministically instead:

1. For each inbound `to:me` message, call `conversations.history` on that channel with
   `oldest = <message ts>`.
2. If Tom's user id `U018YJT1S7L` appears in any message **after** that ts → treat as **resolved**,
   drop from followups.
3. Persist a tiny `{channelId: last_handled_ts}` store between runs so answered items don't
   re-surface each morning.

(For threaded messages use `conversations.replies` with the thread `ts`.)

---

## 10. Output contract — `data.js`

`build_data.py` emits exactly:
```
window.DASHBOARD_DATA = {
  generatedAt, generatedAtLabel,
  operator: {name, role, team, location},
  sources: { jira:{label,status,lastSync,error}, slack:{...} },   // status: "online"|"offline"
  briefing,                     // from briefing.json (or last-known-good)
  summary:  { totalAssigned, actionableToday, waitingCustomer, waitingInternal, slaAtRisk, workload },
  triage:   { waitingMe[], waitingCustomer[], waitingInternal[], stalled[], slaRisk[] },
  patterns, // from patterns.json
  panels:   { assignedTickets, mentions, slackFollowups, slackSaved }
}
```
`index.html` loads it via `<script src="data.js">` and self-renders — **no fetch, no framework**.
The container just drops `data.js` beside `index.html`.

**Verify step (must pass before publish):**
```
node -e "global.window={};require('./data.js');var d=window.DASHBOARD_DATA;
if(!d||!d.panels||!d.summary)throw new Error('bad feed');
console.log('OK',Object.keys(d.sources).map(k=>k+':'+d.sources[k].status).join(' '),
'| actionable',d.summary.actionableToday,'| workload',d.summary.workload)"
```

---

## 11. Config & secrets

| Var | Purpose |
|-----|---------|
| `ATLASSIAN_EMAIL` / `ATLASSIAN_API_TOKEN` | Jira Basic auth (or OAuth client creds) |
| `ATLASSIAN_CLOUD_ID` | `d007248b-2843-4610-b495-afd81b429515` |
| `SLACK_USER_TOKEN` | `xoxp-…` with `search:read` + history scopes (⚠️ not a bot token) |
| `TZ` | `Europe/London` |
| `OUT_DIR` | where `index.html` + `data.js` are served from |
| `LLM_API_KEY` | only if using Option B briefing |
| `BRIEFING_MODE` | `template` (Option A) or `llm` (Option B) |

---

## 12. Suggested module layout

```
container/
  orchestrator.py        # sequences the run; owns C1 (never break) + offline sentinels
  fetch_jira.py          # REST: assigned queue + mentions (+ comments); pagination
  fetch_slack.py         # REST: search to:me / is:saved; conversations.history resolve
  enrich.py              # §6 deterministic rules -> jira_assigned.json (+ mentions)
  author_briefing.py     # §8: template (A) or single structured LLM call (B)
  author_patterns.py     # §8.3 heuristic clusters
  build_data.py          # COPIED UNCHANGED from .claude/skills/refresh-dashboard/
  state/handled.json     # follow-up dedupe store (§9)
  staging/               # the 7 files build_data.py reads
  Dockerfile             # python3 + node (for verify); cron or external scheduler
```

Run each morning:
```
python orchestrator.py            # writes staging/*.json
python build_data.py --staging staging --out $OUT_DIR/data.js
node verify.js                    # the §10 check; nonzero exit blocks publish
```

---

## 13. Gotchas / non-obvious

1. **Slack search needs a user token.** Bot tokens 403 on `search.messages`.
2. **SLA `ongoingCycle: null` ≠ healthy** — it's `none` (no active cycle). Only `.breached` is a breach.
3. **"Automation for Jira" comments falsely trip `needsReply`** — treat as chase-the-customer.
4. **Priority null / "Unassigned" is valid** in CO/SIR/CAB projects — don't treat as an error.
5. **The token-limit file-shuffling you may see referenced in the skill is a Claude-context artifact.**
   A container paging REST straight into memory/DB has none of it — ignore that machinery.
6. **Carrier codes hide brand tokens** — `FCUK`→French Connection, `JDIESFS`→JD — for `highImpact`.
7. **Credential scrubbing already lives in `build_data.py`** — feed it raw saved text; don't duplicate.
8. **Idempotent + resilient:** any single source failing must still yield a valid `data.js` with the
   other sources fresh and the failed one showing last-known-good + an OFFLINE badge.

---

## 14a. Control-plane sidecar — `dailyreview-api` (post-POC, ADR002–006)

Everything in §1–14 above describes the read-only refresh pipeline and is
**unchanged** by what follows — `build_data.py` is still the only writer of
`data.js`, and the constraints in §2 (C1–C6) still apply exactly as written.

`dailyreview-api` (`container/api_server.py`) is a second, independent
service added later that gives the browser a way to act instead of only
read: on-demand refresh, marking a task/ticket done for today, and creating
tasks with deterministic ticket-overlap matching. It reads `data.js` (for
matching) but never writes it, and owns a separate local store
(`state.db`, SQLite) that `build_data.py` never reads or writes. The two are
combined only client-side, in `index.html`.

Full rationale, options considered, and the API surface are in
[docs/adr/ADR002.md](docs/adr/ADR002.md) through
[docs/adr/ADR006.md](docs/adr/ADR006.md) and
[container/README.md](container/README.md#control-plane-api-dailyreview-api-adr002-006) —
not duplicated here, since this document's contract (§7, §10) is exactly
what stays fixed while the sidecar evolves.

---

## 14b. Multi-page navigation — deferred (ADR007)

A longer-term direction ("overview page + drill-down pages") was scoped in
[docs/adr/ADR007.md](docs/adr/ADR007.md) and deliberately left **deferred**
— options are documented there but nothing has been decided or built. This
spec's single-page contract (`index.html` reads `data.js`) still fully
describes the current app.

---

## 15. Acceptance criteria

- [ ] Cold run with all creds valid → `data.js` with `jira:online slack:online`, non-zero `actionableToday`, a workload band, ≥1 briefing priority, ≥1 pattern; `node` verify passes.
- [ ] Kill Jira creds → run still produces valid `data.js`; `jira:offline` with last-known-good panels; page renders.
- [ ] Kill Slack creds → same, `slack:offline`.
- [ ] Enrichment output for a known ticket matches §6 rules field-for-field (SLA state, flags, waitingOn, needsReply).
- [ ] A followup that Tom has since replied to in Slack does **not** appear in `slack_followups.json` (§9).
- [ ] No credential-shaped text ever appears in `data.js`.
- [ ] `BRIEFING_MODE=template` runs with **zero** LLM calls end-to-end.
```
