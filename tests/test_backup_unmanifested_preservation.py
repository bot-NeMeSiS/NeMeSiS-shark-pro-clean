"""Unmanifested candidates are preserved; disposable SQLite/files only."""
from pathlib import Path
from types import SimpleNamespace
import os
import sqlite3

import pytest
from engines import data_vault_engine as vault
from test_data_vault_atomic import backup_source


@pytest.mark.parametrize("newer", [False, True])
def test_retention_keeps_unmanifested_candidate_outside_pair_limit(backup_source, newer):
    source, root = backup_source
    verified = vault.create_sqlite_backup(source, root, "SYNTHETIC_QA")
    assert verified["ok"]
    folder = Path(verified["path"]).parent
    candidate = folder / "database_unmanifested.db"
    content = source.read_bytes()
    candidate.write_bytes(content)
    stamp = Path(verified["path"]).stat().st_mtime + (60 if newer else -60)
    os.utime(candidate, (stamp, stamp))
    result = vault.apply_backup_retention(root, max_files=1)
    assert candidate.exists() and candidate.read_bytes() == content
    assert result["removed"] == [] and result["kept"] == 2
    assert candidate.name in result["preserved_unmanifested"]
    assert vault.validate_backup(root, verified["backup_file"])["ok"]
    assert not vault.validate_backup(root, candidate.name)["ok"]


def test_capacity_does_not_reclaim_an_unmanifested_candidate(backup_source, monkeypatch):
    source, root = backup_source
    folder = vault.backup_dir(root)
    folder.mkdir()
    candidate = folder / "database_unmanifested.db"
    content = source.read_bytes()
    candidate.write_bytes(content)
    monkeypatch.setattr(vault, "_sqlite_snapshot_estimate_bytes", lambda _: 1024)
    monkeypatch.setattr(vault.shutil, "disk_usage", lambda _: SimpleNamespace(free=1024, total=2**30))
    result = vault.ensure_backup_capacity(source, root)
    assert candidate.exists() and candidate.read_bytes() == content
    assert result["ok"] is False and result["error"] == "backup_storage_insufficient"
    assert result["removed"] == [] and result["preserved_verified"] == ""
    assert candidate.name in result["preserved_unmanifested"]


def test_pair_delete_rechecks_manifest_before_unlink(backup_source):
    source, root = backup_source
    made = vault.create_sqlite_backup(source, root, "SYNTHETIC_QA")
    assert made["ok"]
    item = vault.list_backups(root)[0]
    data = Path(item["path"]).read_bytes()
    Path(item["path"]).with_suffix(".json").unlink()
    assert vault._delete_backup_item(item) is False
    assert Path(item["path"]).read_bytes() == data


def test_retention_still_limits_known_pairs_without_counting_unknowns(backup_source):
    source, root = backup_source
    first = vault.create_sqlite_backup(source, root, "SYNTHETIC_QA")
    second = vault.create_sqlite_backup(source, root, "SYNTHETIC_QA")
    assert first["ok"] and second["ok"] and first["path"] != second["path"]
    old, latest = Path(first["path"]), Path(second["path"])
    stamp = latest.stat().st_mtime
    os.utime(old, (stamp - 60, stamp - 60))
    unknown = latest.parent / "database_unknown.db"
    unknown.write_bytes(b"retain for review")
    os.utime(unknown, (stamp + 60, stamp + 60))
    result = vault.apply_backup_retention(root, max_files=1)
    assert result["ok"] and result["removed"] == [old.name]
    assert not old.exists() and not old.with_suffix(".json").exists()
    assert latest.exists() and vault.validate_backup(root, latest.name)["ok"]
    assert unknown.read_bytes() == b"retain for review"
    assert result["kept"] == 2 and result["preserved_unmanifested"] == [unknown.name]


