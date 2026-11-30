import json
import multiprocessing
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from obsidian_automation.note_mode_settings import (
    ModeStore, SettingsConflict, SettingsUnavailable, parse_mode_request,
)


def store(tmp_path):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    sqlite3.connect(state / "snapshot.sqlite3").close()
    return ModeStore(SimpleNamespace(state=state))


def test_defaults_save_and_idempotent_nonce(tmp_path):
    db = store(tmp_path)
    initial = db.read()
    assert (initial.mode, initial.anchor_local_time, initial.interval_seconds, initial.scope) == ("off", "00:00", 3600, None)
    assert len(initial.nonce) == 32
    same = db.save(initial, mode="off", anchor_local_time="00:00", interval_seconds=3600, scope=None)
    assert same == initial
    changed = db.save(same, mode="dry_run", anchor_local_time="08:30", interval_seconds=1800, scope="a" * 64)
    assert changed.nonce != same.nonce


def test_cas_race_and_aba(tmp_path):
    db = store(tmp_path)
    before = db.read()
    def attempt():
        return db.save(before, mode="dry_run", anchor_local_time="00:00", interval_seconds=3600, scope="b" * 64)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: _try(attempt), range(2)))
    assert sum(isinstance(x, tuple) and x[0] == "saved" for x in results) == 1
    assert sum(isinstance(x, tuple) and x[0] == "conflict" for x in results) == 1
    assert db.revision(before, None) != db.revision(db.read(), None)


def test_true_aba_rejects_prior_token_without_overwriting(tmp_path):
    db = store(tmp_path)
    a = db.read()
    token_a = db.revision(a, None)
    b = db.save(a, mode="dry_run", anchor_local_time="00:00",
                interval_seconds=3600, scope="b" * 64)
    restored_a = db.save(b, mode="off", anchor_local_time="00:00",
                         interval_seconds=3600, scope=None)
    assert (restored_a.mode, restored_a.anchor_local_time,
            restored_a.interval_seconds, restored_a.scope) == (
                a.mode, a.anchor_local_time, a.interval_seconds, a.scope)
    assert restored_a.nonce != a.nonce
    assert db.revision(restored_a, None) != token_a
    with pytest.raises(SettingsConflict):
        db.save(a, mode="on", anchor_local_time="00:00",
                interval_seconds=3600, scope="c" * 64)
    assert db.read() == restored_a


def _try(fn):
    try:
        return ("saved", fn())
    except SettingsConflict:
        return ("conflict",)


def test_revision_binds_source_and_restart(tmp_path):
    db = store(tmp_path)
    row = db.read()
    token = db.revision(row, ("process", "a" * 64))
    assert token != db.revision(row, ("process", "b" * 64))
    assert token != ModeStore(SimpleNamespace(state=tmp_path / "state")).revision(row, ("process", "a" * 64))


def _revision_in_child(state, queue):
    child = ModeStore(SimpleNamespace(state=state))
    row = child.read()
    queue.put((child.revision(row, ("process", "a" * 64)), row))


def test_revision_changes_across_os_process_and_row_persists(tmp_path):
    db = store(tmp_path)
    row = db.save(db.read(), mode="dry_run", anchor_local_time="08:30",
                  interval_seconds=1800, scope="d" * 64)
    token = db.revision(row, ("process", "a" * 64))
    ctx = multiprocessing.get_context("spawn")
    queue = ctx.Queue()
    process = ctx.Process(target=_revision_in_child,
                          args=(str(tmp_path / "state"), queue))
    process.start()
    child_token, child_row = queue.get(timeout=10)
    process.join(timeout=10)
    assert process.exitcode == 0
    assert child_row == row
    assert child_token != token
    assert db.read() == row


def test_corruption_is_not_overwritten(tmp_path):
    db = store(tmp_path)
    with sqlite3.connect(db.path) as conn:
        conn.execute("UPDATE note_mode_settings SET interval_seconds=61")
    with pytest.raises(SettingsUnavailable):
        db.read()


