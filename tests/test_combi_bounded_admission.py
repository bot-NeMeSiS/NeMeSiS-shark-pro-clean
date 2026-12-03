"""Admission before fixed catalogue/pick bounds; owned records only."""
from datetime import timedelta
import sqlite3
import json
from datetime import datetime
from engines.v935_launch_trust_engine import match_status_truth, match_kickoff_madrid

import pytest

from test_combi_advisor_contract import db, NOW, fixture, pick
from test_combi_match_catalogue import quotes, provider_quote_clock
from engines import client_combi_store as store


def _insert(conn, table, row):
    conn.execute("INSERT INTO "+table+"("+",".join('"'+key+'"' for key in row)+") VALUES ("+
                 ",".join("?" for _ in row)+")", list(row.values()))


def _catalogue_population(path, count, mode):
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE matches ADD COLUMN match_date TEXT")
        conn.execute("ALTER TABLE matches ADD COLUMN is_demo TEXT")
        conn.execute("ALTER TABLE matches ADD COLUMN raw_json TEXT")
        conn.execute("DELETE FROM matches WHERE id!='m1'")
        conn.execute("UPDATE matches SET match_date=?", (NOW.date().isoformat(),))
        for index in range(count):
            row = fixture(index+10000)
            row.update(kickoff_iso=(NOW+timedelta(days=1)).isoformat(),
                       match_date=(NOW+timedelta(days=1)).date().isoformat())
            if mode == "terminal": row["status"] = "PST"
            elif mode == "wrong_sport": row["sport_key"] = "tennis"
            elif mode == "demo": row["is_demo"] = "1"
            elif mode == "missing_source": row["source"] = ""
            elif mode == "nested_terminal":
                row["raw_json"] = '{"fixture":{"status":{"short":"FT"}}}'
            _insert(conn, "matches", row)
    quotes(path, ids=(1,))
    provider_quote_clock(path, ids=(1,))


@pytest.mark.parametrize("mode", ["terminal", "wrong_sport", "demo", "missing_source", "nested_terminal"])
def test_valid_quote_is_not_hidden_behind_two_thousand_ineligible_matches(db, mode):
    _catalogue_population(db, 2001, mode)
    before = open(db, "rb").read()
    result = store.read_center(db, "b", now=NOW, catalogue_filters={})["catalogue"]
    assert result["total"] == 1
    match = result["matches"][0]
    assert match["id"] == "m1"
    assert len(match["groups"]) == 1
    assert len(match["groups"][0]["choices"]) == 3
    assert all(choice["eligible"] for choice in match["groups"][0]["choices"])
    assert open(db, "rb").read() == before


def test_catalogue_inside_bound_preserves_existing_canonical_vetoes(db):
    _catalogue_population(db, 3, "terminal")
    result = store.read_center(db, "b", now=NOW, catalogue_filters={})["catalogue"]
    assert result["total"] == 1 and result["matches"][0]["id"] == "m1"
    assert result["scan_limit"] == 2000


def _pick_population(path, count, mode):
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM picks WHERE id!='p1'")
        conn.execute("UPDATE picks SET updated_at=?", ((NOW-timedelta(days=1)).isoformat(),))
        bad_match = fixture(20000)
        if mode == "terminal_match": bad_match["status"] = "PST"
        elif mode == "elapsed_match": bad_match["kickoff_iso"] = (NOW-timedelta(hours=1)).isoformat()
        _insert(conn, "matches", bad_match)
        for index in range(count):
            row = pick(10000+index)
            row.update(match_id="m1",home_team="Local 1",away_team="Visitante 1",
                       updated_at=NOW.isoformat())
            if mode == "settled": row["result_status"] = "won"
            elif mode == "missing_match": row["match_id"] = "absent"
            elif mode in {"terminal_match","elapsed_match"}:
                row.update(match_id=bad_match["id"],home_team=bad_match["home_team"],away_team=bad_match["away_team"])
            elif mode == "restricted": row["membership_required"] = "ELITE"
            elif mode == "invalid_selection": row["selection"] = "over 2.5"
            _insert(conn, "picks", row)
    quotes(path, ids=(1,))
    provider_quote_clock(path, ids=(1,))


@pytest.mark.parametrize("mode", [
    "settled", "missing_match", "terminal_match", "elapsed_match", "restricted", "invalid_selection",
])
def test_valid_published_selection_is_not_hidden_behind_two_hundred_ineligible_rows(db, mode):
    _pick_population(db, 201, mode)
    before = open(db, "rb").read()
    result = store.read_center(db, "b", now=NOW)
    assert [row["id"] for row in result["candidates"]] == ["p1"]
    assert result["sample_limit"] == 200
    assert open(db, "rb").read() == before


