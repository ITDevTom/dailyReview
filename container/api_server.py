#!/usr/bin/env python3
"""dailyreview-api — the control-plane sidecar (ADR002).

Separate service from the scheduler/orchestrator refresh pipeline. Its job
is to be the thing the browser talks to:

  POST /refresh                 kick off an on-demand orchestrator.py run (ADR002)
  GET  /status                  {"status": "idle"|"running", ...}
  GET  /state                   local UI state: completions, dismissals, user tasks (ADR003)
  POST /tasks/<ts>/complete     mark a Slack/user task done, locally only (ADR004)
  POST /tickets/<key>/dismiss   hide a ticket from today's queue, locally only (ADR005)
  POST /tasks                   create a task, with deterministic ticket-overlap matching (ADR006)

It never writes data.js (that stays orchestrator.py -> build_data.py ->
verify.js -> atomic publish, untouched) and never mutates Slack or Jira —
every action here is local UI state in state.db.
"""
import json
import os
import re
import subprocess
import sys
import sqlite3
import threading
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo

import lock
from logconfig import get_logger

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.environ.get("STATE_DIR", "/app/state")
OUT_DIR = os.environ.get("OUT_DIR", "/out")
DB_PATH = os.path.join(STATE_DIR, "state.db")
TZ = ZoneInfo(os.environ.get("TZ", "Europe/London"))
PORT = int(os.environ.get("API_PORT", "8788"))

_logger = get_logger("api_server")


def log(msg):
    _logger.info(msg)


def now_iso():
    return datetime.now(TZ).isoformat()


def today_london():
    return datetime.now(TZ).date().isoformat()


# ------------------------------------------------------------ storage ----
_db_lock = threading.Lock()


