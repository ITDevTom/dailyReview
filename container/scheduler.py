#!/usr/bin/env python3
"""Daily scheduler — runs the orchestrator every morning at REFRESH_TIME
(Europe/London). Used when RUN_MODE=daily; with RUN_MODE=once the container
runs the orchestrator a single time and exits (for an external scheduler).

A failed run never kills the scheduler — the next morning still fires.
"""
import datetime
import os
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

import lock
from logconfig import get_logger

TZ = ZoneInfo(os.environ.get("TZ", "Europe/London"))
APP_DIR = os.path.dirname(os.path.abspath(__file__))

_logger = get_logger("scheduler")


def log(msg):
    _logger.info(msg)


def refresh_time():
    raw = os.environ.get("REFRESH_TIME", "07:00")
    try:
        hh, mm = raw.split(":")
        return int(hh), int(mm)
    except ValueError:
        log("bad REFRESH_TIME %r — using 07:00" % raw)
        return 7, 0


def run_once():
    # Blocking: if dailyreview-api's manual /refresh is mid-run, wait for it
    # rather than skip today's scheduled refresh (ADR002).
    with lock.refresh_lock(blocking=True):
        rc = subprocess.call([sys.executable, os.path.join(APP_DIR, "orchestrator.py")])
        log("orchestrator exited %s" % rc)


def main():
    hh, mm = refresh_time()
    if os.environ.get("RUN_ON_START", "true").lower() in ("1", "true", "yes"):
        log("RUN_ON_START — running refresh now")
        run_once()
    while True:
        now = datetime.datetime.now(TZ)
        target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if target <= now:
            target += datetime.timedelta(days=1)
        wait = (target - now).total_seconds()
        log("next refresh at %s (%.0f min)" % (target.isoformat(), wait / 60))
        time.sleep(wait)
        run_once()


if __name__ == "__main__":
    main()