def test_picks_inside_bound_keep_the_blocked_explanations(db):
    _pick_population(db, 3, "settled")
    result = store.read_center(db, "b", now=NOW)
    assert [row["id"] for row in result["candidates"]] == ["p1"]
    assert len(result["blocked"]) == 3
    assert result["sample_limit"] == 200


@pytest.mark.parametrize("field", [
    "lifecycle", "v935_lifecycle", "v935_raw_lifecycle", "match_status",
    "fixture_status", "sports_status", "provider_status", "status_short",
    "short_status", "status_code", "strStatus", "strProgress", "progress",
    "safe_status", "client_status_label", "live_status_label", "calendar_status",
])
def test_optional_terminal_fields_are_classified_by_the_real_engine(db, field):
    _catalogue_population(db, 0, "terminal")
    with sqlite3.connect(db) as conn:
        conn.execute('ALTER TABLE matches ADD COLUMN "'+field+'" TEXT')
        conn.execute('UPDATE matches SET "'+field+'"=? WHERE id=?', ("PST", "m1"))
        conn.row_factory = sqlite3.Row
        raw = dict(conn.execute("SELECT * FROM matches WHERE id='m1'").fetchone())
    assert match_status_truth(raw, now=NOW)["lifecycle"] == "POSTPONED"
    assert store.read_center(db, "b", now=NOW, catalogue_filters={})["catalogue"]["total"] == 0


@pytest.mark.parametrize(("field", "payload"), [
    ("raw_json", '{"status":"FT"}'),
    ("raw_json", '{"fixture":{"status":{"short":"FT"}}}'),
    ("payload_json", '{"fixture":{"status":{"short":"CANC"}}}'),
])
def test_nested_canonical_terminal_signals_keep_their_veto(db, field, payload):
    _catalogue_population(db, 0, "terminal")
    with sqlite3.connect(db) as conn:
        if field != "raw_json":
            conn.execute('ALTER TABLE matches ADD COLUMN "'+field+'" TEXT')
        conn.execute('UPDATE matches SET "'+field+'"=? WHERE id=?', (payload, "m1"))
        conn.row_factory = sqlite3.Row
        raw = dict(conn.execute("SELECT * FROM matches WHERE id='m1'").fetchone())
    assert match_status_truth(raw, now=NOW)["lifecycle"] not in {"UPCOMING", "LIVE"}
    assert store.read_center(db, "b", now=NOW, catalogue_filters={})["catalogue"]["total"] == 0


@pytest.mark.parametrize("payload", [
    sqlite3.Binary(b'{"fixture":{"status":{"short":"FT"}}}'),
    '{"status":"FT","opaque":"' + "a"*200000 + '"}',
    chr(0) + "a"*200001,
])
def test_nontext_and_oversized_payload_semantics_are_not_reinterpreted(db, payload):
    _catalogue_population(db, 0, "terminal")
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE matches SET raw_json=? WHERE id='m1'", (payload,))
        conn.row_factory = sqlite3.Row
        raw = dict(conn.execute("SELECT * FROM matches WHERE id='m1'").fetchone())
    assert match_status_truth(raw, now=NOW)["lifecycle"] == "UPCOMING"
    cat = store.read_center(db, "b", now=NOW, catalogue_filters={})["catalogue"]
    assert cat["total"] == 1 and cat["matches"][0]["id"] == "m1"


def test_current_filters_precede_catalogue_bound(db):
    _catalogue_population(db, 2001, "other_day")
    result = store.read_center(db, "b", now=NOW, catalogue_filters={"day":"2026-09-22"})["catalogue"]
    assert result["total"] == 1 and result["matches"][0]["id"] == "m1"


def test_wide_legacy_schema_does_not_expand_callback_arguments(db):
    _catalogue_population(db, 0, "terminal")
    with sqlite3.connect(db) as conn:
        for i in range(130):
            conn.execute('ALTER TABLE matches ADD COLUMN "unused_'+str(i)+'" TEXT')
        conn.execute("UPDATE matches SET unused_0=?", ("z"*262144,))
    before = open(db, "rb").read()
    result = store.read_center(db, "b", now=NOW, catalogue_filters={})
    assert result["catalogue"]["total"] == 1
    assert [p["id"] for p in result["candidates"]] == ["p1"]
    assert open(db, "rb").read() == before


