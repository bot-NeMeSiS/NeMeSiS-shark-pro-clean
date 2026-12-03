"""Transactional evidence for repeated startup cleanup, never a data inventory.

Only the existing startup caller opts in. Normal DML must retain these exact
triggers; supported restore replaces the complete coherent SQLite snapshot.
Unknown schema/policy/control or a partial installation always takes the full
legacy scan. This module owns no connection, transaction or progress handler.
"""
from dataclasses import dataclass
import hashlib
import json
import re
import sqlite3
import sys
import types
import unicodedata

MAX_GENERATION = (1 << 63) - 1
STATE = "startup_cleanup_generation"
STATE_SQL = (f"CREATE TABLE {STATE}(singleton INTEGER PRIMARY KEY CHECK(singleton=1),"
             "generation INTEGER,validated_generation INTEGER,policy_hash TEXT,schema_cookie INTEGER)")
_FIELDS = ("id", "home_team", "away_team", "source")
_CHANGED = " OR ".join(
    f"typeof(OLD.{field}) != typeof(NEW.{field}) OR "
    f"(OLD.{field} COLLATE BINARY) IS NOT (NEW.{field} COLLATE BINARY)" for field in _FIELDS)
_BUMP = (f"UPDATE {STATE} SET generation=CASE WHEN typeof(generation)='integer' "
         f"AND generation>=0 AND generation<{MAX_GENERATION} THEN generation+1 ELSE NULL END WHERE singleton=1;")
TRIGGERS = {
    "startup_cleanup_insert": f"CREATE TRIGGER startup_cleanup_insert AFTER INSERT ON matches BEGIN {_BUMP} END",
    "startup_cleanup_delete": f"CREATE TRIGGER startup_cleanup_delete AFTER DELETE ON matches BEGIN {_BUMP} END",
    "startup_cleanup_update": ("CREATE TRIGGER startup_cleanup_update AFTER UPDATE OF id,home_team,away_team,source "
                               f"ON matches WHEN {_CHANGED} BEGIN {_BUMP} END"),
}
FULL_READ = "SELECT id, home_team, away_team, source FROM matches"


def _constant(value):
    if isinstance(value, types.CodeType):
        return ["code", _code_shape(value)]
    if type(value) is tuple:
        return ["tuple", [_constant(item) for item in value]]
    if type(value) is frozenset:
        return ["frozenset", sorted([_constant(item) for item in value], key=repr)]
    if value is None or type(value) in (str, int, float, bool, bytes):
        return [type(value).__name__, repr(value)]
    raise TypeError("Unknown cleanup policy constant")


def _code_shape(code):
    # co_code is stable through CPython specialization; marshal(code) is not.
    return {"bytecode": code.co_code.hex(), "constants": [_constant(v) for v in code.co_consts],
            "names": code.co_names, "variables": code.co_varnames, "free": code.co_freevars,
            "cells": code.co_cellvars, "flags": code.co_flags, "args": code.co_argcount,
            "kwonly": code.co_kwonlyargcount, "posonly": code.co_posonlyargcount}


def _policy(cleanup, normalizer, fake_names):
    if type(fake_names) not in (set, frozenset) or any(type(v) is not str for v in fake_names):
        raise TypeError("Unknown fake-name policy")
    functions = {name: value for name, value in globals().items()
                 if type(value) is types.FunctionType and value.__module__ == __name__}
    functions.update(effective_cleanup=cleanup, effective_normalizer=normalizer)
    functions.update({"read_" + name: method for name, method in vars(_ReadCompletion).items()
                      if type(method) is types.FunctionType})
    if any(type(f) is not types.FunctionType or f.__closure__ or f.__defaults__ or f.__kwdefaults__
           for f in functions.values()):
        raise TypeError("Unknown effective cleanup callable")
    value = {"functions": {name: _code_shape(f.__code__) for name, f in functions.items()},
             "fake_names": sorted(fake_names), "unicode": unicodedata.unidata_version,
             "python": tuple(sys.version_info[:3]), "sqlite": sqlite3.sqlite_version,
             "state": STATE_SQL, "triggers": TRIGGERS, "fields": _FIELDS, "read": FULL_READ}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()