def test_retention_rechecks_manifest_after_inventory(backup_source, monkeypatch):
    source, root = backup_source
    first = vault.create_sqlite_backup(source, root, "SYNTHETIC_QA")
    second = vault.create_sqlite_backup(source, root, "SYNTHETIC_QA")
    assert first["ok"] and second["ok"]
    old, latest = Path(first["path"]), Path(second["path"])
    assert old != latest
    stamp = latest.stat().st_mtime
    os.utime(old, (stamp - 60, stamp - 60))
    content = old.read_bytes()
    original = vault.validate_backup
    def validation_then_manifest_disappears(*args, **kwargs):
        result = original(*args, **kwargs)
        old.with_suffix(".json").unlink(missing_ok=True)
        return result
    monkeypatch.setattr(vault, "validate_backup", validation_then_manifest_disappears)
    result = vault.apply_backup_retention(root, max_files=1)
    assert result["ok"] and result["removed"] == []
    assert old.read_bytes() == content and latest.exists()
    assert result["preserved_unmanifested"] == [old.name]


def test_capacity_reports_late_manifest_loss_without_deleting_the_file(backup_source, monkeypatch):
    source, root = backup_source
    first = vault.create_sqlite_backup(source, root, "SYNTHETIC_QA")
    second = vault.create_sqlite_backup(source, root, "SYNTHETIC_QA")
    assert first["ok"] and second["ok"]
    old, latest = Path(first["path"]), Path(second["path"])
    assert old != latest
    stamp = latest.stat().st_mtime
    os.utime(old, (stamp - 60, stamp - 60))
    content = old.read_bytes()
    original = vault.validate_backup
    def validation_then_manifest_disappears(*args, **kwargs):
        result = original(*args, **kwargs)
        old.with_suffix(".json").unlink(missing_ok=True)
        return result
    monkeypatch.setattr(vault, "validate_backup", validation_then_manifest_disappears)
    monkeypatch.setattr(vault, "_sqlite_snapshot_estimate_bytes", lambda _: 1024)
    monkeypatch.setattr(vault.shutil, "disk_usage", lambda _: SimpleNamespace(free=1024, total=2**30))
    result = vault.ensure_backup_capacity(source, root)
    assert result["ok"] is False and result["error"] == "backup_storage_insufficient"
    assert result["removed"] == [] and result["preserved_verified"] == latest.name
    assert old.read_bytes() == content and not old.with_suffix(".json").exists()
    assert original(root, latest.name)["ok"]
    assert result["preserved_unmanifested"] == [old.name]


def test_capacity_refused_known_pair_does_not_invent_manifest_loss(backup_source, monkeypatch):
    source, root = backup_source
    first = vault.create_sqlite_backup(source, root, "SYNTHETIC_QA")
    second = vault.create_sqlite_backup(source, root, "SYNTHETIC_QA")
    assert first["ok"] and second["ok"]
    old, latest = Path(first["path"]), Path(second["path"])
    os.utime(old, (latest.stat().st_mtime - 60, latest.stat().st_mtime - 60))
    content = old.read_bytes()
    monkeypatch.setattr(vault, "_delete_backup_item", lambda item: False)
    monkeypatch.setattr(vault, "_sqlite_snapshot_estimate_bytes", lambda _: 1024)
    monkeypatch.setattr(vault.shutil, "disk_usage", lambda _: SimpleNamespace(free=1024, total=2**30))
    result = vault.ensure_backup_capacity(source, root)
    assert result["ok"] is False and result["error"] == "backup_storage_insufficient"
    assert result["removed"] == [] and result["preserved_verified"] == latest.name
    assert result["preserved_unmanifested"] == []
    assert old.read_bytes() == content and vault.validate_backup(root, old.name)["ok"]
    assert vault.validate_backup(root, latest.name)["ok"]


@pytest.mark.parametrize("replacement", ["missing", "directory"])
def test_capacity_does_not_claim_a_missing_or_nonfile_candidate(backup_source, monkeypatch, replacement):
    source, root = backup_source
    first = vault.create_sqlite_backup(source, root, "SYNTHETIC_QA")
    second = vault.create_sqlite_backup(source, root, "SYNTHETIC_QA")
    assert first["ok"] and second["ok"]
    old, latest = Path(first["path"]), Path(second["path"])
    os.utime(old, (latest.stat().st_mtime - 60, latest.stat().st_mtime - 60))
    original = vault.validate_backup
    def candidate_disappears(*args, **kwargs):
        result = original(*args, **kwargs)
        old.with_suffix(".json").unlink(missing_ok=True)
        old.unlink(missing_ok=True)
        if replacement == "directory":
            old.mkdir(exist_ok=True)
        return result
    monkeypatch.setattr(vault, "validate_backup", candidate_disappears)
    monkeypatch.setattr(vault, "_sqlite_snapshot_estimate_bytes", lambda _: 1024)
    monkeypatch.setattr(vault.shutil, "disk_usage", lambda _: SimpleNamespace(free=1024, total=2**30))
    result = vault.ensure_backup_capacity(source, root)
    assert result["ok"] is False and result["error"] == "backup_storage_insufficient"
    assert result["removed"] == [] and result["preserved_unmanifested"] == []
    assert result["preserved_verified"] == latest.name and original(root, latest.name)["ok"]


