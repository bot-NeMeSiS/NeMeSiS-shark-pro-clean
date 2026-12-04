"""OWNED normalizer-owner preparation, INACTIVE and not wired to App.

Capacity inputs are still prototype facts, not production admission authority.
No production lifecycle, availability policy or growth bound is adopted here.
"""
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import time
import threading
import weakref

INDEX = "idx_matches_startup_madrid_order"
DDL = "CREATE INDEX IF NOT EXISTS idx_matches_startup_madrid_order ON matches(COALESCE(updated_at, match_date, id) DESC) WHERE COALESCE(kickoff_iso,'')!=''"
ADDRESS_BYTES = 48 * 1024 * 1024
RESERVE_BYTES = 32 * 1024 * 1024
MAX_SECONDS = 2.0

# Local mutex plus an inherited OS lease; neither is a bound on OS latency.
_launch_lock = threading.Lock()
_pending_children = []


def _lease_path():
    # One host/UID-wide slot, not one slot per database or web process.
    # This file is never unlinked: replacing its inode would split exclusion.
    return Path("/tmp") / ("nemesis-startup-index-%d.lock" % os.getuid())


class _ProcessLease:
    def __init__(self, fd):
        self.fd = fd

    def close(self):
        if self.fd is not None:
            fd, self.fd = self.fd, None
            # Do NOT LOCK_UN: the inherited open-file description must continue
            # to hold the lease if a live child outlasts its parent.
            os.close(fd)


def _acquire_process_lease():
    import fcntl
    path = _lease_path()
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        opened = os.fstat(fd)
        if not (stat.S_ISREG(opened.st_mode) and opened.st_uid == os.getuid()
                and opened.st_nlink == 1):
            raise OSError("Invalid startup admission file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        current = path.stat(follow_symlinks=False)
        if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
            raise OSError("Startup admission file replaced")
        return _ProcessLease(fd)
    except BaseException:
        os.close(fd)
        raise


def _release_child_lease(child):
    lease = getattr(child, "_startup_index_lease", None)
    if lease is not None:
        lease.close()
        child._startup_index_lease = None


def _poll(child):
    try:
        return child.poll()
    except OSError:
        return None


def _close_reaped_pipes(child):
    for name in ("stdin", "stdout", "stderr"):
        pipe = getattr(child, name, None)
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass


def _reap_pending():
    """Poll only: retain ownership/admission until exit is actually observed."""
    for child in list(_pending_children):
        if _poll(child) is not None:
            _close_reaped_pipes(child)
            _release_child_lease(child)
            _pending_children.remove(child)
    return not _pending_children


def _stop_or_retain(child):
    if _poll(child) is None:
        try:
            child.kill()
        except OSError:
            pass
    if _poll(child) is None:
        # Never wait past the deadline or pretend kill means reaped/rolled back.
        _pending_children.append(child)
    else:
        _close_reaped_pipes(child)
        _release_child_lease(child)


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
    """Prototype: no caller mutation; unresolved children retain local admission."""
    started = time.monotonic()
    if not _launch_lock.acquire(blocking=False):
        return {"status": "DEFER_LOCAL_WORKER_BUSY"}
    try:
        if not _reap_pending():
            return {"status": "DEFER_UNREAPED_CHILD"}
        return _run_owned(path, caller=caller, memory_limit=memory_limit,
                          memory_current=memory_current, free_bytes=free_bytes,
                          remaining=remaining, started=started)
    finally:
        _launch_lock.release()


def _run_owned(path, *, caller, memory_limit, memory_current, free_bytes, remaining, started):
    reason = admit(caller_in_transaction=caller.in_transaction,
                   memory_limit=memory_limit, memory_current=memory_current,
                   free_bytes=free_bytes, remaining=remaining)
    if reason != "ADMITTED":
        return {"status": reason}
    if sys.platform != "linux":
        return {"status": "UNSUPPORTED_CONTAINMENT"}
    deadline = started + remaining
    child = None
    lease = None
    try:
        lease = _acquire_process_lease()
        if lease is None:
            return {"status": "DEFER_PROCESS_WORKER_BUSY"}
        database = Path(path).resolve(strict=True)
        target_stat = database.stat()
        if not stat.S_ISREG(target_stat.st_mode):
            return {"status": "INVALID_DATABASE"}
        # Path checks are necessary, but launch also requires the source-owned
        # opened object. A matching name must never manufacture provenance.
        main_paths = [row[2] for row in caller.execute("PRAGMA database_list")
                      if row[1] == "main"]
        if len(main_paths) != 1 or not main_paths[0]:
            return {"status": "CALLER_IDENTITY_UNKNOWN"}
        if Path(main_paths[0]).resolve(strict=True) != database:
            return {"status": "CALLER_TARGET_MISMATCH"}
        if time.monotonic() >= deadline:
            return {"status": "DEFER_DEADLINE_BEFORE_LAUNCH"}
        binding = _caller_target_status(caller, target_stat)
        if binding is not None:
            return {"status": binding}
        command = [sys.executable, "-I", "-S", str(Path(__file__).resolve()), "--child"]
        request = json.dumps({"path": str(database), "deadline": deadline,
                              "admission_fd": lease.fd, "admission_path": str(_lease_path()),
                              "target_identity": [target_stat.st_dev, target_stat.st_ino]}) + "\n"
        if time.monotonic() >= deadline:
            # OS resolution may itself overrun; do not launch or claim a hard bound.
            return {"status": "DEFER_DEADLINE_BEFORE_LAUNCH"}
        # No inherited credentials, application initialization, shell or network.
        child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, env={}, close_fds=True,
                                 pass_fds=(lease.fd,))
        child._startup_index_lease = lease
        out, _ = child.communicate(request.encode(), timeout=max(.001, deadline-time.monotonic()))
        if child.returncode != 0 or len(out) > 1024:
            return {"status": "OUTCOME_UNKNOWN"}
        result = json.loads(out)
        return result if result in ({"status": "READY"}, {"status": "FALLBACK"}, {"status": "OUTCOME_UNKNOWN"}) else {"status": "OUTCOME_UNKNOWN"}
    except subprocess.TimeoutExpired:
        return {"status": "OUTCOME_UNKNOWN"}
    except (OSError, ValueError, sqlite3.Error):
        return {"status": "OUTCOME_UNKNOWN" if child is not None else "CHILD_NOT_STARTED"}
    finally:
        if child is not None:
            _stop_or_retain(child)
        elif lease is not None:
            lease.close()