def _schema(conn):
    row = conn.execute("SELECT CASE WHEN length(sql)<=16384 THEN sql END FROM main.sqlite_master "
                       "WHERE type='table' AND name='matches'").fetchone()
    if row is None or type(row[0]) is not str:
        return None
    # Recognize the App's simple canonical declarations, including its later
    # simple ADD COLUMN migrations. Do not infer a legacy collation from xinfo.
    sql = row[0]
    match = re.fullmatch(r"CREATE TABLE matches\s*\((.*)\)", sql, re.DOTALL | re.IGNORECASE)
    if not match:
        return None
    columns = {}
    for declaration in match[1].split(","):
        column = re.fullmatch(
            r"\s*([a-z_][a-z_0-9]*)\s+(TEXT|INTEGER|REAL|BLOB|NUMERIC)"
            r"(\s+PRIMARY KEY)?(\s+NOT NULL)?(\s+DEFAULT\s+(?:-?[0-9]+|'[a-z_0-9]*'))?\s*",
            declaration, re.IGNORECASE)
        if not column or column[1].lower() in columns:
            return None
        columns[column[1].lower()] = " ".join(declaration.upper().split())
    expected = {"id": "ID TEXT PRIMARY KEY", "home_team": "HOME_TEAM TEXT",
                "away_team": "AWAY_TEAM TEXT", "source": "SOURCE TEXT"}
    if any(columns.get(name) != definition for name, definition in expected.items()):
        return None
    cookie = conn.execute("PRAGMA schema_version").fetchone()[0]
    return (sql, cookie) if type(cookie) is int and cookie >= 0 else None


def _admitted(conn):
    return (type(conn) is sqlite3.Connection and conn.in_transaction
            and conn.execute("PRAGMA query_only").fetchone()[0] == 0
            and conn.execute("PRAGMA writable_schema").fetchone()[0] == 0
            and all(row[1] in {"main", "temp"} for row in conn.execute("PRAGMA database_list"))
            and conn.execute("SELECT 1 FROM sqlite_temp_master LIMIT 1").fetchone() is None)


def _definitions(conn):
    rows = conn.execute("SELECT name,CASE WHEN length(sql)<=4096 THEN sql END FROM main.sqlite_master "
                        "WHERE type='trigger' AND tbl_name IN ('matches',?) LIMIT 4", (STATE,)).fetchall()
    return {row[0]: row[1] for row in rows}


def _state(conn):
    definition = conn.execute("SELECT CASE WHEN length(sql)<=1024 THEN sql END "
                              "FROM main.sqlite_master WHERE name=?", (STATE,)).fetchone()
    if definition is None or definition[0] != STATE_SQL:
        return None
    rows = conn.execute(
        f"SELECT singleton,CASE WHEN typeof(generation)='integer' THEN generation END,"
        "CASE WHEN typeof(validated_generation)='integer' THEN validated_generation END,"
        "CASE WHEN typeof(policy_hash)='text' AND length(policy_hash)=64 THEN policy_hash END,"
        "CASE WHEN typeof(schema_cookie)='integer' THEN schema_cookie END "
        f"FROM main.{STATE} LIMIT 2").fetchall()
    if len(rows) != 1 or type(rows[0][0]) is not int or rows[0][0] != 1:
        return None
    return tuple(rows[0][1:])


def _valid_generation(value):
    return type(value) is int and 0 <= value < MAX_GENERATION


@dataclass(frozen=True)
class _Evidence:
    connection: sqlite3.Connection
    generation: int
    policy: str
    schema: tuple
    unchanged: bool


