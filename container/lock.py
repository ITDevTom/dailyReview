"""Cross-process refresh lock (ADR002).

scheduler.py's daily timer and dailyreview-api's manual /refresh both shell
out to orchestrator.py; this lock is the thing that stops them firing at
the same time. It's a plain flock() on a file in the shared `dailyreview-state`
volume, so it works across the two separate containers/processes without
needing a database or extra service.
"""
import contextlib
import fcntl
import os

LOCK_PATH = os.environ.get("REFRESH_LOCK_PATH", os.path.join(
    os.environ.get("STATE_DIR", "/app/state"), "refresh.lock"))


@contextlib.contextmanager
def refresh_lock(blocking=False):
    """Yields True if the lock was acquired, False if it's already held.

    blocking=True waits for the lock instead of failing fast — used by the
    daily timer, which should still run today rather than skip because a
    manual refresh happened to be in flight.
    """
    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    fh = open(LOCK_PATH, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB))
    except BlockingIOError:
        fh.close()
        yield False
        return
    try:
        yield True
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
