from contextlib import closing, nullcontext
from datetime import date, timedelta
import sqlite3

import pytest

from obsidian_automation.periodic_create_journal import PendingCreates
from obsidian_automation.periodic_notes import PeriodicTarget
from obsidian_automation.preview_pending import observe_recurring_pending
from obsidian_automation.recurring_preview import BLOCKED_REASONS, RecurringPreview
from obsidian_automation.recurring_task_plans import RecurringTarget
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.vault_root_activation import DashboardJobFence
from obsidian_automation.vault_bindings import BINDINGS_FILE
from test_303_v1b2_dav_verifier import VERIFIED
from test_periodic_note_create import setup
from test_recurring_inventory import fixture, REG, year_month
from test_recurring_job_runtime import NOW
from test_recurring_task_create import DESTINATION, SOURCE


def test_recurring_pending_observer_detects_any_occurrence_without_recovery(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    before = observe_recurring_pending(state)
    assert not before.recurring_pending
    journal = PendingCreates(state)
    journal.arm(PeriodicTarget("daily", date(2040, 2, 3)), "a" * 64, "b" * 64)
    assert not observe_recurring_pending(state).recurring_pending
    # A recurring intent on a non-current date is still a global veto.
    journal.arm(RecurringTarget("rct_abc", date(1900, 1, 1)), "a" * 64, "b" * 64)
    observed = observe_recurring_pending(state)
    assert observed.recurring_pending
    assert observed.generation is not None


def test_recurring_preview_busy_returns_fixed_contract(fixture):
    class Fence:
        def try_quiesced(self):
            return nullcontext(True)

    result = RecurringPreview(fixture[0], Fence(), clock=lambda: NOW+timedelta(minutes=2)).observe()
    assert result == {"date_jst": "2024-03-01", "status": "preview_blocked",
                      "reason": "jobs_busy", "candidates": None, "existing": None}
    assert not fixture[1].calls


@pytest.mark.parametrize("state,reason", [
    ("duplicate","duplicate_recurring_uid"), ("conflict","destination_conflict"),
    ("unqualified","inventory_provider_unverified"), ("late_pending","preview_inputs_changed"),
    ("mapping","source_unavailable"), ("day","date_changed"), ("malformed_key","pending_recurring_intent"),
    ("orphan_wal","preview_intent_state_unavailable"), ("unknown_listing","inventory_unverified"),
    ("read_only_date_parent","recurring_parent_not_writable"),
])
def test_uncertain_or_stale_preview_never_exposes_partial_counts_or_recovers(fixture,state,reason):
    store, s = fixture
    when = [NOW]
    with closing(SnapshotJob(store.state, None)) as owner:
        preview = RecurringPreview(store, DashboardJobFence(store,snapshot_job=owner), clock=lambda:when[0],
                                   proof=None if state == "unqualified" else VERIFIED, read_factory=s.inventory_factory)
        if state == "duplicate":
            s.file(REG+"/duplicate.md",s.contents[SOURCE])
        elif state == "conflict":
            year_month(s)
            s.file(DESTINATION,b"---\ntype: idea\n---\n")
        elif state == "mapping":
            (store.state/BINDINGS_FILE).unlink()
        elif state in ("day","late_pending"):
            def change(_,path):
                if path == SOURCE:
                    if state == "day":
                        when[0] = NOW+timedelta(minutes=2)
                    else:
                        PendingCreates(store.state).arm(RecurringTarget("rct_x",NOW.date()),"a"*64,"b"*64)
            s.on_get = change
        elif state == "malformed_key":
            journal = PendingCreates(store.state)
            with closing(sqlite3.connect(store.state/"periodic-create.sqlite3")) as db, db:
                db.execute("INSERT INTO pending VALUES ('recurring:bad','nonsense','bad','bad','bad')")
            before = (store.state/"periodic-create.sqlite3").read_bytes()
        elif state == "orphan_wal":
            (store.state/"periodic-create.sqlite3-wal").write_bytes(b"no safe base")
        elif state == "unknown_listing":
            s.listing_response = lambda *_:(503,"private diagnostic",{})
        elif state == "read_only_date_parent":
            year_month(s)
            s.nc.perms[DESTINATION.rpartition("/")[0]] = "RG"
        assert preview.observe() == dict(date_jst="2024-02-29",status="preview_blocked",reason=reason,candidates=None,existing=None)
        assert reason in BLOCKED_REASONS and all(m in ("GET","PROPFIND") for m,p,h in s.calls)
        if state in ("unqualified","mapping","malformed_key","orphan_wal"):
            assert not s.calls
        if state == "malformed_key":
            assert (store.state/"periodic-create.sqlite3").read_bytes() == before
