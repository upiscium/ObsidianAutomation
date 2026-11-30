"""Bounded batches use the real counted DAV reader and qualified single-occurrence writer."""
from datetime import timedelta

import pytest

from obsidian_automation import recurring_batch as batch
from obsidian_automation.periodic_create_journal import PendingCreates
from obsidian_automation.snapshot_setup import SetupStore
from obsidian_automation.vault_root_dav_verifier import CURRENT_PROVIDER_PROOF
from test_303_v1b2_dav_verifier import VERIFIED
from test_303_v1d_vault_root_activation import FakeFence
from test_periodic_note_create import setup
from test_recurring_inventory import DAY, REG, definition, fixture, year_month
from test_recurring_task_create import DESTINATION, TARGET, effects, qualifier


def run(fixture, fence=None, **opts):
    store, s = fixture
    defaults = dict(today=DAY, enabled=True, qualified_scope=qualifier(s), proof=VERIFIED,
                    read_factory=s.inventory_factory, create_factory=s.recurring_factory, jst_today=lambda: DAY)
    return batch.run_recurring_batch(store, fence or FakeFence(), **{**defaults, **opts})


@pytest.mark.parametrize("problem", ["disabled", "busy", "partial_proof", "unqualified", "expired"])
def test_no_scheduler_flag_or_foreign_qualification_grants_create(fixture, problem):
    _, s = fixture
    options = {"disabled": {"enabled": False}, "busy": {"fence": FakeFence(busy=True)},
               "partial_proof": {"proof": CURRENT_PROVIDER_PROOF}, "unqualified": {"qualified_scope": s.qualification},
               "expired": {"jst_today": lambda: DAY + timedelta(days=1)}}[problem]
    r = run(fixture, **options)
    assert r.status == "blocked" and r.planned is None and not r.created and not s.calls


def test_limited_run_replans_live_remainder_and_preserves_edits(fixture, monkeypatch):
    store, s = fixture
    assert batch.MAX_DISPATCH == 8
    monkeypatch.setattr(batch, "MAX_DISPATCH", 2)
    for uid in ("rct_b", "rct_c"):
        s.file(f"{REG}/{uid}.md", definition(uid))
    r = run(fixture)
    assert (r.status, r.planned, r.created, r.preserved) == ("limited", 3, 2, 0)
    human = b"---\ntype: task\nstatus: done\n---\nmanual edit\n"
    s.file(DESTINATION, human)
    s.calls.clear()
    again = run((SetupStore(store.state), s))
    assert (again.status, again.planned, again.created, again.preserved) == ("complete", 3, 1, 2)
    assert [(m, p) for m, p, _ in effects(s)] == [("PUT", DESTINATION.replace("rct_a", "rct_c"))]
    s.calls.clear()
    assert run(fixture).preserved == 3 and not effects(s) and s.contents[DESTINATION] == human
    # Existing Core behavior: deleting the Task alone is not a tombstone.
    del s.nc.nodes[DESTINATION]
    assert run(fixture).created == 1


@pytest.mark.parametrize("change", ["disabled", "midnight", "competing_task"])
def test_between_occurrences_recheck_and_never_undo_an_earlier_verified_create(fixture, monkeypatch, change):
    _, s = fixture
    other = REG + "/other.md"
    s.file(other, definition("rct_b"))
    ensure = batch.ensure_recurring_task
    current = [DAY]
    user_bytes = b"---\ntype: task\n---\nmy task\n"

    def before_next(*args, **kw):
        r = ensure(*args, **kw)
        if r.status == "created_verified":
            if change == "disabled":
                s.file(other, definition("rct_b", enabled="false"))
            elif change == "midnight":
                current[0] = DAY + timedelta(days=1)
            else:
                s.file(DESTINATION.replace("rct_a", "rct_b"), user_bytes)
        return r

    monkeypatch.setattr(batch, "ensure_recurring_task", before_next)
    r = run(fixture, jst_today=lambda: current[0])
    assert r.created == 1 and r.planned == 2
    assert [(m, p) for m, p, _ in effects(s) if m != "MKCOL"] == [("PUT", DESTINATION)]
    assert DESTINATION in s.contents
    if change == "competing_task":
        assert (r.status, r.preserved) == ("complete", 1)
        assert s.contents[DESTINATION.replace("rct_a", "rct_b")] == user_bytes
    else:
        assert r.status == "blocked" and not r.preserved


def test_duplicate_or_unclassifiable_destination_refuses_whole_batch(fixture):
    _, s = fixture
    s.file(REG + "/duplicate.md", definition("rct_A"))
    first = run(fixture)
    assert first.status == "blocked" and first.created == 0 and not effects(s)
    del s.nc.nodes[REG + "/duplicate.md"]
    year_month(s)
    s.file(DESTINATION, b"# hand written, not a Task")
    second = run(fixture)
    assert second.status == "conflict" and second.created == 0 and not effects(s)


def test_recovery_pass_never_falls_through_to_another_candidate(fixture):
    store, s = fixture
    year_month(s)
    s.file(REG + "/other.md", definition("rct_b"))
    intended = []

    def lost(_s, _path, body):
        intended.append(body)
        return "drop"

    s.on_put = lost
    first = run(fixture)
    assert first.status == "unconfirmed" and first.created == 0 and PendingCreates(store.state).get(TARGET)
    s.file(DESTINATION, intended[0])  # effect becomes observable after response loss
    s.calls.clear()
    s.on_put = None
    r = run(fixture)
    assert (r.status, r.planned, r.reconciled, r.created) == ("recovery_only", None, 1, 0)
    assert not effects(s) and not PendingCreates(store.state).get(TARGET)
    assert {p for m, p, _ in s.calls if m == "GET"} == {DESTINATION}
    assert run(fixture).created == 1
