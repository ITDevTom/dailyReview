"""Shared logging setup — every module gets the same handlers.

Logs go to two places:
  * stderr, unbuffered (what `docker compose logs` already shows), and
  * a rotating file under LOG_DIR (default /app/log/dailyreview.log),
    mounted to the host so history survives container restarts.

get_logger(name) returns a logger that prefixes lines with "[name]",
matching the existing print("[orchestrator] ...") style.
"""
import logging
import logging.handlers
import os

LOG_DIR = os.environ.get("LOG_DIR", "/app/log")
LOG_FILE = os.path.join(LOG_DIR, "dailyreview.log")

_configured = False


def _configure():
    global _configured
    if _configured:
        return
    os.makedirs(LOG_DIR, exist_ok=True)

    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )

    root = logging.getLogger("dailyreview")
    root.setLevel(logging.DEBUG)

    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    root.addHandler(stream)

    file_handler = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)

    root.propagate = False
    _configured = True


def get_logger(name):
    _configure()
    return logging.getLogger("dailyreview." + name)
