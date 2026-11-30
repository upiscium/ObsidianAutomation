from concurrent.futures import ThreadPoolExecutor
import sqlite3

import pytest

from obsidian_automation.periodic_notes import PeriodicNoteError
from obsidian_automation.subscription_journal import PendingPostings
from obsidian_automation.subscription_plans import SubscriptionMonth


SCOPE, BEFORE, CONTENT = "a" * 64, "b" * 64, "c" * 64
ENTRIES = (("d" * 64, "e" * 64),)


def state(tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    return root


def test_restart_and_month_isolation(tmp_path):
    root = state(tmp_path)
    journal = PendingPostings(root)
    month = SubscriptionMonth("2026-01")
    intent, owner = journal.arm(month, SCOPE, BEFORE, CONTENT, ENTRIES)
    assert owner
    assert PendingPostings(root).get(month) == intent
    other, owner = journal.arm(SubscriptionMonth("2026-02"), SCOPE, BEFORE, CONTENT, ENTRIES)
    assert owner and other != intent


def test_racing_claim_has_one_owner(tmp_path):
    root = state(tmp_path)
    month = SubscriptionMonth("2026-01")
    def claim(_):
        return PendingPostings(root).arm(month, SCOPE, BEFORE, CONTENT, ENTRIES)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(claim, range(8)))
    assert sum(owner for _, owner in results) == 1
    assert len({item.nonce for item, _ in results}) == 1


def test_finish_compares_entire_intent(tmp_path):
    journal = PendingPostings(state(tmp_path))
    month = SubscriptionMonth("2026-01")
    intent, _ = journal.arm(month, SCOPE, BEFORE, CONTENT, ENTRIES)
    stale = type(intent)(SCOPE, BEFORE, CONTENT, ENTRIES, "f" * 64)
    with pytest.raises(PeriodicNoteError, match="subscription_intent_changed"):
        journal.finish(month, stale)
    assert journal.get(month) == intent
    journal.finish(month, intent)
    assert journal.get(month) is None


def test_malformed_durable_witness_rejected(tmp_path):
    root = state(tmp_path)
    journal = PendingPostings(root)
    month = SubscriptionMonth("2026-01")
    journal.arm(month, SCOPE, BEFORE, CONTENT, ENTRIES)
    with sqlite3.connect(root / "periodic-create.sqlite3") as conn:
        conn.execute("UPDATE subscription_pending SET entries=?", ('[["bad","' + "e" * 64 + '"]]',))
    with pytest.raises(PeriodicNoteError, match="invalid_subscription_intent"):
        journal.get(month)


def test_maximum_batch_survives_restart_without_ledger_or_note_data(tmp_path):
    root = state(tmp_path)
    month = SubscriptionMonth("2025-01")
    entries = tuple((f"{i:064x}", "1" * 64) for i in range(512))
    a, owner = PendingPostings(root).arm(month, SCOPE, BEFORE, CONTENT, entries)
    assert owner and PendingPostings(root).get(month) == a
    with sqlite3.connect(root / "periodic-create.sqlite3") as db:
        db.execute("UPDATE subscription_pending SET entries=zeroblob(1000000)")
    with pytest.raises(PeriodicNoteError, match="invalid_subscription_intent"):
        PendingPostings(root).get(month)
