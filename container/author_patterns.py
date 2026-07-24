#!/usr/bin/env python3
"""patterns.json author — heuristic clustering, no LLM (POC_SPEC §8.3).

Emits an array of {title, detail, refs:[{type,label,url}]}:
  * batchable alert clusters (shared summary prefix, e.g. "Carrier Range Red Alert - *")
  * split-across-subtasks (parent + subtasks both in the queue)
  * same-customer clusters (org count >= 2)
  * theme clusters (shared acronym/code token across summaries)
  * possible unsent drafts (Tom wrote a customer-facing reply but the ticket
    wasn't moved to Waiting for customer)
"""
import re
from collections import defaultdict

MAX_PATTERNS = 6
CUSTOMER_FACING_RX = re.compile(r"^\s*(hi|hello|hey|good (morning|afternoon)|thanks|thank you)\b", re.I)
WAITING_CUSTOMER_RX = re.compile(r"waiting for customer", re.I)
ACRONYM_RX = re.compile(r"\b[A-Z][A-Z0-9]{2,}\b")
# tokens that are generic Jira/domain noise, not a theme
ACRONYM_STOP = {"CR", "API", "URL", "SLA", "EOD", "ASAP", "UAT", "DPD", "RMA",
                "PDF", "CSV", "SFTP", "HTTP", "HTTPS", "AWS", "EXPEDITE", "SPIKE"}


def _refs(tickets):
    return [{"type": "jira", "label": t["key"], "url": t["url"]} for t in tickets]


def _keys(tickets):
    return ", ".join(t["key"] for t in tickets)


def _summary_prefix(summary):
    if " - " in summary:
        p = summary.split(" - ")[0].strip()
        if len(p) >= 8:
            return p
    return None


def batchable_clusters(tickets):
    groups = defaultdict(list)
    for t in tickets:
        p = _summary_prefix(t.get("summary") or "")
        if p:
            groups[p].append(t)
    out = []
    for prefix, ts in groups.items():
        if len(ts) < 2:
            continue
        out.append({
            "title": "Batch the %d '%s' tickets" % (len(ts), prefix),
            "detail": "%s share the summary prefix '%s - …' — near-identical work; "
                      "one session likely clears them together." % (_keys(ts), prefix),
            "refs": _refs(ts),
        })
    return sorted(out, key=lambda p: -len(p["refs"]))


def subtask_splits(tickets):
    by_key = {t["key"]: t for t in tickets}
    out = []
    for t in tickets:
        kids = [by_key[k] for k in t.get("subtaskKeys") or [] if k in by_key]
        if not kids:
            continue
        group = [t] + kids
        out.append({
            "title": "%s is split across %d subtask%s in your queue"
                     % (t["key"], len(kids), "" if len(kids) == 1 else "s"),
            "detail": "Parent %s ('%s') and %s are all assigned to you — same piece "
                      "of work; consider working them as one." % (t["key"], t["summary"], _keys(kids)),
            "refs": _refs(group),
        })
    return out


def same_customer_clusters(tickets, already_covered):
    groups = defaultdict(list)
    for t in tickets:
        if t.get("org") and t["key"] not in already_covered:
            groups[t["org"]].append(t)
    out = []
    for org, ts in groups.items():
        if len(ts) < 2:
            continue
        out.append({
            "title": "%d open tickets for %s" % (len(ts), org),
            "detail": "%s are all %s — one customer touchpoint could cover all of "
                      "them and reads far better than %d separate updates."
                      % (_keys(ts), org, len(ts)),
            "refs": _refs(ts),
        })
    return sorted(out, key=lambda p: -len(p["refs"]))


def theme_clusters(tickets, already_covered):
    groups = defaultdict(list)
    for t in tickets:
        if t["key"] in already_covered:
            continue
        seen = set()
        for tok in ACRONYM_RX.findall(t.get("summary") or ""):
            if tok in ACRONYM_STOP or tok == t.get("projectKey") or tok in seen:
                continue
            seen.add(tok)
            groups[tok].append(t)
    out = []
    for tok, ts in groups.items():
        if len(ts) < 2:
            continue
        out.append({
            "title": "'%s' theme across %d tickets" % (tok, len(ts)),
            "detail": "%s all mention '%s' — likely the same underlying theme; "
                      "worth a single pass." % (_keys(ts), tok),
            "refs": _refs(ts),
        })
    return sorted(out, key=lambda p: -len(p["refs"]))


def unsent_drafts(tickets):
    hits = []
    for t in tickets:
        lc = t.get("lastComment") or {}
        if (lc.get("byMe") and CUSTOMER_FACING_RX.search(lc.get("gist") or "")
                and not WAITING_CUSTOMER_RX.search(t.get("status") or "")):
            hits.append(t)
    if not hits:
        return []
    return [{
        "title": "Possible unsent customer replies",
        "detail": "%s each have a customer-facing reply written by Tom, but the "
                  "ticket is still '%s'-style rather than Waiting for customer — "
                  "worth checking those replies actually went out."
                  % (_keys(hits), hits[0].get("status")),
        "refs": _refs(hits),
    }]


def build(assigned):
    tickets = (assigned or {}).get("tickets") or []
    patterns = []
    patterns += unsent_drafts(tickets)
    batch = batchable_clusters(tickets)
    patterns += batch
    covered = {r["label"] for p in patterns for r in p["refs"]}
    patterns += subtask_splits(tickets)
    covered |= {r["label"] for p in patterns for r in p["refs"]}
    patterns += same_customer_clusters(tickets, covered)
    covered |= {r["label"] for p in patterns for r in p["refs"]}
    patterns += theme_clusters(tickets, covered)
    return patterns[:MAX_PATTERNS]
