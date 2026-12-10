"""Data Vault, backup and ownership helpers for NeMeSiS SHARK PRO."""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import shutil
import sqlite3
import stat
import tempfile
import time
import uuid
from contextlib import closing
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from engines.backup_staging import (BackupInProgress, backup_directory_lock,
                                    new_workspace, recover_abandoned_workspaces,
                                    remove_workspace)

CRITICAL_TABLES = [
    "users", "matches", "picks", "favorites", "api_sync_runs",
    "match_snapshots", "odds_memory_snapshots", "live_memory_snapshots",
    "market_forecast_snapshots",
    "pick_decisions", "pick_discards", "telegram_delivery_memory",
    "team_identity_cache", "data_memory_errors", "persistent_cache",
    "pick_grading_results", "pick_grading_runs", "telegram_queue",
]

_BACKUP_DIAGNOSTIC_EVENTS: ContextVar[list | None] = ContextVar(
    "backup_diagnostic_events", default=None
)
_BACKUP_DIAGNOSTIC_EVENT_LIMIT = 32


_BACKUP_SNAPSHOT_PROGRESS: ContextVar[dict | None] = ContextVar(
    "backup_snapshot_progress", default=None
)
_SNAPSHOT_METRIC_MAX = (1 << 63) - 1
_SNAPSHOT_COUNT_FIELDS = (
    "callbacks", "sqlite_ok", "sqlite_done", "sqlite_busy", "sqlite_locked",
    "sqlite_other", "remaining_increases",
)
_SNAPSHOT_PAGE_FIELDS = ("first_remaining_pages", "last_remaining_pages", "total_pages")


def _new_snapshot_progress() -> dict:
    return {**dict.fromkeys(_SNAPSHOT_COUNT_FIELDS, 0),
            "last_status": "UNOBSERVED", "pin_fallback": "NONE"}


def _note_snapshot_progress(metrics: dict, status_code, remaining, total) -> None:
    """Aggregate native callbacks only; never log per page or infer a restart."""
    statuses = {sqlite3.SQLITE_OK: ("SQLITE_OK", "sqlite_ok"),
                sqlite3.SQLITE_DONE: ("SQLITE_DONE", "sqlite_done"),
                sqlite3.SQLITE_BUSY: ("SQLITE_BUSY", "sqlite_busy"),
                sqlite3.SQLITE_LOCKED: ("SQLITE_LOCKED", "sqlite_locked")}
    label, counter = statuses.get(status_code, ("OTHER", "sqlite_other")) if type(status_code) is int else ("OTHER", "sqlite_other")
    metrics["callbacks"] = min(_SNAPSHOT_METRIC_MAX, metrics["callbacks"] + 1)
    metrics[counter] = min(_SNAPSHOT_METRIC_MAX, metrics[counter] + 1)
    metrics["last_status"] = label
    # BUSY/LOCKED callbacks may report sentinel page values. They do not
    # establish that zero pages remain or that any copy has completed.
    if label not in {"SQLITE_OK", "SQLITE_DONE"}:
        return
    if type(remaining) is not int or type(total) is not int or not 0 <= remaining <= total <= _SNAPSHOT_METRIC_MAX:
        return
    previous = metrics.get("last_remaining_pages")
    if previous is not None and remaining > previous:
        metrics["remaining_increases"] = min(_SNAPSHOT_METRIC_MAX, metrics["remaining_increases"] + 1)
    metrics.setdefault("first_remaining_pages", remaining)
    metrics.update(last_remaining_pages=remaining, total_pages=total)


def _snapshot_progress_report(metrics) -> dict:
    """Copy a constant-size allowlist; no SQL, filenames or exception text."""
    if not isinstance(metrics, dict):
        return {}
    result = {}
    for key in (*_SNAPSHOT_COUNT_FIELDS, *_SNAPSHOT_PAGE_FIELDS):
        value = metrics.get(key)
        if type(value) is int and 0 <= value <= _SNAPSHOT_METRIC_MAX:
            result[key] = value
    for key in ("source_wal", "wal_snapshot_pinned_for_copy"):
        if type(metrics.get(key)) is bool:
            result[key] = metrics[key]
    status = metrics.get("last_status")
    if type(status) is str and status in {"UNOBSERVED", "SQLITE_OK", "SQLITE_DONE", "SQLITE_BUSY", "SQLITE_LOCKED", "OTHER"}:
        result["last_status"] = status
    fallback = metrics.get("pin_fallback")
    if type(fallback) is str and fallback in {"NONE", "BUSY", "LOCKED", "JOURNAL_CHANGED"}:
        result["pin_fallback"] = fallback
    return result

OWNERSHIP = {
    "users": "user_personal_data",
    "favorites": "user_personal_data",
    "matches": "external_api",
    "odds_memory_snapshots": "external_api",
    "match_snapshots": "external_api",
    "live_memory_snapshots": "external_api",
    "team_identity_cache": "external_api",
    "picks": "internal",
    "pick_decisions": "internal",
    "pick_discards": "internal",
    "pick_grading_results": "derived",
    "pick_grading_runs": "derived",
    "market_forecast_snapshots": "derived",
    "telegram_delivery_memory": "system_log",
    "telegram_queue": "system_log",
    "api_sync_runs": "system_log",
    "data_memory_errors": "system_log",
    "persistent_cache": "system_cache",
}


def now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")


def _check_backup_deadline(deadline, facts=None):
    """Cooperative boundary only; an in-flight OS call is not forcibly stopped."""
    if deadline is not None and (type(deadline) not in (int, float)
            or not math.isfinite(deadline) or deadline <= 0):
        raise ValueError("invalid_absolute_backup_deadline")
    if deadline is not None and time.monotonic() >= deadline:
        error = sqlite3.OperationalError("backup_snapshot_timeout")
        if facts is not None:
            error.backup_progress = dict(facts)
        raise error


def sha256_file(path: str | Path, *, deadline: float | None = None) -> str:
    _check_backup_deadline(deadline)
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            if deadline is not None and time.monotonic() >= deadline:
                raise sqlite3.OperationalError("backup_snapshot_timeout")
            h.update(chunk)
    _check_backup_deadline(deadline)
    return h.hexdigest()


def _emit_backup_stage(stage: str, status: str, *, started_at: float | None = None,
                       error_type: str = "", error_code: str = "",
                       snapshot_bytes: int | None = None,
                       compact_snapshot_bytes: int | None = None,
                       required_bytes: int | None = None,
                       free_before: int | None = None,
                       free_bytes: int | None = None,
                       reusable_page_bytes: int | None = None,
                       reason_code: str = "", snapshot_progress: dict | None = None) -> None:
    """Write low-cardinality backup timing without paths, data, or secrets."""
    event = {"event": "data_backup_stage", "stage": str(stage), "status": str(status)}
    if started_at is not None:
        event["duration_ms"] = max(0, int((time.monotonic() - started_at) * 1000))
    if error_type:
        event["error_type"] = str(error_type)[:48]
    if error_code and error_code.startswith("SQLITE_") and error_code.replace("_", "").isalnum():
        event["error_code"] = error_code[:48]
    for key, value in (
        ("snapshot_bytes", snapshot_bytes),
        ("compact_snapshot_bytes", compact_snapshot_bytes),
        ("required_bytes", required_bytes),
        ("free_before", free_before),
        ("free_bytes", free_bytes),
        ("reusable_page_bytes", reusable_page_bytes),
    ):
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            event[key] = value
    if reason_code and reason_code.replace("_", "").isalnum() and reason_code.upper() == reason_code:
        event["reason_code"] = reason_code[:48]
    progress_report = _snapshot_progress_report(snapshot_progress)
    if stage == "SNAPSHOT" and progress_report:
        event["snapshot_progress"] = progress_report
    collector = _BACKUP_DIAGNOSTIC_EVENTS.get()
    if collector is not None and status != "started":
        collector.append(dict(event))
        if len(collector) > _BACKUP_DIAGNOSTIC_EVENT_LIMIT:
            del collector[:-_BACKUP_DIAGNOSTIC_EVENT_LIMIT]
    print(json.dumps(event, ensure_ascii=True, sort_keys=True), flush=True)


