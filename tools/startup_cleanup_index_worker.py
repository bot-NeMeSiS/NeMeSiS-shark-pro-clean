"""Isolated optional-index prototype. No App import or production entrypoint."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

INDEX = "idx_matches_startup_cleanup"
DDL = "CREATE INDEX IF NOT EXISTS idx_matches_startup_cleanup ON matches(id, home_team, away_team, source)"
ADDRESS_BYTES = 48 * 1024 * 1024
RESERVE_BYTES = 32 * 1024 * 1024
MAX_SECONDS = 2.0


def admit(*, caller_in_transaction, memory_limit, memory_current, free_bytes, remaining):
    if caller_in_transaction:
        return "DEFER_CALLER_TRANSACTION"
    if any(type(n) is not int or n < 0 for n in (memory_limit, memory_current, free_bytes)):
        return "UNKNOWN_CAPACITY"
    if memory_limit - memory_current < ADDRESS_BYTES + RESERVE_BYTES:
        return "MEMORY_NOT_ADMITTED"
    if free_bytes < 128 * 1024 * 1024:
        return "DISK_NOT_ADMITTED"
    if type(remaining) not in (int, float) or not .1 <= remaining <= MAX_SECONDS:
        return "TIME_NOT_ADMITTED"
    return "ADMITTED"


def run_owned(path, *, caller, memory_limit, memory_current, free_bytes, remaining):
    """Caller owns lifecycle and supplies current bounded admission observations."""
    reason = admit(caller_in_transaction=caller.in_transaction,
                   memory_limit=memory_limit, memory_current=memory_current,
                   free_bytes=free_bytes, remaining=remaining)
    if reason != "ADMITTED":
        return {"status": reason}
    if sys.platform != "linux":
        return {"status": "UNSUPPORTED_CONTAINMENT"}
    database = Path(path).resolve(strict=True)
    if not database.is_file():
        return {"status": "INVALID_DATABASE"}
    deadline = time.monotonic() + remaining
    command = [sys.executable, "-I", "-S", str(Path(__file__).resolve()), "--child"]
    request = json.dumps({"path": str(database), "deadline": deadline}) + "\n"
    child = None
    try:
        # No inherited credentials, application initialization, shell or network.
        child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, env={}, close_fds=True)
        out, _ = child.communicate(request.encode(), timeout=max(.001, deadline-time.monotonic()))
        if child.returncode != 0 or len(out) > 1024:
            return {"status": "CHILD_FAILED"}
        result = json.loads(out)
        return result if result in ({"status": "READY"}, {"status": "FALLBACK"}) else {"status": "INVALID_RECEIPT"}
    except subprocess.TimeoutExpired:
        child.kill()
        child.communicate()
        return {"status": "DEADLINE"}
    except (OSError, ValueError):
        return {"status": "CHILD_FAILED"}
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.communicate()


def child_main():
    import resource
    # Limits belong only to this clean, single-use interpreter.
    for kind, limit in ((resource.RLIMIT_AS, ADDRESS_BYTES), (resource.RLIMIT_CORE, 0),
                        (resource.RLIMIT_CPU, 2)):
        soft, hard = resource.getrlimit(kind)
        cap = min([limit] + [n for n in (soft, hard) if n != resource.RLIM_INFINITY])
        resource.setrlimit(kind, (cap, cap))
    raw = sys.stdin.buffer.readline(8193)
    if len(raw) > 8192:
        return {"status": "FALLBACK"}
    request = json.loads(raw)
    deadline = request["deadline"]
    if not time.monotonic() < deadline <= time.monotonic() + MAX_SECONDS:
        return {"status": "FALLBACK"}
    path = Path(request["path"]).resolve(strict=True)
    conn = None
    try:
        conn = sqlite3.connect(path.as_uri()+"?mode=rw", uri=True, timeout=.05, isolation_level=None)
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(DDL)
        conn.execute("COMMIT")
        return {"status": "READY"}
    except (sqlite3.Error, MemoryError, OSError):
        if conn is not None and conn.in_transaction:
            conn.rollback()
        return {"status": "FALLBACK"}
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__" and sys.argv[1:] == ["--child"]:
    try:
        result = child_main()
    except Exception:
        result = {"status": "FALLBACK"}
    print(json.dumps(result), flush=True)