def _prepare(conn, cleanup, normalizer, fake_names):
    if not _admitted(conn):
        return None
    schema = _schema(conn)
    if schema is None:
        return None
    # query_only=0 is not proof of writable storage (URI mode=ro also has0).
    # A zero-row native write requires SQLite's real write capability without
    # changing data, firing row triggers or adding a transaction/commit. The
    # actual App caller already owns its write transaction from migrations.
    conn.execute("UPDATE main.matches SET source=source WHERE 0")
    policy = _policy(cleanup, normalizer, fake_names)
    objects = conn.execute("SELECT name FROM main.sqlite_master WHERE name IN (?,?,?,?) LIMIT 4",
                           (STATE, *TRIGGERS)).fetchall()
    if not objects:
        # Never repair or overwrite unknown/partial control. These statements
        # remain in the already-open caller transaction and make no commit.
        if _definitions(conn):
            return None
        # A local savepoint never confirms the already-open outer transaction.
        # Failure must not leave our partially installed triggers affecting the
        # fallback scan, or roll back migrations that belong to the caller.
        conn.execute("SAVEPOINT nemesis_cleanup_generation_install")
        try:
            conn.execute(STATE_SQL)
            conn.execute(f"INSERT INTO {STATE}(singleton,generation) VALUES(1,0)")
            for statement in TRIGGERS.values():
                conn.execute(statement)
            conn.execute("RELEASE nemesis_cleanup_generation_install")
        except sqlite3.Error:
            if conn.in_transaction:
                conn.execute("ROLLBACK TO nemesis_cleanup_generation_install")
                conn.execute("RELEASE nemesis_cleanup_generation_install")
            raise
        schema = _schema(conn)
    if schema is None or _definitions(conn) != TRIGGERS:
        return None
    state = _state(conn)
    if state is None or not _valid_generation(state[0]):
        return None
    gen, validated, stored_policy, stored_schema = state
    unchanged = (_valid_generation(validated) and validated == gen and stored_policy == policy
                 and type(stored_schema) is int and stored_schema == schema[1])
    return _Evidence(conn, gen, policy, schema, unchanged)


class _ReadCompletion:
    """Delegate the actual legacy cursor; only observe its complete full read."""
    def __init__(self, cursor):
        self._cursor = cursor
        self.connection = cursor.connection
        self.complete = False
        self._reading = False

    def execute(self, statement, *args):
        self._reading = statement == FULL_READ
        if self._reading:
            self.complete = False
        return self._cursor.execute(statement, *args)

    def fetchmany(self, size):
        batch = self._cursor.fetchmany(size)
        if self._reading and not batch:
            self.complete = True
        return batch


def _mark(evidence, cleanup, normalizer, fake_names):
    conn = evidence.connection
    if (not _admitted(conn) or _schema(conn) != evidence.schema or _definitions(conn) != TRIGGERS
            or _policy(cleanup, normalizer, fake_names) != evidence.policy):
        return
    conn.execute(f"UPDATE {STATE} SET validated_generation=?,policy_hash=?,schema_cookie=? "
                 "WHERE singleton=1 AND typeof(generation)='integer' AND generation=?",
                 (evidence.generation, evidence.policy, evidence.schema[1], evidence.generation))


def run_startup_cleanup(cursor, cleanup, normalizer, fake_names):
    """Same public cleanup result; fallback preserves the complete legacy path."""
    conn = cursor.connection
    caller_transaction = conn.in_transaction
    try:
        evidence = _prepare(conn, cleanup, normalizer, fake_names)
    except (sqlite3.Error, TypeError, ValueError, AttributeError):
        # SQLite may abort the entire caller transaction on INTERRUPT. Do not
        # silently continue startup and later commit after losing migrations.
        if caller_transaction and not conn.in_transaction:
            raise
        evidence = None
    if evidence is not None and evidence.unchanged:
        return 0
    observed = _ReadCompletion(cursor)
    result = cleanup(observed)
    # A legacy operational read failure also returns zero. Only EOF plus a
    # successful zero-candidate result can establish this conservative mark.
    if evidence is not None and observed.complete and type(result) is int and result == 0:
        try:
            _mark(evidence, cleanup, normalizer, fake_names)
        except (sqlite3.Error, TypeError, ValueError, AttributeError):
            if caller_transaction and not conn.in_transaction:
                raise
    if caller_transaction and not conn.in_transaction:
        raise sqlite3.OperationalError("Startup cleanup lost its caller transaction")
    return result