def _run_backup_diagnostic_stage(stage: str, operation):
    """Time a backup preflight operation without logging its inputs or result."""
    started_at = time.monotonic()
    _emit_backup_stage(stage, "started")
    try:
        result = operation()
    except Exception as exc:
        _emit_backup_stage(
            stage,
            "failed",
            started_at=started_at,
            error_type=type(exc).__name__,
            error_code=getattr(exc, "sqlite_errorname", ""),
        )
        raise
    _emit_backup_stage(stage, "finished", started_at=started_at)
    return result


def _backup_error_type(exc: Exception, *, deadline: float | None = None) -> str:
    """Classify SQLite progress-handler interrupts as the expired deadline."""
    if "timeout" in str(exc).lower():
        return "BACKUP_TIMEOUT"
    if (getattr(exc, "sqlite_errorname", "") == "SQLITE_INTERRUPT"
            and deadline is not None and time.monotonic() >= deadline):
        return "BACKUP_TIMEOUT"
    return type(exc).__name__


def backup_dir(default_root: str | Path) -> Path:
    configured = os.getenv("DATA_BACKUP_DIR")
    if configured:
        return Path(configured)
    if Path("/data").exists():
        return Path("/data/backups")
    return Path(default_root) / "data" / "backups"


def connect_readonly(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path).resolve()
    conn = sqlite3.connect("file:" + quote(path.as_posix(), safe="/:") + "?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn



class BackupArchiveStateError(sqlite3.DatabaseError):
    """The standalone archive has unsafe or unsealed auxiliary state."""


def assert_archive_standalone(db_path: str | Path) -> dict:
    """Inspect archive metadata only; never recover, checkpoint or remove files."""
    path = Path(db_path)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or path.is_symlink()
            or getattr(info, "st_file_attributes", 0) & 0x400 or info.st_nlink != 1):
        raise BackupArchiveStateError("backup_archive_unsafe_file")
    for suffix in ("-wal", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        try:
            auxiliary = sidecar.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(auxiliary.st_mode) or sidecar.is_symlink()
                or getattr(auxiliary, "st_file_attributes", 0) & 0x400
                or auxiliary.st_nlink != 1 or auxiliary.st_size != 0):
            raise BackupArchiveStateError("backup_archive_unsealed_auxiliary_state")
    shm = path.with_name(path.name + "-shm")
    try:
        cache = shm.lstat()
    except FileNotFoundError:
        cache = None
    if cache is not None and (
            not stat.S_ISREG(cache.st_mode) or shm.is_symlink()
            or getattr(cache, "st_file_attributes", 0) & 0x400
            or cache.st_nlink != 1 or cache.st_size % 32768 != 0):
        raise BackupArchiveStateError("backup_archive_unsafe_shared_index")
    return {"size": info.st_size, "mtime_ns": info.st_mtime_ns,
            "device": info.st_dev, "inode": info.st_ino}


def connect_archive_readonly(db_path: str | Path) -> sqlite3.Connection:
    """Pin a readonly archive snapshot with SQLite locking, never a live source."""
    assert_archive_standalone(db_path)
    conn = connect_readonly(db_path)
    try:
        conn.execute("PRAGMA busy_timeout=50")
        conn.execute("BEGIN")
        # Materialize the read snapshot before checking its auxiliary state.
        with closing(conn.execute("SELECT rootpage FROM sqlite_master LIMIT 1")) as cursor:
            cursor.fetchall()
        assert_archive_standalone(db_path)
        return conn
    except Exception:
        conn.close()
        raise


def _competition_reference_keys(keys):
    if not isinstance(keys, tuple):
        raise TypeError("reference keys must be an immutable tuple")
    if len(keys) > 500:
        raise ValueError("maximum 500 exact competition primary keys")
    if any(not isinstance(key, str) or not key or len(key) > 256
           or any(ord(char) < 32 or ord(char) == 127 for char in key) for key in keys):
        raise ValueError("invalid exact competition primary key")
    if keys != tuple(sorted(set(keys))):
        raise ValueError("reference keys must be sorted and unique")
    return keys


def read_competition_references_from_connection(conn, keys):
    """One bounded, parameterized reference read; SQLite errors stay explicit."""
    keys = _competition_reference_keys(keys)
    if not keys:
        return ()
    placeholders = ",".join("?" for _ in keys)
    query = ("SELECT key,name,country,source,external_id FROM competitions "
             "WHERE key IN (" + placeholders + ") ORDER BY key")
    return tuple(dict(record) for record in conn.execute(query, keys))


def read_competition_references(db_path, keys):
    """Use the official Data Vault readonly connection, without app imports."""
    keys = _competition_reference_keys(keys)
    if not keys:
        return ()
    with closing(connect_readonly(db_path)) as conn:
        return read_competition_references_from_connection(conn, keys)


def table_names(db_path: str | Path) -> list[str] | None:
    if not Path(db_path).exists():
        return None
    conn = None
    try:
        conn = connect_readonly(db_path)
        return [r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    except Exception:
        return None
    finally:
        if conn is not None:
            conn.close()


def table_count(conn: sqlite3.Connection, table: str) -> int | None:
    """Zero is an observed empty table; a failed read has no numeric count."""
    try:
        identifier = '"' + table.replace('"', '""') + '"'
        row = conn.execute(f"SELECT COUNT(*) AS total FROM {identifier}").fetchone()
        total = row["total"] if row is not None else None
        return total if type(total) is int and total >= 0 else None
    except Exception:
        return None


def db_vault_status(db_path: str | Path, root: str | Path, app_version: str = "") -> dict:
    path = Path(db_path)
    exists = path.exists()
    tables = table_names(path)
    counts = {}
    empty = []
    present = []
    missing = []
    unknown = list(CRITICAL_TABLES) if tables is None else []
    if exists and tables is not None:
        conn = None
        try:
            conn = connect_readonly(path)
            for table in CRITICAL_TABLES:
                if table in tables:
                    count = table_count(conn, table)
                    counts[table] = count
                    present.append(table)
                    if count is None:
                        unknown.append(table)
                    elif count == 0:
                        empty.append(table)
                else:
                    missing.append(table)
        except Exception:
            for table in CRITICAL_TABLES:
                if table in tables and table not in counts:
                    counts[table] = None
                    unknown.append(table)
        finally:
            if conn is not None:
                conn.close()
    bdir = backup_dir(root)
    backups = list_backups(root)
    risk = []
    if not exists:
        risk.append("DB no encontrada.")
    if exists and path.stat().st_size < 1024 * 64:
        risk.append("La base de datos parece nueva o pequeña; revisar persistent disk antes de vender.")
    if not backups:
        risk.append("No hay backups válidos detectados.")
    if unknown:
        risk.append("Lectura incompleta: hay recuentos de tablas sin verificar; no equivalen a cero registros.")
    if missing:
        risk.append("Hay tablas del inventario crítico que no se han encontrado en esta lectura.")
    return {
        "ok": exists and tables is not None and not unknown,
        "read_state": "UNKNOWN" if tables is None else "PARTIAL" if unknown else "AVAILABLE",
        "version": app_version,
        "db_path": str(path),
        "db_path_masked": str(path).replace(str(Path.home()), "~"),
        "exists": exists,
        "size_bytes": path.stat().st_size if exists else 0,
        "modified_at": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds") if exists else "",
        "tables": tables,
        "critical_present": present,
        "critical_missing": missing,
        "critical_empty": empty,
        "critical_unknown": unknown,
        "counts": counts,
        "backup_dir": str(bdir),
        "backups": backups[:20],
        "last_backup": backups[0] if backups else {},
        "risk": risk,
        "ownership": {table: OWNERSHIP.get(table, "unknown") for table in CRITICAL_TABLES},
    }


def list_backups(root: str | Path, *, directory: str | Path | None = None, deadline: float | None = None) -> list[dict]:
    _check_backup_deadline(deadline)
    bdir = Path(directory) if directory is not None else backup_dir(root)
    if not bdir.exists():
        return []
    items = []
    backup_files = []
    for pattern in ("database_*.db", "nemesis_backup_*.sqlite3"):
        for candidate in bdir.glob(pattern):
            _check_backup_deadline(deadline)
            backup_files.append(candidate)
    def modified(candidate):
        _check_backup_deadline(deadline)
        value = candidate.stat().st_mtime
        _check_backup_deadline(deadline)
        return value
    for db_file in sorted(backup_files, key=modified, reverse=True):
        _check_backup_deadline(deadline)
        manifest = db_file.with_suffix(".json")
        data = {}
        if manifest.exists():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        _check_backup_deadline(deadline)
        items.append({
            "name": db_file.name,
            "path": str(db_file),
            "size_bytes": db_file.stat().st_size,
            "created_at": datetime.fromtimestamp(db_file.stat().st_mtime).isoformat(timespec="seconds"),
            "sha256": data.get("sha256") or "",
            "valid": bool(data.get("valid") and data.get("sha256")),
            "manifest": manifest.name if manifest.exists() else "",
            "type": data.get("type") or "",
        })
    _check_backup_deadline(deadline)
    return items


def _sqlite_snapshot_estimate_bytes(db_path: str | Path, *, deadline=None) -> int:
    """Estimate the logical SQLite snapshot size, including WAL-visible pages."""
    _check_backup_deadline(deadline)
    path = Path(db_path)
    physical = path.stat().st_size if path.exists() else 0
    try:
        with closing(connect_readonly(path)) as conn:
            if deadline is not None:
                _check_backup_deadline(deadline)
                conn.execute("PRAGMA busy_timeout=50")
                conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
            page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 0)
        _check_backup_deadline(deadline)
        return max(physical, page_count * page_size)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        _check_backup_deadline(deadline)
        return physical


