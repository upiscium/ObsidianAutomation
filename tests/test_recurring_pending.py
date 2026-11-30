from datetime import date, timedelta
import hashlib

import pytest

from obsidian_automation import recurring_pending as recovery
from obsidian_automation.periodic_create_journal import PendingCreates
from obsidian_automation.periodic_notes import PeriodicTarget
from obsidian_automation.recurring_inventory import _locate
from obsidian_automation.recurring_inventory_dav import InventoryView
from obsidian_automation.recurring_task_create import _scope_digest
from obsidian_automation.recurring_task_plans import RecurringTarget, TASK_ROOT
from test_303_v1b2_dav_verifier import VERIFIED
from test_303_v1d_vault_root_activation import FakeFence
from test_periodic_note_create import VAULT, setup
from test_recurring_inventory import DAY, REG, fixture, year_month


def test_recurring_snapshot_is_bounded_and_excludes_daily_monthly(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    journal = PendingCreates(state)
    for role in ("daily", "monthly"):
        journal.arm(PeriodicTarget(role, date(2026, 1, 1)), "a" * 64, "b" * 64)
    assert journal.recurring() == []
    for day in range(1, 11):
        journal.arm(RecurringTarget(f"rct_{day}", date(2026, 1, day)), "a" * 64, "b" * 64)
    assert len(journal.recurring(9)) == 9
    key, occurrence, intent = journal.recurring(1)[0]
    assert key == hashlib.sha256(f"rct_{occurrence.day}".encode()).hexdigest()
    assert intent.scope_sha256 == "a" * 64


def seed(fixture, n):
    """Create stable readback evidence and the exact intents a prior writer would leave."""
    store, s = fixture
    year_month(s)
    journal = PendingCreates(store.state)
    targets = [RecurringTarget(f"rct_test-{i}", DAY) for i in range(n)]
    for target in targets:
        s.file(f"{VAULT}/{target.path}", b"---\ntype: task\n---\n" + target.uid.encode())
    view = InventoryView(store, s.inventory_factory, VERIFIED)
    root = view.directory(view.root, TASK_ROOT)
    for target in targets:
        slot = _locate(view, root, target.path)
        journal.arm(target, _scope_digest(view, slot, target),
                    hashlib.sha256(s.contents[f"{VAULT}/{target.path}"]).hexdigest())
    s.calls.clear()
    return journal, targets


def recover(fixture, *, today=DAY):
    store, s = fixture
    r = recovery.recover_pending_recurring(store, FakeFence(), today=today, proof=VERIFIED, read_factory=s.inventory_factory)
    assert {m for m, _, _ in s.calls} <= {"PROPFIND", "GET"}
    return r


@pytest.mark.parametrize("change", ["wrong_bytes", "missing", "case_rename", "rebound_year", "rebound_share"])
def test_no_key_only_or_foreign_scope_reconciliation(fixture, change):
    _, s = fixture
    journal, [target] = seed(fixture, 1)
    path = f"{VAULT}/{target.path}"
    if change == "wrong_bytes":
        s.file(path, b"---\ntype: task\n---\nlegitimate human edit")
    elif change == "missing":
        del s.nc.nodes[path]
    elif change == "case_rename":
        s.file(path.replace("test-", "Test-"), s.contents[path])
        del s.nc.nodes[path]
    elif change == "rebound_year":
        s.nc.nodes[f"{VAULT}/{TASK_ROOT}/2024"] = (9001, True, "")
    else:
        for p, (rid, directory, _) in list(s.nc.nodes.items()):
            if p == VAULT or p.startswith(VAULT + "/"):
                s.nc.nodes[p] = rid, directory, "shared"
    status, _, count = recover(fixture)
    assert status in ("conflict", "unconfirmed") and count == 0 and journal.get(target) is not None
    if change != "wrong_bytes":
        assert not any(m == "GET" for m, _, _ in s.calls)


@pytest.mark.parametrize(("delta", "can_read"), [(1, True), (2, False), (-90, True), (-91, False)])
def test_only_bounded_occurrence_dates_are_looked_up_without_definitions(fixture, delta, can_read):
    _, s = fixture
    journal, [target] = seed(fixture, 1)
    del s.nc.nodes[REG]
    status, reason, count = recover(fixture, today=DAY + timedelta(days=delta))
    if can_read:
        assert (status, count, journal.get(target)) == ("recovery_only", 1, None)
        assert [p for m, p, _ in s.calls if m == "GET"] == [f"{VAULT}/{target.path}"]
    else:
        assert (status, reason, count) == ("limited", "occurrence_outside_recovery_window", 0)
        assert journal.get(target) and not s.calls


def test_recovery_limit_then_next_pass_never_changes_namespace(fixture):
    journal, targets = seed(fixture, 9)
    assert recover(fixture) == ("limited", "recurring_intent_limit", 8)
    assert sum(journal.get(t) is not None for t in targets) == 1
    assert recover(fixture) == ("recovery_only", "pending_intents_reconciled", 1)
    assert recover(fixture) == ("none", "no_recurring_intents", 0)


def test_partial_readbacks_are_truthful_and_do_not_clear_nonmatching_slot(fixture):
    _, s = fixture
    journal, targets = seed(fixture, 2)
    earlier, later = sorted(targets, key=journal._key)
    s.file(f"{VAULT}/{later.path}", b"keep this change")
    assert recover(fixture) == ("conflict", "different_content", 1)
    assert journal.get(earlier) is None and journal.get(later) and not any(m == "PUT" for m, _, _ in s.calls)


def test_row_replaced_during_lookup_is_not_the_recovery_ticket(fixture, monkeypatch):
    journal, [target] = seed(fixture, 1)
    real = recovery.reconcile_recurring_task

    def replace_intent(*a, **kw):
        old = journal.get(target)
        journal.verified(target, old)
        new, owned = journal.arm(target, old.scope_sha256, old.content_sha256)
        assert owned and new != old
        return real(*a, **kw)

    monkeypatch.setattr(recovery, "reconcile_recurring_task", replace_intent)
    assert recover(fixture) == ("unconfirmed", "recurring_intent_changed", 0)
    assert journal.get(target) and not any(m == "GET" for m, _, _ in fixture[1].calls)


@pytest.mark.parametrize(("col", "value"), [("role", "recurring:bad"), ("day", "2024-02-30"),
                                           ("day", "0001-01-01"), ("nonce", b"x"), ("scope", "x" * 4096)])
def test_malformed_pending_row_is_not_an_empty_queue(fixture, col, value):
    journal, _ = seed(fixture, 1)
    with journal._connect() as conn:
        conn.execute(f"UPDATE pending SET {col}=?", (value,))
    assert recover(fixture)[0] == "unconfirmed" and not fixture[1].calls