def test_minimal_optional_schema_keeps_unknown_quote_blocked(tmp_path):
    path = str(tmp_path/"minimal.sqlite")
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE users(id TEXT PRIMARY KEY,membership TEXT)")
        conn.execute("INSERT INTO users VALUES ('u','PRO')")
        conn.execute("CREATE TABLE matches(id TEXT PRIMARY KEY,home_team TEXT,away_team TEXT,sport_key TEXT,source TEXT,match_date TEXT,kickoff_time TEXT)")
        conn.execute("INSERT INTO matches VALUES ('m','H','A','soccer','API-Football','2026-09-22','15:00')")
        conn.execute("CREATE TABLE picks(id TEXT PRIMARY KEY,match_id TEXT,status TEXT,market TEXT,selection TEXT)")
        conn.execute("INSERT INTO picks VALUES ('p','m','published','1x2','1')")
    before = open(path, "rb").read()
    result = store.read_center(path, "u", now=NOW, catalogue_filters={})
    assert result["catalogue"]["total"] == 1
    assert result["catalogue"]["matches"][0]["kickoff"].startswith("2026-09-22T15:00")
    assert result["catalogue"]["matches"][0]["groups"] == []
    assert result["candidates"] == []
    assert len(result["blocked"]) == 1
    assert open(path, "rb").read() == before


def test_incoherent_teams_do_not_displace_current_selection(db):
    _pick_population(db, 201, "wrong_team")
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE picks SET home_team='Different owner' WHERE id!='p1'")
    result = store.read_center(db, "b", now=NOW)
    assert [row["id"] for row in result["candidates"]] == ["p1"]


def test_draft_visibility_and_explicit_selection_still_revalidate(db):
    _pick_population(db, 201, "settled")
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE picks SET status='DRAFT' WHERE id!='p1'")
    free = store.read_center(db, "f", now=NOW)
    assert free["candidates"] == [] and free["blocked"] == []
    with store.connection(db) as conn:
        user = store.actor(conn, "b", NOW)
        explicit = store.candidates(conn, user, NOW, ids=["p10000", "p1"])
    assert {row["id"]:row["eligible"] for row in explicit} == {"p10000":False,"p1":True}


def test_ineligible_duplicate_match_id_does_not_multiply_sample(db):
    _pick_population(db, 0, "settled")
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO matches SELECT * FROM matches WHERE id='m1'")
        conn.execute("UPDATE matches SET status='PST' WHERE rowid=(SELECT MAX(rowid) FROM matches WHERE id='m1')")
    result = store.read_center(db, "b", now=NOW)
    # The existing authoritative batch owns the record, never the ranking hint.
    assert result["candidates"] == []
    assert [row["id"] for row in result["blocked"]] == ["p1"]


def test_catalogue_bound_and_quote_completeness_remain_explicit(db):
    _catalogue_population(db, 2001, "eligible")
    result = store.read_center(db, "b", now=NOW, catalogue_filters={})["catalogue"]
    assert result["truncated"] is True and result["total"] == 2000
    assert result["scan_limit"] == 2000 and len(result["matches"]) <= 24


def test_owned_scan_cost_is_recorded_without_global_python_materialization(db, monkeypatch, record_property):
    import time
    import tracemalloc
    from engines import combi_match_catalogue as catalogue
    _catalogue_population(db, 45377, "terminal")
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE UNIQUE INDEX qa_match_id ON matches(id)")
    calls = 0
    actual = catalogue._catalogue_item if hasattr(catalogue, "_catalogue_item") else None
    if actual:
        def measured(*args):
            nonlocal calls
            calls += 1
            return actual(*args)
        monkeypatch.setattr(catalogue, "_catalogue_item", measured)
    tracemalloc.start()
    start, cpu = time.perf_counter(), time.thread_time()
    result = store.read_center(db, "b", now=NOW, catalogue_filters={})
    elapsed, cpu_seconds = time.perf_counter()-start, time.thread_time()-cpu
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    metrics = {"rows":45378,"catalogue_item_calls":calls,"elapsed_seconds":elapsed,
               "thread_cpu_seconds":cpu_seconds,"python_peak_bytes":peak,"python_current_bytes":current,
               "catalogue_total":result["catalogue"]["total"],
               "returned_matches":len(result["catalogue"]["matches"]),
               "sample_limit":result["sample_limit"],"scan_limit":result["catalogue"]["scan_limit"]}
    record_property("owned_cost", json.dumps(metrics, sort_keys=True))
    assert result["catalogue"]["total"] == 1
    assert len(result["catalogue"]["matches"]) == 1
    assert result["sample_limit"] == 200 and result["catalogue"]["scan_limit"] == 2000


def test_cheap_terminal_text_veto_is_only_a_subset_of_canonical_truth(db):
    from engines.v935_launch_trust_engine import (
        _FINISHED_STATUS_KEYS, _POSTPONED_STATUS_KEYS, _RESULT_PENDING_STATUS_KEYS,
        _SUSPENDED_STATUS_KEYS, _CANCELLED_STATUS_KEYS, _ABANDONED_STATUS_KEYS)
    statuses = sorted(_FINISHED_STATUS_KEYS | _POSTPONED_STATUS_KEYS |
                      _RESULT_PENDING_STATUS_KEYS | _SUSPENDED_STATUS_KEYS |
                      _CANCELLED_STATUS_KEYS | _ABANDONED_STATUS_KEYS)
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM matches")
        for index, status in enumerate(statuses):
            row = fixture(index+1)
            row["status"] = status
            assert match_status_truth(row, now=NOW)["lifecycle"] != "UPCOMING"
            _insert(conn, "matches", row)
    cat = store.read_center(db, "b", now=NOW, catalogue_filters={})["catalogue"]
    assert cat["total"] == 0