def assert_bootstrap_quiescent():
    """Observe owned pending state and the native lease before traffic.

    This is not a permanent exclusion guarantee or production integration.
    No caller-supplied result, boolean or policy enum proves a child reaped.
    Unknown ownership blocks with the proposed worker-local EXIT1 policy.
    """
    if sys.platform != "linux" or not _launch_lock.acquire(blocking=False):
        raise SystemExit(1)
    lease = None
    try:
        try:
            if not _reap_pending():
                raise SystemExit(1)
            lease = _acquire_process_lease()
            if lease is None:
                raise SystemExit(1)
        except (OSError, ValueError):
            raise SystemExit(1) from None
    finally:
        try:
            if lease is not None:
                try:
                    lease.close()
                except OSError:
                    raise SystemExit(1) from None
        finally:
            _launch_lock.release()


def run_owned_before_traffic(path, **facts):
    """Isolated proposed owner; never called by App or Gunicorn in this tree."""
    try:
        return run_owned(path, **facts)
    finally:
        assert_bootstrap_quiescent()


def _main_lock_candidates(text, pid):
    """Diagnostic primitive, NOT caller authority or permission to launch.
    Default unix SQLite uses [0x40000002, +509] for its main SHARED lock.
    Kernel fdinfo identifies the inode of the already-open object, not its name.
    https://docs.kernel.org/filesystems/proc.html
    https://www.sqlite.org/walformat.html#how_the_various_locks_are_used
    https://github.com/sqlite/sqlite/blob/master/src/os.h
    """
    result = set()
    for line in text.splitlines():
        if not line.startswith("lock:"):
            continue
        fields = line.split()
        if len(fields) != 9 or fields[3] != "ADVISORY":
            return None
        if fields[2] == "FLOCK":
            continue
        if fields[2] != "POSIX" or fields[4] not in {"READ", "WRITE"}:
            return None
        try:
            owner = int(fields[5])
            device = fields[6].split(":")
            if len(device) != 3:
                return None
            major, minor = int(device[0], 16), int(device[1], 16)
            inode = int(device[2])
            start = int(fields[7])
            end = None if fields[8] == "EOF" else int(fields[8])
            if min(major, minor, inode, start) < 0 or (end is not None and end < start):
                return None
        except ValueError:
            return None
        if owner == pid and start <= 0x40000002 and (end is None or end >= 0x40000200 - 1):
            result.add((major, minor, inode))
    return result


