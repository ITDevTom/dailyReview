#!/usr/bin/env python3
"""JSM Ops on-call schedule + team alerts (no LLM).

Auth: Basic (ATLASSIAN_EMAIL + ATLASSIAN_API_TOKEN) — same creds as fetch_jira.py.
Base: https://api.atlassian.com/jsm/ops/api/{ATLASSIAN_CLOUD_ID}

The dashboard refreshes once a morning (§POC_SPEC refresh window ~07:00), but a
schedule can hand off mid-day (e.g. out-of-hours -> in-hours at 09:00). Asking
"who's on call right now" at fetch time would freeze on whoever held the
overnight rotation and never show the incoming day-shift responder. Instead we
compute each rotation's today's time-window from its timeRestriction (mirrors
Sorted's Bumblebee AtlassianOnCallClient) and probe the on-calls endpoint once
per window, so the box can show the full handoff sequence for today.
"""
import os
from datetime import datetime, timedelta

import requests

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

SITE = os.environ.get("ATLASSIAN_SITE", "https://sortedgroup.atlassian.net").rstrip("/")
CLOUD_ID = os.environ.get("ATLASSIAN_CLOUD_ID")
SCHEDULE_ID = os.environ.get("ATLASSIAN_SCHEDULE_ID")
TEAM_ID = os.environ.get("ATLASSIAN_TEAM_ID")

TIMEOUT = 30
ALERT_LIMIT = 10
MAX_WINDOWS = 4  # today's handoffs; plenty even for an hourly rotation

DAY_INDEX = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
             "friday": 4, "saturday": 5, "sunday": 6}

_user_cache = {}


def _auth():
    email = os.environ.get("ATLASSIAN_EMAIL")
    token = os.environ.get("ATLASSIAN_API_TOKEN")
    if not email or not token:
        raise RuntimeError("ATLASSIAN_EMAIL / ATLASSIAN_API_TOKEN not set")
    return (email, token)


def _api_base():
    if not CLOUD_ID:
        raise RuntimeError("ATLASSIAN_CLOUD_ID not set")
    return "https://api.atlassian.com/jsm/ops/api/%s" % CLOUD_ID


def _get(path, params=None):
    r = requests.get(_api_base() + path, auth=_auth(), timeout=TIMEOUT,
                      headers={"Accept": "application/json"}, params=params)
    if r.status_code != 200:
        raise RuntimeError("JSM ops request failed: GET %s HTTP %s %s"
                           % (path, r.status_code, r.text[:300]))
    return r.json()


def _user_name(account_id):
    if not account_id:
        return "Unassigned"
    if account_id in _user_cache:
        return _user_cache[account_id]
    name = account_id
    try:
        r = requests.get(SITE + "/rest/api/3/user", auth=_auth(), timeout=TIMEOUT,
                          headers={"Accept": "application/json"},
                          params={"accountId": account_id})
        if r.status_code == 200:
            name = r.json().get("displayName") or account_id
    except requests.RequestException:
        pass
    _user_cache[account_id] = name
    return name