def _delete_backup_item(item: dict) -> bool:
    """Delete one known backup pair. The caller decides what is safe to remove."""
    try:
        path = Path(str(item.get("path") or ""))
        if not path.name or not path.with_suffix(".json").is_file():
            return False
        path.unlink(missing_ok=True)
        path.with_suffix(".json").unlink(missing_ok=True)
        return True
    except OSError:
        return False


def delete_sqlite_backup(root: str | Path, name: str, *, directory: str | Path | None = None) -> dict:
    """Delete one listed backup safely, preserving the last verified copy.

    Manual deletion shares the directory lock with backup creation and retention,
    accepts only a direct regular backup file, and removes its manifest together.
    """
    bdir = Path(directory) if directory is not None else backup_dir(root)
    safe_name = str(name or "")
    if (not safe_name or Path(safe_name).name != safe_name
            or not (safe_name.startswith("database_") and safe_name.endswith(".db")
                    or safe_name.startswith("nemesis_backup_") and safe_name.endswith(".sqlite3"))):
        return {"ok": False, "error": "backup_not_found"}
    try:
        if not bdir.is_dir() or bdir.is_symlink():
            return {"ok": False, "error": "backup_not_found"}
        target = bdir / safe_name
        manifest = target.with_suffix(".json")
        with backup_directory_lock(bdir):
            try:
                target_info = target.lstat()
            except FileNotFoundError:
                return {"ok": False, "error": "backup_not_found"}
            if not stat.S_ISREG(target_info.st_mode) or target_info.st_nlink != 1:
                return {"ok": False, "error": "backup_unsafe_file"}
            try:
                manifest_info = manifest.lstat()
            except FileNotFoundError:
                manifest_info = None
            if manifest_info is not None and (
                    not stat.S_ISREG(manifest_info.st_mode) or manifest_info.st_nlink != 1):
                return {"ok": False, "error": "backup_unsafe_manifest"}

            listed = {item.get("name"): item for item in list_backups(root, directory=bdir)}
            item = listed.get(safe_name)
            if not item:
                return {"ok": False, "error": "backup_not_found"}
            target_verified = bool(item.get("valid") and validate_backup(root, safe_name, directory=bdir).get("ok"))
            if target_verified:
                other_verified = False
                for other_name, other in listed.items():
                    if other_name == safe_name or not other.get("valid"):
                        continue
                    other_path = bdir / str(other_name or "")
                    other_manifest = other_path.with_suffix(".json")
                    try:
                        other_info = other_path.lstat()
                        manifest_info = other_manifest.lstat()
                    except OSError:
                        continue
                    if (not stat.S_ISREG(other_info.st_mode) or other_info.st_nlink != 1
                            or not stat.S_ISREG(manifest_info.st_mode) or manifest_info.st_nlink != 1):
                        continue
                    if validate_backup(root, other_name, directory=bdir).get("ok"):
                        other_verified = True
                        break
                if not other_verified:
                    return {"ok": False, "error": "last_verified_backup"}

            # Delete database first: an interrupted operation can leave only an
            # orphan manifest, never a manifest that appears to verify a missing DB.
            target.unlink()
            manifest.unlink(missing_ok=True)
            return {"ok": True, "deleted": safe_name, "verified": target_verified}
    except BackupInProgress:
        return {"ok": False, "error": "backup_busy"}
    except OSError:
        return {"ok": False, "error": "backup_delete_failed"}