def _observe_main_lock_candidates():
    """RO metadata for this PID only. Missing/racy/oversize input is UNKNOWN.
    Never open, duplicate or close a borrowed DB fd, and never read DB content.
    Not wired to admission: default-VFS provenance and ambiguity still need review.
    """
    if sys.platform != "linux":
        return None
    result = set()
    try:
        # Exhausting scandir closes its descriptor even inside a with-block.
        # Inspect while iterating; do not materialize names and then read a
        # now-closed iterator's own fdinfo. Genuine missing input stays UNKNOWN.
        with os.scandir("/proc/self/fdinfo") as entries:
            for index, entry in enumerate(entries):
                if index >= 32:
                    return None
                name = entry.name
                if not name.isdecimal():
                    return None
                with open("/proc/self/fdinfo/" + name, "r", encoding="ascii") as handle:
                    text = handle.read(8193)
                if len(text) > 8192:
                    return None
                observed = _main_lock_candidates(text, os.getpid())
                if observed is None:
                    return None
                result.update(observed)
    except (OSError, UnicodeError):
        return None
    return result


# Experimental source-owned origin, deliberately NOT connected to admission or
# App. A caller-supplied path, attribute, class or boolean is never authority.
_source_origins = weakref.WeakKeyDictionary()
_source_origin_lock = threading.RLock()


class _SourceCaller(sqlite3.Connection):
    def close(self):
        with _source_origin_lock:
            _source_origins.pop(self, None)
        super().close()


def _open_source_caller(path):
    """Owned existing SQLite only; no App callsite yet.

    Pin the supported POSIX-locking VFS via its documented URI parameter;
    arbitrary current/default VFS, URI options and factories are not accepted.
    https://www.sqlite.org/vfs.html
    Capturing provenance requires no preexisting main-lock object and exactly
    one afterward. In default unix WAL this caller itself holds a main lock,
    so that one object is its opened object, even if its pathname was replaced.
    Unknown/ambiguous observation leaves an ordinary usable but unbound caller.
    No borrowed database descriptor is opened, duplicated or closed.
    """
    if sys.platform != "linux":
        raise OSError("Source caller requires supported Linux unix VFS")
    with _source_origin_lock:
        before = _observe_main_lock_candidates()
        uri = Path(path).resolve(strict=True).as_uri() + "?mode=rw&vfs=unix"
        conn = sqlite3.connect(uri, uri=True, timeout=.05, factory=_SourceCaller)
        try:
            # Never change the existing database journal policy during admission.
            wal = conn.execute("PRAGMA journal_mode").fetchone()
            conn.execute("PRAGMA schema_version").fetchone()
            after = _observe_main_lock_candidates()
            if before == set() and wal == ("wal",) and after is not None and len(after) == 1:
                _source_origins[conn] = (os.getpid(), threading.get_ident(), next(iter(after)))
            return conn
        except BaseException:
            conn.close()
            raise


def _source_caller_identity(caller):
    """Return captured opened identity only while origin/lifecycle stay valid.

    Still diagnostic, not launch permission. A future hook must compare this
    identity with the actual target and retain every lifecycle/resource gate.
    """
    if type(caller) is not _SourceCaller or sys.platform != "linux":
        return None
    with _source_origin_lock:
        origin = _source_origins.get(caller)
        if origin is None or origin[:2] != (os.getpid(), threading.get_ident()):
            return None
        try:
            if caller.in_transaction:
                return None
            mode = caller.execute("PRAGMA journal_mode").fetchone()
            # database_manager uses sqlite3.Row; do not require tuple equality
            # or trust an arbitrary custom row factory's fabricated value.
            if type(mode) not in (tuple, sqlite3.Row) or len(mode) != 1 or mode[0] != "wal":
                return None
            current = _observe_main_lock_candidates()
        except sqlite3.Error:
            return None
        return origin[2] if current == {origin[2]} else None


def _caller_target_status(caller, target_stat):
    """Only a source-owned current identity may authorize this exact target.

    This is still an isolated prototype: App and its connection lifecycle have
    not adopted the source-owned constructor. Ordinary callers safely defer.
    """
    identity = _source_caller_identity(caller)
    if identity is None:
        return "CALLER_ORIGIN_UNKNOWN"
    expected = (os.major(target_stat.st_dev), os.minor(target_stat.st_dev), target_stat.st_ino)
    return None if identity == expected else "CALLER_TARGET_MISMATCH"