def test_missing_database_or_directory_is_not_created(tmp_path):
    for state in (tmp_path / "absent-directory",
                  tmp_path / "existing-directory"):
        if state.name == "existing-directory":
            state.mkdir()
        path = state / "snapshot.sqlite3"
        with pytest.raises(SettingsUnavailable):
            ModeStore(SimpleNamespace(state=state))
        assert not path.exists()
        assert state.exists() == (state.name == "existing-directory")


@pytest.mark.parametrize("damage", [
    "DELETE FROM note_mode_settings",
    "UPDATE note_mode_settings SET scope=zeroblob(100000)",  # invalid, not a SQL NULL (Off)
    "UPDATE note_mode_settings SET mode='on',scope=printf('%0100000d', 1)",
    "INSERT INTO note_mode_settings SELECT 'unknown',mode,anchor_local_time,interval_seconds,scope,nonce "
    "FROM note_mode_settings",
    "CREATE TRIGGER unexpected AFTER UPDATE ON note_mode_settings BEGIN SELECT 0; END",
])
def test_malformed_extra_missing_and_oversized_rows_are_rejected(tmp_path, damage):
    db = store(tmp_path)
    row = db.read()
    with sqlite3.connect(db.path) as conn:
        conn.execute(damage)
    before = db.path.read_bytes()
    with pytest.raises(SettingsUnavailable):
        db.read()
    with pytest.raises(SettingsUnavailable):
        db.save(row, mode="on", anchor_local_time="00:00", interval_seconds=3600, scope="e" * 64)
    with pytest.raises(SettingsUnavailable):
        ModeStore(SimpleNamespace(state=db.path.parent))
    assert db.path.read_bytes() == before


@pytest.mark.parametrize("ddl", [
    "CREATE TABLE note_mode_settings (feature TEXT PRIMARY KEY, mode TEXT)",
    "CREATE TABLE note_mode_settings (feature TEXT PRIMARY KEY, mode TEXT NOT NULL, "
    "anchor_local_time TEXT NOT NULL, interval_seconds INTEGER NOT NULL, "
    "scope TEXT, nonce TEXT NOT NULL, extra TEXT)",
])
def test_malformed_schema_is_rejected_without_replacement(tmp_path, ddl):
    state = tmp_path / "state"
    state.mkdir()
    path = state / "snapshot.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute(ddl)
    before = path.read_bytes()
    with pytest.raises(SettingsUnavailable):
        ModeStore(SimpleNamespace(state=state))
    assert path.read_bytes() == before
    with sqlite3.connect(path) as conn:
        assert conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='note_mode_settings'"
        ).fetchone()[0] == ddl


def test_invalid_scope_is_rejected_without_overwrite(tmp_path):
    db = store(tmp_path)
    with sqlite3.connect(db.path) as conn:
        conn.execute("UPDATE note_mode_settings SET mode='on', scope=?",
                     ("not-a-digest",))
    with pytest.raises(SettingsUnavailable):
        db.read()
    with sqlite3.connect(db.path) as conn:
        assert conn.execute(
            "SELECT mode, scope FROM note_mode_settings"
        ).fetchone() == ("on", "not-a-digest")


def test_request_strictness():
    body = {"revision": "c" * 64, "mode": "on", "anchor_local_time": "09:30", "interval_seconds": 1800}
    assert parse_mode_request(json.dumps(body).encode()) == body
    for raw in (
        b'{"revision":"' + b'c' * 64 + b'","revision":"' + b'c' * 64 + b'","mode":"on","anchor_local_time":"00:00","interval_seconds":60}',
        json.dumps({**body, "interval_seconds": True}).encode(),
        json.dumps({**body, "anchor_local_time": "9:30"}).encode(),
        json.dumps({**body, "extra": None}).encode(),
        b"null",
        json.dumps({**body, "interval_seconds": 90}).encode(),
        (b'{"revision":"' + b'c' * 64 +
         b'","mode":{"x":' + b"[" * 40 + b"0" + b"]" * 40 +
         b'},"anchor_local_time":"00:00","interval_seconds":60}'),
        b" " * 4097,
    ):
        with pytest.raises(ValueError):
            parse_mode_request(raw)