def _compact_snapshot_capacity(db_path: Path, directory: Path, *, deadline=None) -> dict:
    """Read logical allocation under the original cooperative backup cap."""
    _check_backup_deadline(deadline)
    try:
        with closing(connect_readonly(db_path)) as conn:
            _check_backup_deadline(deadline)
            if deadline is not None:
                remaining_ms = max(1, min(50, int((deadline - time.monotonic()) * 1000)))
                conn.execute(f"PRAGMA busy_timeout={remaining_ms}").close()
                conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)

            def scalar(pragma):
                _check_backup_deadline(deadline)
                with closing(conn.execute(pragma)) as cursor:
                    value = int(cursor.fetchone()[0])
                _check_backup_deadline(deadline)
                return value

            pages = scalar("PRAGMA page_count")
            free_pages = scalar("PRAGMA freelist_count")
            page_size = scalar("PRAGMA page_size")
        _check_backup_deadline(deadline)
        compact_bytes = max(1, pages - free_pages) * page_size
        margin = max(64 * 1024 * 1024, compact_bytes // 10)
        available = int(shutil.disk_usage(directory).free)
        _check_backup_deadline(deadline)
        required = compact_bytes + margin
        reason = ("NO_REUSABLE_PAGES" if free_pages <= 0
                  else "INSUFFICIENT_SPACE" if available < required
                  else "READY")
        return {"ok": reason == "READY", "reason_code": reason,
                "compact_snapshot_bytes": compact_bytes,
                "reusable_page_bytes": free_pages * page_size,
                "required_bytes": required,
                "free_bytes": available, "method": "vacuum_into"}
    except (OSError, sqlite3.Error, TypeError, ValueError):
        _check_backup_deadline(deadline)
        return {"ok": False, "reason_code": "CAPACITY_CHECK_FAILED", "method": "vacuum_into"}

def ensure_backup_capacity(
    db_path: str | Path,
    root: str | Path,
    *,
    directory: str | Path | None = None,
    allow_reclaim: bool = True,
    deadline: float | None = None,
) -> dict:
    """Reserve enough filesystem headroom for one atomic SQLite backup.

    When space is tight, remove only known older backup pairs. A verified
    recovery copy is always preserved. Unmanifested candidates are retained
    for review, not treated as disposable or as verified recovery copies.
    The live database is never modified.
    """
    _check_backup_deadline(deadline)
    deadline_args = {"deadline": deadline} if deadline is not None else {}
    src = Path(db_path)
    bdir = Path(directory) if directory is not None else backup_dir(root)
    bdir.mkdir(parents=True, exist_ok=True)
    snapshot_bytes = max(0, _run_backup_diagnostic_stage(
        "CAPACITY_DB_ESTIMATE", lambda: _sqlite_snapshot_estimate_bytes(src, **deadline_args)))
    margin_bytes = max(64 * 1024 * 1024, snapshot_bytes // 10)
    required_bytes = snapshot_bytes + margin_bytes

    result = {}
    def capacity():
        _check_backup_deadline(deadline, result)
        usage = shutil.disk_usage(bdir)
        _check_backup_deadline(deadline, result)
        return int(usage.free), int(usage.total)

    free_before, total_bytes = _run_backup_diagnostic_stage("CAPACITY_DISK_CHECK", capacity)
    result = {
        "ok": free_before >= required_bytes,
        "snapshot_bytes": snapshot_bytes,
        "required_bytes": required_bytes,
        "free_before": free_before,
        "free_after": free_before,
        "total_bytes": total_bytes,
        "removed": [],
        "preserved_verified": "",
        "preserved_unmanifested": [],
    }
    _check_backup_deadline(deadline, result)
    if not allow_reclaim:
        result["reclamation_allowed"] = False
        if not result["ok"]:
            result["error"] = "backup_storage_insufficient"
        return result
    if result["ok"]:
        return result

    backups = _run_backup_diagnostic_stage(
        "CAPACITY_BACKUP_INVENTORY", lambda: list_backups(root, directory=bdir, **deadline_args))
    result["preserved_unmanifested"] = [
        item["name"] for item in backups
        if not Path(item["path"]).with_suffix(".json").is_file()
    ]
    backups = [item for item in backups if item["name"] not in result["preserved_unmanifested"]]
    verified = None
    def find_verified_backup():
        for item in backups:
            _check_backup_deadline(deadline, result)
            if not item.get("valid"):
                continue
            check = _run_backup_diagnostic_stage(
                "CAPACITY_BACKUP_VERIFY",
                lambda item=item: validate_backup(root, item["name"], directory=bdir, **deadline_args),
            )
            _check_backup_deadline(deadline, result)
            if check.get("ok"):
                return item
        return None

    verified = _run_backup_diagnostic_stage("CAPACITY_VERIFY_HISTORY", find_verified_backup)
    if verified is not None:
        result["preserved_verified"] = verified["name"]

    # Known invalid pairs first; then oldest verified-history copies. The
    # newest independently verified backup is never removed for capacity.
    candidates = [item for item in reversed(backups) if not item.get("valid")]
    if verified is not None:
        candidates.extend(
            item for item in reversed(backups)
            if item.get("valid") and item["name"] != verified["name"]
        )
    def reclaim_known_backups():
        seen = set()
        for item in candidates:
            _check_backup_deadline(deadline, result)
            name = str(item.get("name") or "")
            if not name or name in seen:
                continue
            seen.add(name)
            if _delete_backup_item(item):
                result["removed"].append(name)
            else:
                _check_backup_deadline(deadline, result)
                path = Path(item["path"])
                try:
                    if path.is_file() and not path.with_suffix(".json").is_file():
                        result["preserved_unmanifested"].append(name)
                except OSError:
                    # Unavailable metadata cannot establish missing custody.
                    pass
            _check_backup_deadline(deadline, result)
            free_now, _ = capacity()
            result["free_after"] = free_now
            _check_backup_deadline(deadline, result)
            if free_now >= required_bytes:
                return True
        return False

    reclaimed = _run_backup_diagnostic_stage("CAPACITY_RECLAIM", reclaim_known_backups)
    if reclaimed:
        result["ok"] = True
        return result

    result["ok"] = False
    result["error"] = "backup_storage_insufficient"
    return result


def _backup_with_wal_snapshot(source, destination, *, progress) -> None:
    """Copy from a fresh read-only connection; release our WAL pin before verification."""
    pinned = False
    release_before_copy = False
    diagnostics = _BACKUP_SNAPSHOT_PROGRESS.get()
    try:
        try:
            with closing(source.execute("PRAGMA journal_mode")) as cursor:
                wal = str(cursor.fetchone()[0]).lower() == "wal"
            if diagnostics is not None:
                diagnostics["source_wal"] = wal
            if wal:
                source.execute("BEGIN")
                pinned = True
                # BEGIN alone does not fix a read snapshot. Consume the read.
                with closing(source.execute("SELECT rootpage FROM sqlite_master LIMIT 1")) as cursor:
                    cursor.fetchall()
                with closing(source.execute("PRAGMA journal_mode")) as cursor:
                    release_before_copy = str(cursor.fetchone()[0]).lower() != "wal"
        except sqlite3.OperationalError as exc:
            # A transient preparation lock must retain backup()'s own retry
            # behavior. Never retry a failure from backup or its progress callback.
            code = getattr(exc, "sqlite_errorcode", None)
            if not isinstance(code, int) or code & 255 not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            release_before_copy = pinned
            if diagnostics is not None:
                diagnostics["pin_fallback"] = "BUSY" if code & 255 == sqlite3.SQLITE_BUSY else "LOCKED"
        if release_before_copy:
            source.rollback()
            pinned = False
            if diagnostics is not None and diagnostics["pin_fallback"] == "NONE":
                diagnostics["pin_fallback"] = "JOURNAL_CHANGED"
        if diagnostics is not None:
            # This describes the copy interval, not a lock held after return.
            diagnostics["wal_snapshot_pinned_for_copy"] = pinned
        # DELETE sources retain incremental reads so their writers can commit.
        source.backup(destination, pages=256, progress=progress, sleep=0.05)
    except BaseException:
        if pinned:
            try:
                source.rollback()
            except BaseException:
                # Preserve the copy/preparation error; the caller closes source.
                pass
        raise
    else:
        if pinned:
            # A failed release after a successful copy prevents publication.
            source.rollback()


def _bounded_backup_deadline(snapshot_timeout, absolute_deadline=None, *, now=None):
    """Optional caller cap; never extends the existing snapshot timeout."""
    if absolute_deadline is not None and (
            type(absolute_deadline) not in (int, float)
            or not math.isfinite(absolute_deadline) or absolute_deadline <= 0):
        raise ValueError("invalid_absolute_backup_deadline")
    local = (time.monotonic() if now is None else now) + max(0.01, float(snapshot_timeout))
    return local if absolute_deadline is None else min(local, absolute_deadline)


def create_sqlite_backup(db_path: str | Path, root: str | Path, app_version: str, backup_type: str = "manual", created_by: str = "admin", *, directory: str | Path | None = None, max_files: int | None = None, snapshot_timeout: float = 15.0, preserve_existing_backups: bool = False, absolute_deadline: float | None = None) -> dict:
    """Serialize capacity, crash recovery, snapshot publication and retention.

    absolute_deadline is an optional cooperative monotonic cap supplied by an
    operator. It cannot enlarge snapshot_timeout (whose default remains 15s).
    """
    if backup_type == "auto":
        try:
            absolute_deadline = _bounded_backup_deadline(snapshot_timeout, absolute_deadline)
        except (ValueError, TypeError, OverflowError):
            return {"ok": False, "backup_created": False, "error": "invalid_absolute_backup_deadline",
                    "failure_stage": "PREPARATION"}
    if absolute_deadline is not None:
        try:
            _bounded_backup_deadline(snapshot_timeout, absolute_deadline)
        except (ValueError, TypeError, OverflowError):
            return {"ok": False, "backup_created": False, "error": "invalid_absolute_backup_deadline",
                    "failure_stage": "PREPARATION"}
        if time.monotonic() >= absolute_deadline:
            return {"ok": False, "backup_created": False, "error": "backup_snapshot_timeout",
                    "failure_stage": "PREPARATION"}
    src = Path(db_path)
    if not src.exists():
        return {"ok": False, "backup_created": False, "error": "DB no encontrada", "db_path": str(src)}
    bdir = Path(directory) if directory is not None else backup_dir(root)
    attempt_started = time.monotonic()
    diagnostic_events = []
    context_token = _BACKUP_DIAGNOSTIC_EVENTS.set(diagnostic_events)

    def with_diagnostics(result):
        # These events contain only allowlisted stage names, timings, codes,
        # and byte counts. Never include paths or exception messages here.
        result["diagnostic_stages"] = list(diagnostic_events[-_BACKUP_DIAGNOSTIC_EVENT_LIMIT:])
        return result

    result = None
    capture_invoked = False
    lock_exit_started = False
    _emit_backup_stage("ATTEMPT", "started")
    try:
        try:
            if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
                raise OSError("backup_snapshot_timeout")
            bdir.mkdir(parents=True, exist_ok=True)
            lock_started = time.monotonic()
            _emit_backup_stage("LOCK", "started")
            with backup_directory_lock(bdir):
                if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
                    raise OSError("backup_snapshot_timeout")
                _emit_backup_stage("LOCK", "finished", started_at=lock_started)
                recovery_started = time.monotonic()
                _emit_backup_stage("RECOVERY", "started")
                recovery = recover_abandoned_workspaces(bdir, src, **(
                    {"deadline": absolute_deadline} if absolute_deadline is not None else {}))
                _emit_backup_stage("RECOVERY", "failed" if recovery["failed_count"] or recovery.get("deadline_exceeded") else "finished",
                                   started_at=recovery_started,
                                   error_type=("BACKUP_TIMEOUT" if recovery.get("deadline_exceeded")
                                               else "recovery_failed" if recovery["failed_count"] else ""))
                if recovery.get("deadline_exceeded"):
                    _emit_backup_stage("ATTEMPT", "failed", started_at=attempt_started, error_type="BACKUP_TIMEOUT")
                    return with_diagnostics({"ok": False, "backup_created": False,
                            "error": "backup_snapshot_timeout", "failure_stage": "RECOVERY",
                            "storage": {"temporary_recovery": recovery}})
                if recovery["failed_count"]:
                    _emit_backup_stage("ATTEMPT", "failed", started_at=attempt_started,
                                       error_type="recovery_failed")
                    return with_diagnostics({"ok": False, "backup_created": False,
                            "error": "backup_temporary_recovery_failed", "failure_stage": "RECOVERY",
                            "storage": {"temporary_recovery": recovery}})
                if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
                    raise OSError("backup_snapshot_timeout")
                preservation = {"preserve_existing_backups": True} if preserve_existing_backups else {}
                if absolute_deadline is not None:
                    preservation["absolute_deadline"] = absolute_deadline
                capture_invoked = True
                result = _create_sqlite_backup_locked(src, root, app_version, backup_type, created_by,
                                                      directory=bdir, max_files=max_files,
                                                      snapshot_timeout=snapshot_timeout, **preservation)
                result.setdefault("storage", {})["temporary_recovery"] = recovery
                lock_exit_started = True
            if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
                result.update(ok=False, error=result.get("error") or "backup_snapshot_timeout")
                result.setdefault("failure_stage", "LOCK_RELEASE")
            _emit_backup_stage("ATTEMPT", "finished" if result.get("ok") else "failed",
                               started_at=attempt_started,
                               error_type=("backup_failed" if not result.get("ok") else ""))
            return with_diagnostics(result)
        except BackupInProgress:
            _emit_backup_stage("LOCK", "skipped", started_at=locals().get("lock_started"))
            _emit_backup_stage("ATTEMPT", "skipped", started_at=attempt_started)
            return with_diagnostics({"ok": True, "backup_created": False, "status": "SKIPPED_ALREADY_RUNNING"})
        except (OSError, sqlite3.Error) as exc:
            if isinstance(result, dict):
                # Publication facts are not undone by a failed lock finalizer.
                previous_stage = result.get("failure_stage")
                if previous_stage:
                    result["prior_failure_stage"] = previous_stage
                result.update(ok=False, error=result.get("error") or str(exc)[:300],
                              failure_stage="LOCK_RELEASE" if lock_exit_started else "UNKNOWN")
                _emit_backup_stage("ATTEMPT", "failed", started_at=attempt_started,
                                   error_type=type(exc).__name__)
                return with_diagnostics(result)
            _emit_backup_stage("PREPARATION", "failed", started_at=locals().get("lock_started"),
                               error_type=type(exc).__name__)
            _emit_backup_stage("ATTEMPT", "failed", started_at=attempt_started,
                               error_type=type(exc).__name__)
            return with_diagnostics({"ok": False, "backup_created": None if capture_invoked else False, "error": str(exc)[:300],
                                     "failure_stage": "UNKNOWN" if capture_invoked else "PREPARATION",
                                     "storage": {"temporary_recovery": recovery} if "recovery" in locals() else {}})
    finally:
        _BACKUP_DIAGNOSTIC_EVENTS.reset(context_token)


def _create_sqlite_backup_locked(db_path: str | Path, root: str | Path, app_version: str, backup_type: str, created_by: str, *, directory: Path, max_files: int | None, snapshot_timeout: float, preserve_existing_backups: bool = False, absolute_deadline: float | None = None) -> dict:
    if absolute_deadline is not None:
        _bounded_backup_deadline(snapshot_timeout, absolute_deadline)
        if time.monotonic() >= absolute_deadline:
            return {"ok": False, "backup_created": False, "error": "backup_snapshot_timeout",
                    "failure_stage": "CAPACITY"}
    src = Path(db_path)
    if not src.exists():
        return {"ok": False, "backup_created": False, "error": "DB no encontrada", "db_path": str(src)}
    bdir = Path(directory) if directory is not None else backup_dir(root)
    bdir.mkdir(parents=True, exist_ok=True)
    capacity_started = time.monotonic()
    _emit_backup_stage("CAPACITY_PREFLIGHT", "started")
    deadline_args = {"deadline": absolute_deadline} if absolute_deadline is not None else {}
    try:
        storage = (ensure_backup_capacity(src, root, directory=bdir, allow_reclaim=False, **deadline_args)
                   if preserve_existing_backups else ensure_backup_capacity(src, root, directory=bdir, **deadline_args))
    except sqlite3.Error as exc:
        if absolute_deadline is None or time.monotonic() < absolute_deadline:
            raise
        return {"ok": False, "backup_created": False, "error": "backup_snapshot_timeout",
                "failure_stage": "CAPACITY", "storage": getattr(exc, "backup_progress", {})}
    capacity_expired = absolute_deadline is not None and time.monotonic() >= absolute_deadline
    _emit_backup_stage("CAPACITY_PREFLIGHT", "failed" if capacity_expired else "finished" if storage.get("ok") else "rejected",
                       started_at=capacity_started,
                       snapshot_bytes=storage.get("snapshot_bytes"),
                       required_bytes=storage.get("required_bytes"),
                       free_before=storage.get("free_before"),
                       free_bytes=storage.get("free_after"),
                       reason_code=("READY" if storage.get("ok") else "INSUFFICIENT_SPACE"))
    compact = False
    if capacity_expired:
        return {"ok": False, "backup_created": False, "error": "backup_snapshot_timeout",
                "failure_stage": "CAPACITY", "storage": storage}
    if not storage.get("ok"):
        compact_capacity_started = time.monotonic()
        _emit_backup_stage("COMPACT_CAPACITY_PREFLIGHT", "started")
        try:
            candidate = _compact_snapshot_capacity(src, bdir, **deadline_args)
        except sqlite3.Error:
            if absolute_deadline is None or time.monotonic() < absolute_deadline:
                raise
            _emit_backup_stage("COMPACT_CAPACITY_PREFLIGHT", "failed",
                               started_at=compact_capacity_started, error_type="BACKUP_TIMEOUT")
            return {"ok": False, "backup_created": False, "error": "backup_snapshot_timeout",
                    "failure_stage": "CAPACITY", "storage": storage}
        _emit_backup_stage("COMPACT_CAPACITY_PREFLIGHT", "finished" if candidate.get("ok") else "rejected",
                           started_at=compact_capacity_started,
                           compact_snapshot_bytes=candidate.get("compact_snapshot_bytes"),
                           required_bytes=candidate.get("required_bytes"),
                           free_bytes=candidate.get("free_bytes"),
                           reusable_page_bytes=candidate.get("reusable_page_bytes"),
                           reason_code=str(candidate.get("reason_code") or ""))
        storage["compact_candidate"] = candidate
        if not candidate.get("ok"):
            return {"ok": False, "backup_created": False,
                    "error": storage.get("error") or "backup_storage_insufficient",
                    "failure_stage": "CAPACITY", "storage": storage}
        compact = True
        storage.pop("error", None)
        storage.update(ok=True, method="vacuum_into",
                       allocated_snapshot_bytes=storage.get("snapshot_bytes"),
                       snapshot_bytes=candidate["compact_snapshot_bytes"],
                       required_bytes=candidate["required_bytes"],
                       free_after=candidate["free_bytes"])
    if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
        return {"ok": False, "backup_created": False, "error": "backup_snapshot_timeout",
                "failure_stage": "CAPACITY", "storage": storage}
    stamp = now_stamp() + "_" + uuid.uuid4().hex[:12]
    out = bdir / f"database_{stamp}.db"
    manifest_path = out.with_suffix(".json")
    temporary = None
    manifest_temporary = None
    workspace = None
    manifest_published = False
    published = False
    publication_attempted = False
    result = {}
    stage = "WORKSPACE"
    stage_started_at = None
    snapshot_progress = _new_snapshot_progress() if not compact else None

    def advance_stage(next_stage: str) -> None:
        nonlocal stage, stage_started_at
        if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
            raise sqlite3.OperationalError("backup_snapshot_timeout")
        if stage_started_at is not None:
            fields = {"snapshot_progress": snapshot_progress} if stage == "SNAPSHOT" else {}
            _emit_backup_stage(stage, "finished", started_at=stage_started_at, **fields)
        stage = next_stage
        stage_started_at = time.monotonic()
        _emit_backup_stage(stage, "started")

    try:
        advance_stage("WORKSPACE")
        workspace = new_workspace(bdir)
        temporary = workspace / "snapshot.partial"
        temporary.touch(mode=0o600, exist_ok=False)
        deadline = _bounded_backup_deadline(snapshot_timeout, absolute_deadline)
        advance_stage("SNAPSHOT")
        if compact:
            # The source connection is read-only. No VACUUM, checkpoints or
            # deletion run against the live DB; only the destination is rebuilt.
            with closing(connect_readonly(src)) as source:
                source.execute("PRAGMA busy_timeout=50")
                last_capacity_check = [0.0]
                def compact_progress():
                    now = time.monotonic()
                    if now >= deadline:
                        return 1
                    if now - last_capacity_check[0] >= 0.05:
                        last_capacity_check[0] = now
                        if shutil.disk_usage(bdir).free < 64 * 1024 * 1024:
                            return 1
                    return 0
                source.set_progress_handler(compact_progress, 1000)
                source.execute("VACUUM INTO ?", (str(temporary),))
            actual_size = temporary.stat().st_size
            margin = max(64 * 1024 * 1024, actual_size // 10)
            if shutil.disk_usage(bdir).free < margin:
                raise sqlite3.OperationalError("backup_storage_insufficient")
        with closing(connect_readonly(src)) as source, closing(sqlite3.connect(str(temporary), timeout=15)) as dest:
            # SQLite retries BUSY/LOCKED indefinitely unless progress aborts it.
            # Keep the synchronous request below the web worker's timeout.
            source.execute("PRAGMA busy_timeout=50")
            dest.execute("PRAGMA busy_timeout=50")
            def progress(status_code, remaining, total):
                expired = time.monotonic() >= deadline
                _note_snapshot_progress(snapshot_progress, status_code, remaining, total)
                if expired:
                    raise sqlite3.OperationalError("backup_snapshot_timeout")
            if not compact:
                progress_token = _BACKUP_SNAPSHOT_PROGRESS.set(snapshot_progress)
                try:
                    _backup_with_wal_snapshot(source, dest, progress=progress)
                finally:
                    _BACKUP_SNAPSHOT_PROGRESS.reset(progress_token)
            # Keep the SQLite copy separate from verification in production
            # timings. Previously source.backup ran under INTEGRITY, making a
            # slow snapshot indistinguishable from a slow integrity_check.
            advance_stage("INTEGRITY")
            dest.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            # Normalize only the private snapshot, never the live source.
            # The published digest must describe a self-contained SQLite file.
            journal_mode = dest.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
            if str(journal_mode).lower() != "delete":
                raise sqlite3.DatabaseError("backup_snapshot_not_standalone")
            if dest.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise sqlite3.DatabaseError("backup_integrity_check_failed")
            # Inspect the verified snapshot on this same deadline-bound connection.
            # The admin dashboard helper opens new connections and scans backup
            # history; neither is necessary to describe this snapshot.
            advance_stage("METADATA")
            tables = [row[0] for row in dest.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            counts = {}
            for table in CRITICAL_TABLES:
                if time.monotonic() >= deadline:
                    raise sqlite3.OperationalError("backup_snapshot_timeout")
                if table in tables:
                    counts[table] = int(dest.execute(
                        f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        with temporary.open("rb+") as handle:
            os.fsync(handle.fileno())
        advance_stage("HASH")
        digest = sha256_file(temporary, deadline=deadline)
        if time.monotonic() >= deadline:
            raise sqlite3.OperationalError("backup_snapshot_timeout")
        advance_stage("MANIFEST")
        manifest = {
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "version": app_version,
            "db_path_source": str(src),
            "size_bytes": temporary.stat().st_size,
            "sha256": digest,
            "tables_included": tables,
            "records_summary": counts,
            "type": backup_type,
            "environment": "production" if str(src).startswith("/data") else "local",
            "created_by": created_by,
            "valid": True,
            "notes": "Backup SQLite verificado. No incluir en ZIP.",
            "snapshot_method": "vacuum_into" if compact else "sqlite_backup",
        }
        manifest_temporary = workspace / "manifest.json.partial"
        manifest_temporary.touch(mode=0o600, exist_ok=False)
        manifest_temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with manifest_temporary.open("rb+") as handle:
            os.fsync(handle.fileno())
        # Publish the manifest first; readers only discover the final DB name.
        advance_stage("PUBLICATION")
        os.replace(manifest_temporary, manifest_path)
        manifest_published = True
        _check_backup_deadline(absolute_deadline)
        publication_attempted = backup_type == "auto"
        os.replace(temporary, out)
        published = True
        result = {"ok": False, "backup_created": True, "backup_file": out.name, "path": str(out),
                  "sha256": digest, "manifest": manifest_path.name, "records_summary": counts,
                  "storage": storage, "retention": {"ok": False, "status": "NOT_STARTED", "removed": [], "kept": None}}
        if os.name != "nt":
            directory_fd = os.open(bdir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        advance_stage("RETENTION")
        retention = apply_backup_retention(root, directory=bdir,
                                           max_files=0 if preserve_existing_backups else max_files, **deadline_args)
        result.update(ok=bool(retention.get("ok")), retention=retention)
        if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
            raise sqlite3.OperationalError("backup_snapshot_timeout")
        if not result["ok"]:
            result["failure_stage"] = stage
        _emit_backup_stage(stage, "finished", started_at=stage_started_at)
        stage_started_at = None
        return result
    except Exception as exc:
        if stage_started_at is not None:
            deadline = locals().get("deadline")
            error_type = _backup_error_type(exc, deadline=deadline)
            error_code = getattr(exc, "sqlite_errorname", "")
            fields = {"snapshot_progress": snapshot_progress} if stage == "SNAPSHOT" else {}
            _emit_backup_stage(stage, "failed", started_at=stage_started_at,
                               error_type=error_type, error_code=error_code, **fields)
            stage_started_at = None
        deadline = locals().get("deadline")
        error_label = ("backup_snapshot_timeout" if _backup_error_type(exc, deadline=deadline) == "BACKUP_TIMEOUT"
                       else str(exc)[:300])
        result.update(ok=False, backup_created=True if published else None if publication_attempted else False,
                      error=error_label, failure_stage=stage, storage=storage)
        if published or publication_attempted:
            result.update(backup_file=out.name, path=str(out), manifest=manifest_path.name,
                          sha256=digest, records_summary=counts)
        if publication_attempted and not published:
            result["publication_state"] = "UNKNOWN"
        return result
    finally:
        cleanup_started = time.monotonic()
        _emit_backup_stage("CLEANUP", "started")
        cleanup_ok = True
        if workspace is not None and publication_attempted and not published:
            cleanup_ok = False
            storage["temporary_cleanup_deferred"] = True
        elif workspace is not None:
            cleanup = remove_workspace(workspace, bdir, src)
            cleanup_ok = bool(cleanup["removed"])
            storage["temporary_cleanup_ok"] = cleanup_ok
            if not cleanup_ok:
                result.update(ok=False, error=result.get("error") or "backup_temporary_cleanup_failed")
                result.setdefault("failure_stage", "CLEANUP")
        if manifest_published and not published and not publication_attempted:
            try:
                manifest_path.unlink(missing_ok=True)
            except OSError:
                cleanup_ok = False
                result.update(ok=False, error=result.get("error") or "backup_manifest_cleanup_failed")
                result.setdefault("failure_stage", "CLEANUP")
        if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
            result.update(ok=False, error=result.get("error") or "backup_snapshot_timeout")
            result.setdefault("failure_stage", "CLEANUP")
        _emit_backup_stage("CLEANUP", "finished" if cleanup_ok else "failed",
                           started_at=cleanup_started,
                           error_type=("cleanup_failed" if not cleanup_ok else ""))


def _validate_named_backup_until(root: str | Path, backup_name: str, *, directory: str | Path | None, deadline: float) -> dict:
    """Validate one immutable archive under a cooperative monotonic deadline."""
    stage = "VALIDATION_METADATA"
    validated = 0
    expected = ""
    actual = ""

    def failure(code, **details):
        return {"ok": False, "validated": validated,
                "results": ([{"name": backup_name, "ok": False, "expected": expected, "actual": actual}]
                            if validated else []),
                "error": code, "failure_stage": stage, **details}

    def check_time():
        if time.monotonic() >= deadline:
            raise TimeoutError("backup_validation_timeout")

    def regular(path):
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or path.is_symlink()
                or getattr(info, "st_file_attributes", 0) & 0x400 or info.st_nlink != 1):
            raise ValueError("unsafe_backup_file")
        return info

    def identity(info):
        return {"size": info.st_size, "mtime_ns": info.st_mtime_ns,
                "device": info.st_dev, "inode": info.st_ino}

    if (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
            or not 0 < deadline < float("inf")):
        return failure("invalid_backup_validation_deadline")
    if (not isinstance(backup_name, str) or not 1 <= len(backup_name) <= 240
            or "/" in backup_name or "\\" in backup_name
            or not ((backup_name.startswith("database_") and backup_name.endswith(".db"))
                    or (backup_name.startswith("nemesis_backup_") and backup_name.endswith(".sqlite3")))):
        return failure("invalid_backup_name")
    try:
        check_time()
        bdir = Path(directory) if directory is not None else backup_dir(root)
        if not bdir.is_dir() or bdir.is_symlink():
            return failure("backup_directory_unavailable")
        selected = bdir / backup_name
        manifest = selected.with_suffix(".json")
        info = regular(selected)
        validated = 1
        assert_archive_standalone(selected)
        manifest_info = regular(manifest)
        if manifest_info.st_size > 128 * 1024:
            return failure("invalid_backup_manifest")
        check_time()
        with manifest.open("rb") as handle:
            raw = handle.read(128 * 1024 + 1)
        check_time()
        if len(raw) > 128 * 1024:
            return failure("invalid_backup_manifest")
        metadata = json.loads(raw)
        if not isinstance(metadata, dict):
            return failure("invalid_backup_manifest")
        claimed = metadata.get("sha256")
        if (metadata.get("valid") is not True or not isinstance(claimed, str)
                or len(claimed) != 64 or any(c not in "0123456789abcdef" for c in claimed)
                or type(metadata.get("size_bytes")) is not int
                or metadata["size_bytes"] != info.st_size):
            return failure("invalid_backup_manifest")
        expected = claimed
        stage = "VALIDATION_HASH"
        actual = sha256_file(selected, deadline=deadline)
        check_time()
        if actual != expected:
            return failure("backup_hash_mismatch")
        stage = "VALIDATION_INTEGRITY"
        with closing(connect_archive_readonly(selected)) as conn:
            check_time()
            remaining_ms = max(1, min(50, int((deadline - time.monotonic()) * 1000)))
            conn.execute(f"PRAGMA busy_timeout={remaining_ms}")
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            # Rebind the digest after pinning: a write could occur after the
            # first hash but before SQLite acquires its read transaction.
            stage = "VALIDATION_HASH"
            pinned_digest = sha256_file(selected, deadline=deadline)
            check_time()
            if pinned_digest != expected:
                actual = pinned_digest
                return failure("backup_hash_mismatch")
            stage = "VALIDATION_INTEGRITY"
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            check_time()
            if [row[0] for row in rows] != ["ok"]:
                return failure("backup_integrity_check_failed")
            if assert_archive_standalone(selected) != identity(info) or identity(regular(manifest)) != identity(manifest_info):
                return failure("backup_changed_during_validation")
            check_time()
        return {"ok": True, "validated": 1,
                "results": [{"name": backup_name, "ok": True, "expected": expected, "actual": actual}],
                "file_identity": identity(info)}
    except TimeoutError:
        return failure("backup_validation_timeout")
    except BackupArchiveStateError as exc:
        return failure("backup_archive_not_standalone", error_type=type(exc).__name__)
    except sqlite3.Error as exc:
        expired_interrupt = (getattr(exc, "sqlite_errorname", "") == "SQLITE_INTERRUPT"
                             or str(exc) == "backup_snapshot_timeout") and time.monotonic() >= deadline
        return failure("backup_validation_timeout" if expired_interrupt else "backup_validation_failed",
                       error_type=type(exc).__name__, sqlite_error_code=getattr(exc, "sqlite_errorname", ""))
    except (OSError, ValueError, TypeError) as exc:
        return failure("backup_validation_failed", error_type=type(exc).__name__)


def validate_backup(root: str | Path, backup_name: str = "", *, directory: str | Path | None = None, deadline: float | None = None) -> dict:
    if deadline is not None:
        return _validate_named_backup_until(root, backup_name, directory=directory, deadline=deadline)
    backups = list_backups(root, directory=directory)
    if backup_name:
        backups = [b for b in backups if b["name"] == backup_name]
    results = []
    for item in backups:
        path = Path(item["path"])
        expected = item.get("sha256")
        actual = ""
        integrity = False
        try:
            archive_identity = assert_archive_standalone(path)
            actual = sha256_file(path)
            if actual and item.get("valid") and expected == actual:
                with closing(connect_archive_readonly(path)) as conn:
                    pinned_digest = sha256_file(path)
                    integrity = (pinned_digest == expected
                                 and [row[0] for row in conn.execute("PRAGMA integrity_check")] == ["ok"]
                                 and assert_archive_standalone(path) == archive_identity)
        except (OSError, ValueError, sqlite3.Error):
            integrity = False
        results.append({"name": item["name"], "ok": integrity, "expected": expected, "actual": actual})
    return {"ok": all(r["ok"] for r in results) if results else False, "validated": len(results), "results": results}


def apply_backup_retention(root: str | Path, *, directory: str | Path | None = None, max_files: int | None = None, deadline: float | None = None) -> dict:
    max_files = int(os.getenv("DATA_BACKUP_MAX_FILES", "30") or 30) if max_files is None else int(max_files)
    removed = []
    preserved = []
    errors = []
    stage = "RETENTION_INVENTORY"
    deadline_args = {"deadline": deadline} if deadline is not None else {}
    try:
        _check_backup_deadline(deadline)
        backups = list_backups(root, directory=directory, **deadline_args)
        _check_backup_deadline(deadline)
        for item in backups:
            _check_backup_deadline(deadline)
            if not Path(item["path"]).with_suffix(".json").is_file():
                preserved.append(item["name"])
        paired = [item for item in backups if item["name"] not in preserved]
        if len(paired) <= max_files or max_files < 1:
            return {"ok": True, "removed": removed, "kept": len(backups),
                    "preserved_unmanifested": preserved}
        stage = "RETENTION_VALIDATION"
        verified = None
        for item in paired:
            _check_backup_deadline(deadline)
            if item["valid"]:
                checked = validate_backup(root, item["name"], directory=directory, **deadline_args)
                _check_backup_deadline(deadline)
                if checked["ok"]:
                    verified = item
                    break
        if verified is None:
            return {"ok": False, "removed": [], "kept": len(backups), "error": "no_verified_backup_to_preserve",
                    "preserved_unmanifested": preserved}
        ordered = [verified] + [item for item in paired if item["name"] != verified["name"]]
        stage = "RETENTION_DELETE"
        for item in ordered[max_files:]:
            _check_backup_deadline(deadline)
            try:
                manifest = Path(item["path"]).with_suffix(".json")
                if not manifest.is_file():
                    preserved.append(item["name"])
                    continue
                _check_backup_deadline(deadline)
                Path(item["path"]).unlink(missing_ok=True)
                manifest.unlink(missing_ok=True)
                removed.append(item["name"])
            except OSError as exc:
                errors.append({"name": item["name"], "error": str(exc)[:200]})
            _check_backup_deadline(deadline)
        stage = "RETENTION_INVENTORY"
        kept = len(list_backups(root, directory=directory, **deadline_args))
        _check_backup_deadline(deadline)
        return {"ok": not errors, "removed": removed, "kept": kept,
                "errors": errors, "preserved_unmanifested": preserved}
    except sqlite3.Error:
        if deadline is None or time.monotonic() < deadline:
            raise
        return {"ok": False, "removed": removed, "kept": None, "error": "backup_snapshot_timeout",
                "failure_stage": stage, "errors": errors, "preserved_unmanifested": preserved}


def restore_sqlite_backup(db_path: str | Path, root: str | Path, backup_name: str, app_version: str,
                          *, directory: str | Path | None = None, max_files: int | None = None) -> dict:
    """Explicit admin restore through SQLite, with verified staging and recovery copy."""
    target = Path(db_path)
    if not target.is_file():
        return {"ok": False, "error": "database_missing"}
    staged = None
    safety = {}
    try:
        selected = next((item for item in list_backups(root, directory=directory) if item["name"] == backup_name), None)
        if selected is None:
            return {"ok": False, "error": "backup_not_found"}
        if not validate_backup(root, backup_name, directory=directory)["ok"]:
            return {"ok": False, "error": "backup_validation_failed"}
        folder = Path(selected["path"]).parent
        handle, temporary_name = tempfile.mkstemp(prefix=".restore-", suffix=".partial", dir=folder)
        os.close(handle)
        staged = Path(temporary_name)
        shutil.copyfile(selected["path"], staged)
        # Recheck copied bytes; subsequent retention may remove the selected original.
        if sha256_file(staged) != selected["sha256"]:
            return {"ok": False, "error": "backup_validation_failed"}
        with closing(connect_archive_readonly(staged)) as source:
            if [row[0] for row in source.execute("PRAGMA integrity_check")] != ["ok"]:
                return {"ok": False, "error": "backup_validation_failed"}
            safety = create_sqlite_backup(target, root, app_version, backup_type="pre_restore_" + backup_name,
                                           directory=folder, max_files=max_files)
            if not safety.get("ok") or safety.get("backup_created") is not True:
                return {"ok": False, "error": "safety_backup_failed", "safety": safety}
            # File replacement bypasses SQLite's WAL/locking protocol. The backup API
            # applies a transaction to the live database and existing connections.
            deadline = time.monotonic() + 15
            def progress(status, remaining, total):
                if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() >= deadline:
                    raise sqlite3.OperationalError("restore_database_busy")
            with closing(sqlite3.connect(str(target), timeout=15)) as destination:
                source.backup(destination, pages=256, progress=progress, sleep=0.05)
        return {"ok": True, "restored": backup_name, "safety_backup": safety["backup_file"]}
    except (OSError, sqlite3.Error) as exc:
        return {"ok": False, "error": "backup_restore_failed", "detail": str(exc)[:300],
                "safety_backup": safety.get("backup_file")}
    finally:
        if staged is not None:
            # SQLite may create empty WAL/cache files while reading a legacy
            # WAL-mode staged copy. Remove only this unique private staging
            # file and its exact auxiliaries, never the selected archive.
            for suffix in ("-wal", "-shm", "-journal", ""):
                staged.with_name(staged.name + suffix).unlink(missing_ok=True)


def export_table_csv(db_path: str | Path, root: str | Path, table: str) -> dict:
    if table not in CRITICAL_TABLES:
        return {"ok": False, "error": "Tabla no permitida para export seguro."}
    if not Path(db_path).exists():
        return {"ok": False, "error": "DB no encontrada."}
    out_dir = Path(root) / "data" / "exports"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"nemesis_export_{table}_{now_stamp()}.csv"
    conn = None
    try:
        conn = connect_readonly(db_path)
        rows = conn.execute(f"SELECT * FROM {table}").fetchall()
        if not rows:
            out.write_text("", encoding="utf-8")
        else:
            columns = rows[0].keys()
            with out.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=columns)
                writer.writeheader()
                for row in rows:
                    writer.writerow(dict(row))
        return {"ok": True, "file": out.name, "path": str(out), "classification": OWNERSHIP.get(table, "unknown")}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:300]}
    finally:
        if conn is not None:
            conn.close()
