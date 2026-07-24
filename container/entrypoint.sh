#!/bin/sh
# RUN_MODE=once  -> single refresh then exit (use host cron / external scheduler)
# RUN_MODE=daily -> stay up, refresh every day at REFRESH_TIME (Europe/London)
set -e
MODE="${RUN_MODE:-once}"
if [ "$MODE" = "daily" ]; then
  exec python /app/scheduler.py
else
  exec python /app/orchestrator.py
fi