def test_blob_status_is_not_reinterpreted_as_a_textual_terminal(db):
    _catalogue_population(db, 0, "terminal")
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE matches SET status=? WHERE id='m1'", (sqlite3.Binary(b"PST"),))
        conn.row_factory = sqlite3.Row
        raw = dict(conn.execute("SELECT * FROM matches WHERE id='m1'").fetchone())
    assert match_status_truth(raw, now=NOW)["lifecycle"] == "UPCOMING"
    cat = store.read_center(db, "b", now=NOW, catalogue_filters={})["catalogue"]
    assert cat["total"] == 1 and cat["matches"][0]["id"] == "m1"


def test_ambiguous_owned_population_records_the_remaining_linear_work(db, record_property):
    import time
    _catalogue_population(db, 45377, "nested_terminal")
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE UNIQUE INDEX qa_match_id ON matches(id)")
    start, cpu = time.perf_counter(), time.thread_time()
    result = store.read_center(db, "b", now=NOW, catalogue_filters={})
    metrics = {"rows":45378,"shape":"NS_with_nested_terminal","tracemalloc":False,
               "elapsed_seconds":time.perf_counter()-start,
               "thread_cpu_seconds":time.thread_time()-cpu,
               "catalogue_total":result["catalogue"]["total"]}
    record_property("owned_ambiguous_cost", json.dumps(metrics, sort_keys=True))
    assert result["catalogue"]["total"] == 1
    assert result["catalogue"]["scan_limit"] == 2000 and result["sample_limit"] == 200



def test_oversized_nul_payload_does_not_cross_into_python_callback():
    conn=sqlite3.connect(':memory:')
    try:
        conn.execute('CREATE TABLE matches(raw_json TEXT)')
        opaque=chr(0)+'x'*200001
        assert len(opaque)==200002 and opaque[0]==chr(0)
        conn.execute('INSERT INTO matches VALUES(?)',(opaque,))
        seen=[]
        def predicate(row):
            value=row.get('raw_json')
            seen.append(None if value is None else len(value))
            return True
        expression=store._admission_sql(conn,'owned_payload_bound',
            (('m',{'raw_json'},('raw_json',)),),predicate)
        assert conn.execute('SELECT '+expression+' FROM matches m').fetchone()==(1,)
        assert seen==[None]
    finally:
        conn.close()


@pytest.mark.parametrize('payload',[
    '{"fixture":{"status":{"short":"NS"}}}',
    json.dumps({'opaque':chr(0x1f600)*50001},ensure_ascii=False),
])
def test_valid_text_projection_preserves_character_limit_and_original_bytes(payload):
    if 'opaque' in json.loads(payload):
        assert len(payload)<200000<len(payload.encode('utf-8'))
    conn=sqlite3.connect(':memory:')
    try:
        conn.execute('CREATE TABLE matches(raw_json TEXT)')
        conn.execute('INSERT INTO matches VALUES(?)',(payload,))
        seen=[]
        def predicate(row):
            seen.append(row.get('raw_json'))
            return True
        expression=store._admission_sql(conn,'owned_payload_control',
            (('m',{'raw_json'},('raw_json',)),),predicate)
        assert conn.execute('SELECT '+expression+' FROM matches m').fetchone()==(1,)
        assert seen==[payload]
    finally:
        conn.close()


def test_oversized_invalid_sqlite_text_is_bounded_before_utf8_transfer():
    conn=sqlite3.connect(':memory:')
    try:
        conn.execute('CREATE TABLE matches(raw_json TEXT)')
        opaque=bytes([0xf8,0x88,0x80,0x80,0x80])*180000
        conn.execute('INSERT INTO matches VALUES(CAST(? AS TEXT))',(sqlite3.Binary(opaque),))
        assert conn.execute('SELECT length(raw_json),length(CAST(raw_json AS BLOB)) FROM matches').fetchone()==(180000,900000)
        seen=[]
        def predicate(row):
            seen.append(row.get('raw_json'))
            return True
        expression=store._admission_sql(conn,'owned_invalid_text_bound',
            (('m',{'raw_json'},('raw_json',)),),predicate)
        assert conn.execute('SELECT '+expression+' FROM matches m').fetchone()==(1,)
        assert seen==[None]
    finally:
        conn.close()
