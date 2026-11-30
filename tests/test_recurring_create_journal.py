from concurrent.futures import ThreadPoolExecutor
from datetime import date
import hashlib
import sqlite3

import pytest

from obsidian_automation.periodic_create_journal import PendingCreates
from obsidian_automation.periodic_notes import PeriodicNoteError, PeriodicTarget
from obsidian_automation.recurring_occurrences import RecurringPlanError
from obsidian_automation.recurring_task_plans import RecurringTarget


def _state(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    state.chmod(0o700)
    return state


def test_recurring_target_validation_and_canonical_path():
    target = RecurringTarget("rct_A-1", date(2026, 2, 3))
    assert target.path == "02-Task/2026/02/20260203-R-rct_A-1.md"
    for uid, day in (("rct_é", date(2026, 1, 1)), ("rct_x", date(99, 1, 1)),
                     ("rct_x", "2026-01-01")):
        with pytest.raises(RecurringPlanError):
            RecurringTarget(uid, day)
    with pytest.raises(RecurringPlanError):
        RecurringTarget("rct_" + "x" * 240, date(2026, 1, 1))


def test_recurring_pending_survives_restart_and_compare_clear(tmp_path):
    state = _state(tmp_path)
    target = RecurringTarget("rct_abc", date(2026, 1, 2))
    journal = PendingCreates(state)
    intent, created = journal.arm(target, "a" * 64, "b" * 64)
    assert created
    assert PendingCreates(state).get(target) == intent
    for wrong in (type(intent)("c" * 64, intent.content_sha256, intent.nonce),
                  type(intent)(intent.scope_sha256, "c" * 64, intent.nonce),
                  type(intent)(intent.scope_sha256, intent.content_sha256, "c" * 64)):
        with pytest.raises(PeriodicNoteError, match="periodic_intent_changed"):
            journal.verified(target, wrong)
        assert journal.get(target) == intent
    journal.verified(target, intent)
    assert journal.get(target) is None


def test_recurring_casefold_slot_and_concurrent_first_claim(tmp_path):
    state = _state(tmp_path)
    a = RecurringTarget("rct_AbC", date(2026, 1, 2))
    b = RecurringTarget("rct_aBc", date(2026, 1, 2))
    journals = [PendingCreates(state), PendingCreates(state)]
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda pair: pair[0].arm(pair[1], "a" * 64, "b" * 64),
                                zip(journals, (a, b))))
    assert sum(created for _, created in results) == 1
    assert results[0][0] == results[1][0]
    assert journals[0].get(b) == results[0][0]
    with sqlite3.connect(state / "periodic-create.sqlite3") as conn:
        row = conn.execute("select role, day from pending").fetchone()
    assert row == ("recurring:" + hashlib.sha256(b"rct_abc").hexdigest(), "2026-01-02")


def test_periodic_target_remains_isolated(tmp_path):
    journal = PendingCreates(_state(tmp_path))
    recurring = RecurringTarget("rct_1", date(2026, 1, 2))
    periodic = PeriodicTarget("daily", date(2026, 1, 2))
    recurring_intent, _ = journal.arm(recurring, "a" * 64, "b" * 64)
    periodic_intent, _ = journal.arm(periodic, "c" * 64, "d" * 64)
    assert recurring_intent != periodic_intent
    assert journal.get(recurring) == recurring_intent
    assert journal.get(periodic) == periodic_intent