def _parse_datetime(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _windows_for_restriction(rotation_name, rotation_start, rotation_end, restriction, now_local, tz):
    start_day = DAY_INDEX.get(str(restriction.get("startDay") or "").lower())
    end_day = DAY_INDEX.get(str(restriction.get("endDay") or "").lower())
    if start_day is None or end_day is None:
        return []
    start_hour = int(restriction.get("startHour", 0))
    start_min = int(restriction.get("startMin", 0))
    end_hour = int(restriction.get("endHour", 0))
    end_min = int(restriction.get("endMin", 0))

    windows = []
    for offset in range(0, 8):  # this week's occurrence of each weekday restriction
        anchor_date = now_local.date() - timedelta(days=offset)
        if anchor_date.weekday() != start_day:
            continue

        start_dt = datetime(anchor_date.year, anchor_date.month, anchor_date.day,
                            start_hour, start_min, tzinfo=tz)
        day_delta = (end_day - start_day) % 7
        end_anchor = anchor_date + timedelta(days=day_delta)
        end_dt = datetime(end_anchor.year, end_anchor.month, end_anchor.day,
                          end_hour, end_min, tzinfo=tz)
        if day_delta == 0 and end_dt <= start_dt:
            end_dt += timedelta(days=1)

        if rotation_start and end_dt <= rotation_start.astimezone(tz):
            continue
        if rotation_end and start_dt >= rotation_end.astimezone(tz):
            continue

        clipped_start = max(start_dt, now_local)
        clipped_end = end_dt
        if rotation_start:
            clipped_start = max(clipped_start, rotation_start.astimezone(tz))
        if rotation_end:
            clipped_end = min(clipped_end, rotation_end.astimezone(tz))
        if clipped_start >= clipped_end:
            continue

        windows.append({"rotationName": rotation_name, "starts_at": clipped_start, "ends_at": clipped_end})
    return windows


def _iter_rotation_windows(schedule, now_local, tz):
    rotations = schedule.get("rotations") or []
    windows = []
    for rotation in rotations:
        if not isinstance(rotation, dict):
            continue
        name = rotation.get("name") or "On call"
        rotation_start = _parse_datetime(rotation.get("startDate"))
        rotation_end = _parse_datetime(rotation.get("endDate"))
        restriction = rotation.get("timeRestriction") or {}
        for r in restriction.get("restrictions") or []:
            if isinstance(r, dict):
                windows.extend(_windows_for_restriction(
                    name, rotation_start, rotation_end, r, now_local, tz))

    windows.sort(key=lambda w: w["starts_at"])
    deduped, seen = [], set()
    for w in windows:
        key = (w["rotationName"], w["starts_at"], w["ends_at"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(w)
    return deduped[:MAX_WINDOWS]


def _participant_name(payload):
    data = payload.get("data", payload)
    entries = data if isinstance(data, list) else (
        data.get("onCallParticipants") or data.get("participants") or [])
    entries = [e for e in entries if isinstance(e, dict)]
    if not entries:
        return None
    participant = next((e for e in entries if str(e.get("type", "")).lower() == "user"), entries[0])
    acc_id = participant.get("id")
    return _user_name(acc_id) if str(participant.get("type", "")).lower() == "user" else acc_id


def fetch_team_alerts(limit=ALERT_LIMIT):
    """Open/acked alerts routed to ATLASSIAN_TEAM_ID. Returns ([...], overflow_count)."""
    if not TEAM_ID:
        return [], 0
    payload = _get("/v1/alerts", params={"size": 100, "sort": "insertedAt", "order": "desc"})
    values = payload.get("values") or []
    matched = []
    for a in values:
        if not isinstance(a, dict):
            continue
        status = a.get("status")
        if status not in ("open", "acked"):
            continue
        responders = a.get("responders") or []
        if not any(isinstance(r, dict) and r.get("type") == "team" and r.get("id") == TEAM_ID
                   for r in responders):
            continue
        alert_id = a.get("id") or ""
        tiny_id = a.get("tinyId")
        ref = tiny_id or alert_id
        matched.append({
            "id": alert_id,
            "tinyId": tiny_id,
            "title": a.get("message") or ref or "Untitled alert",
            "status": status,
            "owner": a.get("owner") or "Unassigned",
            "url": (SITE + "/jira/ops/alerts/" + ref) if ref else None,
        })
    overflow = max(len(matched) - limit, 0)
    return matched[:limit], overflow


def fetch_oncall():
    """Return {scheduleName, timezone, windows: [today's handoffs], alerts, alertOverflowCount}."""
    if not SCHEDULE_ID:
        raise RuntimeError("ATLASSIAN_SCHEDULE_ID not set")
    if ZoneInfo is None:
        raise RuntimeError("zoneinfo unavailable (Python 3.9+ required)")

    schedule = _get("/v1/schedules/%s" % SCHEDULE_ID)
    tz_name = schedule.get("timezone") or "Europe/London"
    tz = ZoneInfo(tz_name)
    now_local = datetime.now(tz)

    windows = []
    for raw in _iter_rotation_windows(schedule, now_local, tz):
        probe_time = min(raw["starts_at"] + timedelta(seconds=1), raw["ends_at"] - timedelta(seconds=1))
        payload = _get("/v1/schedules/%s/on-calls" % SCHEDULE_ID,
                       params={"flat": "false", "date": probe_time.isoformat()})
        name = _participant_name(payload)
        if not name:
            continue
        windows.append({
            "rotationName": raw["rotationName"],
            "responderName": name,
            "startsAt": raw["starts_at"].isoformat(),
            "endsAt": raw["ends_at"].isoformat(),
            "active": raw["starts_at"] <= now_local < raw["ends_at"],
        })

    alerts, overflow = fetch_team_alerts()

    return {
        "source": "oncall",
        "scheduleName": schedule.get("name") or SCHEDULE_ID,
        "timezone": tz_name,
        "windows": windows,
        "alerts": alerts,
        "alertOverflowCount": overflow,
    }