def test_capacity_expired_refusal_performs_no_extra_custody_probe(backup_source, monkeypatch):
    source, root = backup_source
    first = vault.create_sqlite_backup(source, root, "SYNTHETIC_QA")
    second = vault.create_sqlite_backup(source, root, "SYNTHETIC_QA")
    assert first["ok"] and second["ok"]
    old, latest = Path(first["path"]), Path(second["path"])
    os.utime(old, (latest.stat().st_mtime - 60, latest.stat().st_mtime - 60))
    content = old.read_bytes()
    clock = SimpleNamespace(value=99.0)
    late_probes = []
    original_is_file = Path.is_file
    def observed_is_file(path):
        if path == old and clock.value >= 100:
            late_probes.append(path)
        return original_is_file(path)
    def expired_refusal(item):
        assert item["name"] == old.name
        clock.value = 100.01
        return False
    monkeypatch.setattr(vault.time, "monotonic", lambda: clock.value)
    monkeypatch.setattr(vault, "_delete_backup_item", expired_refusal)
    monkeypatch.setattr(vault, "_sqlite_snapshot_estimate_bytes", lambda _, **kwargs: 1024)
    monkeypatch.setattr(vault.shutil, "disk_usage", lambda _: SimpleNamespace(free=1024, total=2**30))
    monkeypatch.setattr(Path, "is_file", observed_is_file)
    with pytest.raises(sqlite3.OperationalError, match="backup_snapshot_timeout") as stopped:
        vault.ensure_backup_capacity(source, root, deadline=100.0)
    assert late_probes == []
    assert stopped.value.backup_progress["removed"] == []
    assert stopped.value.backup_progress["preserved_unmanifested"] == []
    assert stopped.value.backup_progress["preserved_verified"] == latest.name
    assert old.read_bytes() == content and latest.exists()


@pytest.mark.parametrize("failed_probe", ["backup", "manifest"])
def test_capacity_custody_probe_error_preserves_refusal_semantics(backup_source, monkeypatch, failed_probe):
    source, root = backup_source
    first = vault.create_sqlite_backup(source, root, "SYNTHETIC_QA")
    second = vault.create_sqlite_backup(source, root, "SYNTHETIC_QA")
    assert first["ok"] and second["ok"]
    old, latest = Path(first["path"]), Path(second["path"])
    os.utime(old, (latest.stat().st_mtime - 60, latest.stat().st_mtime - 60))
    content = old.read_bytes()
    failed_path = old if failed_probe == "backup" else old.with_suffix(".json")
    refused = False
    probes = []
    original_is_file = Path.is_file
    def denied_probe(path):
        if refused and path == failed_path:
            probes.append(path)
            raise PermissionError("SYNTHETIC_QA metadata unavailable")
        return original_is_file(path)
    def refuse(item):
        nonlocal refused
        assert item["name"] == old.name
        refused = True
        return False
    monkeypatch.setattr(vault, "_delete_backup_item", refuse)
    monkeypatch.setattr(vault, "_sqlite_snapshot_estimate_bytes", lambda _: 1024)
    monkeypatch.setattr(vault.shutil, "disk_usage", lambda _: SimpleNamespace(free=1024, total=2**30))
    monkeypatch.setattr(Path, "is_file", denied_probe)
    result = vault.ensure_backup_capacity(source, root)
    assert probes == [failed_path]
    assert result["ok"] is False and result["error"] == "backup_storage_insufficient"
    assert result["removed"] == [] and result["preserved_unmanifested"] == []
    assert result["preserved_verified"] == latest.name
    assert old.read_bytes() == content and latest.exists()