def _new_target_descriptor(before, after, expected):
    """The clean child's connect must open exactly the pinned main object."""
    new = [identity for fd, identity in after.items() if before.get(fd) != identity]
    return new == [expected]


def _regular_fd_identities():
    entries = os.listdir("/proc/self/fd")
    if len(entries) > 32:
        raise OSError("Unexpected descriptors in isolated child")
    result = {}
    for entry in entries:
        try:
            fd = int(entry)
            observed = os.fstat(fd)
        except (ValueError, OSError):
            # /proc's own directory descriptor has already been closed.
            continue
        if stat.S_ISREG(observed.st_mode):
            result[fd] = (observed.st_dev, observed.st_ino)
    return result


def _open_bound_target(path, expected):
    """Clean child ONLY. Never open/close a DB pin in the caller's process:
    closing an arbitrary DB descriptor could release its SQLite POSIX locks.
    Keep the child pin until after its own SQLite connection is closed.
    """
    if (type(expected) is not list or len(expected) != 2
            or any(type(n) is not int or n < 0 for n in expected)):
        raise OSError("Missing target identity")
    expected = tuple(expected)
    pin = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    conn = None
    try:
        opened = os.fstat(pin)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or (opened.st_dev, opened.st_ino) != expected):
            raise OSError("Target changed before child open")
        before = _regular_fd_identities()
        conn = sqlite3.connect(path.as_uri()+"?mode=rw", uri=True, timeout=.05, isolation_level=None)
        after = _regular_fd_identities()
        current = path.stat(follow_symlinks=False)
        if (not _new_target_descriptor(before, after, expected)
                or (current.st_dev, current.st_ino) != expected):
            raise OSError("SQLite target descriptor is not bound")
        return conn, pin
    except BaseException:
        if conn is not None:
            conn.close()
        os.close(pin)
        raise


def _create_verified_index(conn):
    """Child-owned transaction only; a matching name is not index identity."""
    if not conn.in_transaction:
        return False
    expected = ("matches", DDL.replace(" IF NOT EXISTS", "", 1))
    query = "SELECT tbl_name,sql FROM sqlite_master WHERE type='index' AND name=?"
    before = conn.execute(query, (INDEX,)).fetchone()
    if before is not None and tuple(before) != expected:
        return False
    conn.execute(DDL)
    after = conn.execute(query, (INDEX,)).fetchone()
    return after is not None and tuple(after) == expected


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
    admission_fd = request.get("admission_fd")
    if type(admission_fd) is not int or admission_fd < 0:
        return {"status": "FALLBACK"}
    # The inherited descriptor is intentionally kept open until process exit.
    import fcntl
    lease_stat = os.fstat(admission_fd)
    named_stat = Path(request["admission_path"]).stat(follow_symlinks=False)
    if (not stat.S_ISREG(lease_stat.st_mode) or lease_stat.st_uid != os.getuid()
            or lease_stat.st_nlink != 1
            or (lease_stat.st_dev, lease_stat.st_ino) != (named_stat.st_dev, named_stat.st_ino)):
        return {"status": "FALLBACK"}
    fcntl.flock(admission_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    deadline = request["deadline"]
    if not time.monotonic() < deadline <= time.monotonic() + MAX_SECONDS:
        return {"status": "FALLBACK"}
    path = Path(request["path"]).resolve(strict=True)
    conn = None
    target_pin = None
    commit_started = False
    try:
        conn, target_pin = _open_bound_target(path, request.get("target_identity"))
        if time.monotonic() >= deadline:
            return {"status": "FALLBACK"}
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
        conn.execute("BEGIN IMMEDIATE")
        if not _create_verified_index(conn):
            conn.rollback()
            return {"status": "FALLBACK"}
        commit_started = True
        conn.execute("COMMIT")
        current = path.stat(follow_symlinks=False)
        if (current.st_dev, current.st_ino) != tuple(request["target_identity"]):
            return {"status": "OUTCOME_UNKNOWN"}
        return {"status": "READY"}
    except (sqlite3.Error, MemoryError, OSError):
        if conn is not None and conn.in_transaction:
            conn.rollback()
        return {"status": "OUTCOME_UNKNOWN" if commit_started else "FALLBACK"}
    finally:
        if conn is not None:
            conn.close()
        if target_pin is not None:
            os.close(target_pin)


if __name__ == "__main__" and sys.argv[1:] == ["--child"]:
    try:
        result = child_main()
    except Exception:
        result = {"status": "OUTCOME_UNKNOWN"}
    print(json.dumps(result), flush=True)