def _init_db():
    os.makedirs(STATE_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS task_completions (
        task_ts TEXT PRIMARY KEY,
        completed_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS ticket_dismissals (
        ticket_key TEXT PRIMARY KEY,
        dismissed_at TEXT NOT NULL,
        dismissed_status TEXT
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS user_tasks (
        id TEXT PRIMARY KEY,
        text TEXT NOT NULL,
        due TEXT,
        related_ticket_key TEXT,
        matches_json TEXT,
        created_at TEXT NOT NULL
    )""")
    conn.commit()
    return conn


_conn = _init_db()


def get_state():
    """The full local-state snapshot index.html merges against data.js (ADR003)."""
    with _db_lock:
        completed = [r[0] for r in _conn.execute("SELECT task_ts FROM task_completions")]
        dismissed = {
            r[0]: {"dismissedAt": r[1], "status": r[2]}
            for r in _conn.execute("SELECT ticket_key, dismissed_at, dismissed_status FROM ticket_dismissals")
        }
        user_tasks = []
        for id_, text, due, created_at, matches_json in _conn.execute(
                "SELECT id, text, due, created_at, matches_json FROM user_tasks ORDER BY created_at"):
            user_tasks.append({
                "id": id_, "text": text, "due": due, "createdAt": created_at,
                "matches": json.loads(matches_json) if matches_json else [],
            })
    return {"completedTasks": completed, "dismissedTickets": dismissed, "userTasks": user_tasks}


def complete_task(ts):
    with _db_lock:
        _conn.execute("INSERT OR IGNORE INTO task_completions (task_ts, completed_at) VALUES (?, ?)",
                      (ts, now_iso()))
        _conn.commit()


def dismiss_ticket(key, status):
    with _db_lock:
        _conn.execute(
            "INSERT OR REPLACE INTO ticket_dismissals (ticket_key, dismissed_at, dismissed_status) VALUES (?, ?, ?)",
            (key, today_london(), status))
        _conn.commit()


def create_user_task(text, due, matches):
    task_id = str(uuid.uuid4())
    created_at = now_iso()
    related_key = matches[0]["key"] if matches else None
    with _db_lock:
        _conn.execute(
            "INSERT INTO user_tasks (id, text, due, related_ticket_key, matches_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, text, due, related_key, json.dumps(matches), created_at))
        _conn.commit()
    return {"id": task_id, "text": text, "due": due, "matches": matches, "createdAt": created_at}


# ------------------------------------------------------- ADR006 matching --
TICKET_KEY_RX = re.compile(r"\b([A-Z][A-Z0-9]{1,9}-\d+)\b")


def load_dashboard_data():
    """Parses `window.DASHBOARD_DATA = {...};` out of the published data.js."""
    path = os.path.join(OUT_DIR, "data.js")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    return json.loads(text[text.index("{"):text.rindex("}") + 1])


def find_ticket_matches(text, tickets):
    """Deterministic overlap matching (ADR006 Option 1) — no LLM.

    Matches on an explicit ticket-key mention, or a whole-word mention of
    the ticket's carrier/org. Each is cheap, explainable, and has zero
    marginal cost per task created.
    """
    text_l = (text or "").lower()
    keys_mentioned = {m.group(1).upper() for m in TICKET_KEY_RX.finditer(text or "")}
    matches = []
    for t in tickets:
        key = t.get("key")
        if not key:
            continue
        reasons = []
        if key.upper() in keys_mentioned:
            reasons.append("key")
        for field, reason in (("carrier", "carrier"), ("org", "org")):
            val = (t.get(field) or "").strip()
            if val and re.search(r"\b" + re.escape(val.lower()) + r"\b", text_l):
                reasons.append(reason)
        if reasons:
            matches.append({"key": key, "summary": t.get("summary"), "url": t.get("url"), "matchedOn": reasons})
    return matches


# ------------------------------------------------------- ADR002 refresh --
_run_state_lock = threading.Lock()
_run_state = {"status": "idle", "lastRunAt": None, "lastExit": None}


def _run_refresh_job():
    try:
        with lock.refresh_lock(blocking=False) as acquired:
            if not acquired:
                log("refresh requested but the scheduler's daily run is in flight — skipped")
                return
            rc = subprocess.call([sys.executable, os.path.join(APP_DIR, "orchestrator.py")])
            with _run_state_lock:
                _run_state["lastExit"] = rc
                _run_state["lastRunAt"] = now_iso()
            log("manual refresh exited %s" % rc)
    finally:
        with _run_state_lock:
            _run_state["status"] = "idle"


# --------------------------------------------------------------- HTTP ----
class Handler(BaseHTTPRequestHandler):
    server_version = "DailyReviewAPI/1"

    def log_message(self, fmt, *args):
        log("%s - %s" % (self.address_string(), fmt % args))

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _send_json(self, status, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw or b"{}")
        except ValueError:
            return {}

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/status":
            with _run_state_lock:
                self._send_json(200, dict(_run_state))
            return
        if path == "/state":
            try:
                self._send_json(200, get_state())
            except Exception as e:
                _logger.exception("GET /state failed")
                self._send_json(500, {"error": str(e)})
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        parts = [unquote(p) for p in path.strip("/").split("/") if p]
        try:
            if path == "/refresh":
                self._handle_refresh()
            elif len(parts) == 3 and parts[0] == "tasks" and parts[2] == "complete":
                complete_task(parts[1])
                self._send_json(200, {"ok": True, "ts": parts[1]})
            elif len(parts) == 3 and parts[0] == "tickets" and parts[2] == "dismiss":
                status = self._read_json_body().get("status")
                dismiss_ticket(parts[1], status)
                self._send_json(200, {"ok": True, "key": parts[1], "dismissedAt": today_london()})
            elif path == "/tasks":
                self._handle_task_create()
            else:
                self._send_json(404, {"error": "not found"})
        except Exception as e:
            _logger.exception("POST %s failed" % path)
            self._send_json(500, {"error": str(e)})

    def _handle_refresh(self):
        with _run_state_lock:
            if _run_state["status"] == "running":
                self._send_json(200, {"alreadyRunning": True})
                return
            _run_state["status"] = "running"
        threading.Thread(target=_run_refresh_job, daemon=True).start()
        self._send_json(202, {"started": True})

    def _handle_task_create(self):
        body = self._read_json_body()
        text = (body.get("text") or "").strip()
        due = (body.get("due") or "").strip() or None
        if not text:
            self._send_json(400, {"error": "text is required"})
            return
        tickets = []
        try:
            data = load_dashboard_data()
            tickets = ((data.get("panels") or {}).get("assignedTickets") or {}).get("tickets") or []
        except Exception:
            _logger.exception("could not load data.js for overlap matching — creating task with no matches")
        matches = find_ticket_matches(text, tickets)
        self._send_json(201, create_user_task(text, due, matches))


def main():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log("dailyreview-api listening on :%d" % PORT)
    server.serve_forever()


if __name__ == "__main__":
    main()
