"""Regression coverage for process-wide SQLite FD discovery serialization."""
from __future__ import annotations

import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from obsidian_automation import vault_format_effect_journal as effect_journal
from obsidian_automation.vault_format_effect_journal import (
    JournalDenied, OwnerEffectJournal,
)

from test_472_effect_journal_d1b0 import attempt, journal, ready, state_dir


@pytest.mark.parametrize("first", ["begin", "off"])
def test_competing_owner_connections_do_not_overlap_fd_discovery(
        journal, state_dir, monkeypatch, first):
    """A peer waits across a real writer transaction's rollback journal."""
    ready(journal)
    peer = OwnerEffectJournal(state_dir)
    intent = attempt(journal)
    entered_write = threading.Event()
    probed = threading.Event()
    lock = effect_journal._FD_DISCOVERY
    original_execute = effect_journal._VerifiedSqliteConnection.execute
    first_write = "INSERT INTO effect_attempt" if first == "begin" else "UPDATE admission_gate"

    def observed_execute(connection, sql, *args, **kwargs):
        result = original_execute(connection, sql, *args, **kwargs)
        if sql.startswith(first_write):
            assert (state_dir / (journal.FILE + "-journal")).is_file()
            entered_write.set()
            assert probed.wait(5)
        return result

    monkeypatch.setattr(effect_journal._VerifiedSqliteConnection, "execute",
                        observed_execute)
    def first_call():
        if first == "begin":
            journal.record_begin(intent)
            return "fenced"
        return journal.request_off()

    def second_call():
        assert entered_write.wait(5)
        # Probe from the competing thread while the first transaction really
        # has a rollback journal. This must fail even if SQLite happens to
        # serialize the SQL statements successfully without our lifetime lock.
        acquired = lock.acquire(blocking=False)
        if acquired:
            lock.release()
        probed.set()
        assert not acquired, "FD discovery was possible during a peer's live write"
        if first == "begin":
            return peer.request_off()
        try:
            peer.record_begin(intent)
            return "fenced"
        except JournalDenied as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(first_call)
        second_future = pool.submit(second_call)
        first_result = first_future.result(timeout=10)
        second_result = second_future.result(timeout=10)

    if first == "begin":
        assert (first_result, second_result) == ("fenced", "pending_inflight")
        expected_active = 1
    else:
        assert (first_result, second_result) == ("complete", "admission_closed")
        expected_active = 0
    assert OwnerEffectJournal(state_dir).status()["active"] == expected_active
    with closing(sqlite3.connect(state_dir / journal.FILE)) as db:
        assert db.execute(
            "SELECT count(*) FROM effect_attempt WHERE status='active'"
        ).fetchone()[0] == expected_active
        assert db.execute(
            "SELECT state,reason FROM admission_gate WHERE id=1"
        ).fetchone() == ("closed", "off")


def test_missing_readlink_for_actual_main_candidate_denies(journal, state_dir,
                                                            monkeypatch):
    ready(journal)
    intent = attempt(journal)
    real_readlink = os.readlink
    missed = []

    def missing_candidate(path, *args, **kwargs):
        target = real_readlink(path, *args, **kwargs)
        if isinstance(path, str) and path.startswith("/proc/self/fd/") and target == str(state_dir / journal.FILE):
            missed.append(target)
            raise FileNotFoundError(path)
        return target

    with monkeypatch.context() as patch:
        patch.setattr(os, "readlink", missing_candidate)
        with pytest.raises(JournalDenied,
                           match="^journal_open_inode_unverifiable$"):
            journal.record_begin(intent)

    assert missed == [str(state_dir / journal.FILE)]  # no retry or success
    with closing(sqlite3.connect(state_dir / journal.FILE)) as db:
        assert db.execute("SELECT count(*) FROM effect_attempt").fetchone()[0] == 0
    assert OwnerEffectJournal(state_dir).request_off() == "complete"


def test_rollback_and_connection_close_precede_next_status(journal, state_dir, monkeypatch):
    """Even on a failed local Off write, the next reader sees a verified, rolled-back gate."""
    ready(journal)
    peer = OwnerEffectJournal(state_dir)
    rolled_back, closing_db, checked = (threading.Event() for _ in range(3))
    writer = threading.local()
    conn_type = effect_journal._VerifiedSqliteConnection
    execute, close = conn_type.execute, conn_type.close

    def fail_after_write(db, sql, *args):
        result = execute(db, sql, *args)
        if getattr(writer, "active", False):
            if sql.startswith("UPDATE admission_gate"):
                assert (state_dir / (journal.FILE + "-journal")).is_file()
                raise sqlite3.OperationalError("synthetic transaction failure")
            if sql == "ROLLBACK":
                rolled_back.set()
        return result

    def check_close(db):
        if getattr(writer, "active", False):
            assert rolled_back.is_set()
            closing_db.set()
            assert checked.wait(5)
        close(db)

    monkeypatch.setattr(conn_type, "execute", fail_after_write)
    monkeypatch.setattr(conn_type, "close", check_close)

    def writer_call():
        writer.active = True
        with pytest.raises(JournalDenied, match="^journal_unavailable$"):
            journal.request_off()

    with ThreadPoolExecutor(max_workers=1) as pool:
        done = pool.submit(writer_call)
        assert closing_db.wait(5)
        lock = effect_journal._FD_DISCOVERY
        acquired = lock.acquire(blocking=False)
        if acquired:
            lock.release()
        checked.set()
        assert not acquired, "connection close is outside the protected lifetime"
        got = peer.status()
        done.result(timeout=5)
    assert (got["state"], got["reason"], got["active"]) == ("open", "restart", 0)
