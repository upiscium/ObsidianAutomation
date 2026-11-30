from datetime import date
import os
import sqlite3
import pytest

from obsidian_automation.periodic_create_journal import PendingCreates
from obsidian_automation.periodic_notes import PeriodicNoteError, PeriodicTarget
from obsidian_automation.preview_pending import observe_periodic_pending
from obsidian_automation.subscription_journal import PendingPostings
from obsidian_automation.subscription_plans import SubscriptionMonth


def private_state(path):
    path.mkdir(mode=0o700)
    return path


def snapshot(path):
    return {p.name: (p.read_bytes(), p.stat().st_mode) for p in path.iterdir()}


def test_missing_state_db_is_absent_and_side_effect_free(tmp_path):
    state = private_state(tmp_path / "state")
    before = snapshot(state)
    result = observe_periodic_pending(state, date(2040, 2, 3))
    assert (result.create_pending, result.posting_pending, result.generation) == (False, False, None)
    assert snapshot(state) == before


def test_writer_intents_and_observation_leave_bytes_and_modes_unchanged(tmp_path):
    state = private_state(tmp_path / "state")
    creates = PendingCreates(state)
    postings = PendingPostings(state)
    creates.arm(PeriodicTarget("daily", date(2040, 2, 3)), "a" * 64, "b" * 64)
    postings.arm(SubscriptionMonth("2040-02"), "a" * 64, "b" * 64, "c" * 64, (("d" * 64, "e" * 64),))
    before = snapshot(state)
    result = observe_periodic_pending(state, date(2040, 2, 3))
    assert result.create_pending and result.posting_pending
    assert result.generation is not None
    assert snapshot(state) == before
    other = observe_periodic_pending(state, date(2040, 3, 4))
    assert not other.create_pending and not other.posting_pending


@pytest.mark.parametrize("damage", ["symlink", "hardlink", "mode", "orphan-journal", "wrong-owner"])
def test_unsafe_private_state_fails_closed(tmp_path, damage, monkeypatch):
    state = private_state(tmp_path / "state")
    db = state / "periodic-create.sqlite3"
    PendingCreates(state)
    if damage == "symlink":
        db.unlink()
        db.symlink_to(tmp_path / "elsewhere")
    elif damage == "hardlink":
        os.link(db, tmp_path / "linked")
    elif damage == "mode":
        db.chmod(0o644)
    elif damage == "orphan-journal":
        (state / (db.name + "-journal")).write_bytes(b"")
    else:
        wrong = os.geteuid() + 1
        monkeypatch.setattr(os, "geteuid", lambda: wrong)
    with pytest.raises(PeriodicNoteError, match="^preview_intent_state_unavailable$"):
        observe_periodic_pending(state, date(2040, 2, 3))


def test_absent_subscription_table_is_valid_create_database(tmp_path):
    state = private_state(tmp_path / "state")
    PendingCreates(state)
    result = observe_periodic_pending(state, date(2040, 2, 3))
    assert not result.create_pending and not result.posting_pending


def test_malformed_database_fails_closed(tmp_path):
    state = private_state(tmp_path / "state")
    (state / "periodic-create.sqlite3").write_bytes(b"not sqlite")
    (state / "periodic-create.sqlite3").chmod(0o600)
    with pytest.raises(PeriodicNoteError, match="^preview_intent_state_unavailable$"):
        observe_periodic_pending(state, date(2040, 2, 3))


def test_absent_base_file_with_orphan_wal_does_not_mean_no_intents(tmp_path):
    state = private_state(tmp_path / "state")
    (state / "periodic-create.sqlite3-wal").write_bytes(b"uncertain")
    before = snapshot(state)
    with pytest.raises(PeriodicNoteError, match="^preview_intent_state_unavailable$"):
        observe_periodic_pending(state,date(2024,2,29))
    assert snapshot(state) == before


def test_readonly_view_rejects_wal_header_even_with_no_sidecars(tmp_path):
    state = private_state(tmp_path / "state")
    PendingCreates(state)
    db = state / "periodic-create.sqlite3"
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    finally:
        conn.close()
    assert not (state / (db.name+"-wal")).exists()
    before = snapshot(state)
    with pytest.raises(PeriodicNoteError, match="^preview_intent_state_unavailable$"):
        observe_periodic_pending(state,date(2024,2,29))
    assert snapshot(state) == before


def test_leading_zero_civil_month_and_uri_special_characters(tmp_path):
    state = private_state(tmp_path / "state #?%")
    PendingPostings(state).arm(SubscriptionMonth("0123-02"), "a"*64, "b"*64, "c"*64, (("d"*64,"e"*64),))
    before = snapshot(state)
    assert observe_periodic_pending(state,date(123,2,1)).posting_pending
    assert snapshot(state) == before
