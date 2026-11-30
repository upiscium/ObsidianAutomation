from concurrent.futures import ThreadPoolExecutor
from datetime import date
import os
from pathlib import Path
import stat

import pytest

from obsidian_automation.periodic_notes import PeriodicNoteError, PeriodicTarget
from obsidian_automation.periodic_create_journal import PendingCreates


SCOPE = "a" * 64
CONTENT = "b" * 64


def state(tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    return root


def test_restart_keeps_private_slot_and_duplicate_never_overwrites(tmp_path):
    root = state(tmp_path)
    target = PeriodicTarget("daily", date(2026, 1, 2))
    first, accepted = PendingCreates(root).arm(target, SCOPE, CONTENT)
    assert accepted
    reopened = PendingCreates(root)
    assert reopened.get(target) == first
    duplicate, accepted = reopened.arm(target, "c" * 64, "d" * 64)
    assert not accepted and duplicate == first
    assert stat.S_IMODE((root / "periodic-create.sqlite3").stat().st_mode) == 0o600


def test_concurrent_claim_has_exactly_one_winner(tmp_path):
    root = state(tmp_path)
    target = PeriodicTarget("monthly", date(2026, 1, 1))
    def claim(_):
        return PendingCreates(root).arm(target, SCOPE, CONTENT)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(claim, range(8)))
    assert sum(accepted for _, accepted in results) == 1
    assert len({intent.nonce for intent, _ in results}) == 1


def test_stale_confirmation_cannot_clear_newer_slot(tmp_path):
    root = state(tmp_path)
    target = PeriodicTarget("daily", date(2026, 1, 2))
    journal = PendingCreates(root)
    old, _ = journal.arm(target, SCOPE, CONTENT)
    # Simulate a newer slot replacing the old one.
    db = root / "periodic-create.sqlite3"
    import sqlite3
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE pending SET nonce=? WHERE role=? AND day=?",
                     ("e" * 64, target.role, target.day.isoformat()))
    newer = journal.get(target)
    with pytest.raises(PeriodicNoteError, match="periodic_intent_changed"):
        journal.verified(target, old)
    assert journal.get(target) == newer


@pytest.mark.parametrize("scope,content", [("x", CONTENT), (SCOPE, "f" * 65), (None, CONTENT)])
def test_invalid_digest_rejected(tmp_path, scope, content):
    with pytest.raises(PeriodicNoteError):
        PendingCreates(state(tmp_path)).arm(PeriodicTarget("daily", date(2026, 1, 2)), scope, content)


def test_unsafe_state_and_symlink_database_rejected(tmp_path):
    unsafe = tmp_path / "unsafe"
    unsafe.mkdir(mode=0o755)
    with pytest.raises(PeriodicNoteError):
        PendingCreates(unsafe)
    root = state(tmp_path)
    os.symlink(tmp_path / "missing", root / "periodic-create.sqlite3")
    with pytest.raises(PeriodicNoteError):
        PendingCreates(root)
