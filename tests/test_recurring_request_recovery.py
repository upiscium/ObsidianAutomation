"""Manual recurring-run receipts remain durable across interruptions and rebinding."""
from contextlib import closing, contextmanager
from datetime import timedelta
import multiprocessing
import os
import threading

import pytest

from obsidian_automation import note_requests
from obsidian_automation.periodic_create_journal import PendingCreates
from obsidian_automation.recurring_job import RecurringJob
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.snapshot_setup import SetupStore
from obsidian_automation.vault_root_activation import DashboardJobFence
from obsidian_automation.vault_bindings import BINDINGS_FILE
from test_periodic_note_create import setup
from test_recurring_inventory import fixture, year_month
from test_recurring_job_runtime import NOW, options
from test_recurring_task_create import DESTINATION, TARGET


RID = "f" * 32


@contextmanager
def manual(store, s, **kwargs):
    owner = SnapshotJob(store.state, None)
    with closing(owner), RecurringJob(
        store, owner, DashboardJobFence(store, snapshot_job=owner),
        manual_enabled=True, **{"clock": lambda: NOW, **options(s), **kwargs},
    ) as job:
        yield job


def _crash_request(state, address, qualification, stage):
    from periodic_dav_fixture import _ServerState

    s = _ServerState()
    s._address, s.qualification = address, qualification

    def crashing(*connection):
        edge = s.recurring_factory(*connection)
        send = edge.create_task

        def crash(*args, **kwargs):
            if stage == "after_put":
                assert send(*args, **kwargs) == 201
            os._exit(73)

        edge.create_task = crash
        return edge

    args = options(s)
    if stage in ("before_put", "after_put"):
        args["create_factory"] = crashing
    store = SetupStore(state)
    with closing(SnapshotJob(state, None)) as owner, RecurringJob(
        store, owner, DashboardJobFence(store, snapshot_job=owner),
        enabled=False, manual_enabled=True, clock=lambda: NOW, **args,
    ) as job:
        if stage == "queued":
            job._run_manual = lambda *_: os._exit(73)
        elif stage == "after_readback":
            transition = job._requests.transition

            def exit_before_receipt(*args):
                if args[-1][0] == "complete":
                    os._exit(73)
                return transition(*args)

            job._requests.transition = exit_before_receipt
        job.submit_manual(RID)
        job._worker.join()


@pytest.mark.parametrize("stage", ["queued", "before_put", "after_put", "after_readback"])
def test_process_exit_replays_interrupted_receipt_without_dav(fixture, stage):
    store, s = fixture
    year_month(s)
    process = multiprocessing.get_context("spawn").Process(
        target=_crash_request, args=(store.state, s._address, s.qualification, stage)
    )
    with closing(process) as child:
        child.start()
        child.join(20)
        if child.is_alive():
            child.terminate()
            child.join()
            pytest.fail("manual recurring worker did not reach crash injection")
        assert child.exitcode == 73

    put_count = sum(m == "PUT" and p == DESTINATION for m, p, _ in s.calls)
    assert put_count == int(stage in ("after_put", "after_readback"))
    assert (DESTINATION in s.contents) == bool(put_count)
    if put_count:
        assert b"type: task\n" in s.contents[DESTINATION]
    assert bool(PendingCreates(store.state).get(TARGET)) == (stage in ("before_put", "after_put"))
    before = list(s.calls)
    with manual(SetupStore(store.state), s) as reopened:
        receipt = reopened.lookup_manual(RID)
        assert receipt == {
            "request_id": RID, "date_jst": "2024-02-29", "status": "interrupted",
            "reason": "interrupted", "planned": None, "preserved": None,
            "created": None, "reconciled": None,
        }
        assert reopened.submit_manual(RID) == ("replayed", receipt)
        assert reopened.lookup_manual(RID) == receipt
        assert reopened._worker is None and s.calls == before
        if stage == "after_put":
            # A *new* explicit request is allowed to reconcile the outstanding intent.
            # That readback must not be labeled as completion of today's inventory.
            fresh = "1" * 32
            assert reopened.submit_manual(fresh)[0] == "accepted"
            reopened._worker.join(10)
            assert not reopened._worker.is_alive() and reopened.lookup_manual(fresh) == {
                **receipt, "request_id": fresh, "status": "recovery_only", "reason": "pending_intents_reconciled",
                "planned": None, "preserved": 0, "created": 0, "reconciled": 1,
            }
            assert reopened.lookup_manual(RID) == receipt
            assert any(m == "GET" and p == DESTINATION for m,p,_ in s.calls[len(before):])
            assert all(m in ("PROPFIND", "GET") for m,_,_ in s.calls[len(before):])


def test_capacity_does_not_recycle_manual_request_ids(fixture, monkeypatch):
    monkeypatch.setattr(note_requests, "MAX_REQUESTS", 1)
    store, s = fixture
    year_month(s)
    with manual(store, s) as job:
        job.submit_manual(RID)
        job._worker.join(10)
        assert not job._worker.is_alive()
        receipt = job.lookup_manual(RID)
    before = list(s.calls)
    with manual(SetupStore(store.state), s) as job:
        with pytest.raises(note_requests.RequestConflict, match="^receipt_capacity$"):
            job.submit_manual("a" * 32)
        assert job.lookup_manual("a" * 32) is None
        assert job.submit_manual(RID) == ("replayed", receipt)
    assert s.calls == before


def test_scope_rebind_does_not_disclose_or_reuse_old_request(fixture):
    store, s = fixture
    year_month(s)
    with manual(store, s) as job:
        job.submit_manual(RID)
        job._worker.join(10)
        assert not job._worker.is_alive()
        assert job.lookup_manual(RID)["date_jst"] == "2024-02-29"
        (store.state / BINDINGS_FILE).unlink()  # change role mapping to defaults, keep the root enrolled
        with pytest.raises(note_requests.RequestsUnavailable):
            job.lookup_manual(RID)
    before = list(s.calls)
    with manual(SetupStore(store.state), s) as stale:
        with pytest.raises(note_requests.RequestsUnavailable):
            stale.submit_manual(RID)
    # Explicit Off releases the old launch binding without deleting its durable keys.
    with closing(SnapshotJob(store.state, None)) as owner, RecurringJob(
        store, owner, DashboardJobFence(store, snapshot_job=owner),
        enabled=False, clock=lambda: NOW,
    ) as off:
        assert not off.manual_enabled
    with manual(SetupStore(store.state), s) as rebound:
        assert rebound.lookup_manual(RID) is None
        with pytest.raises(note_requests.RequestConflict, match="^request_conflict$"):
            rebound.submit_manual(RID)
    assert s.calls == before


def test_manual_switch_does_not_grant_unqualified_dav_write_authority(fixture):
    store, s = fixture
    with closing(SnapshotJob(store.state, None)) as owner, RecurringJob(
        store, owner, DashboardJobFence(store, snapshot_job=owner), manual_enabled=True, clock=lambda: NOW
    ) as job:  # EXACT launcher defaults, not a synthetic writer
        job.submit_manual(RID)
        worker = job._worker
        worker.join(10)
        assert not worker.is_alive()
        receipt = job.lookup_manual(RID)
        assert receipt["status"] == "blocked"
        assert receipt["reason"] == "inventory_provider_unverified"
        assert job.submit_manual(RID) == ("replayed", receipt)
        assert job._worker is worker and not s.calls


def test_manual_and_scheduled_runs_share_exclusive_worker(fixture, monkeypatch):
    store, s = fixture
    year_month(s)
    with manual(store, s, enabled=True) as job:
        entered, release = threading.Event(), threading.Event()
        start = job._requests.start

        def gated_start(*args):
            entered.set()
            assert release.wait(10)
            start(*args)

        monkeypatch.setattr(job._requests, "start", gated_start)
        try:
            job.submit_manual(RID)
            assert entered.wait(5)
            assert not job.tick() and job.status()["last_run"] is None
        finally:
            release.set()
        job._worker.join(10)
        assert not job._worker.is_alive()
        assert sum(m == "PUT" and p == DESTINATION for m, p, _ in s.calls) == 1
        # The schedule has its own admission/receipt; the original manual one is immutable.
        assert job.tick()
        job._worker.join(10)
        assert not job._worker.is_alive()
        assert job.status()["last_confirmed"]["preserved"] == 1 and job.lookup_manual(RID)["created"] == 1
        assert sum(m == "PUT" for m, _, _ in s.calls) == 1


def test_jst_change_before_worker_is_a_refusal_not_an_alternate_target(fixture):
    store, s = fixture
    # Admission and pre-dispatch only. Even looking at the clock during replay would exhaust it.
    times = iter([NOW, NOW + timedelta(minutes=2)])
    with manual(store, s, clock=lambda: next(times)) as job:
        job.submit_manual(RID)
        job._worker.join(5)
        assert not job._worker.is_alive()
        receipt = job.lookup_manual(RID)
        assert (receipt["date_jst"], receipt["status"], receipt["reason"]) == ("2024-02-29", "blocked", "date_changed")
        assert job.submit_manual(RID) == ("replayed", receipt) and not s.calls


def test_damaged_request_is_neither_a_public_receipt_nor_a_free_key(fixture):
    store, s = fixture
    year_month(s)
    with manual(store, s) as job:
        job.submit_manual(RID)
        worker = job._worker
        worker.join(10)
        assert not worker.is_alive() and job.lookup_manual(RID)["created"] == 1
        before = len(s.calls)
        # Check the read projection actually applied to SQLite rows, not just the writer's dataclass.
        for column, bad in (("date_jst", "2024-02-30"), ("date_jst", "20240229"), ("reason", "private note name"),
                            ("planned", None), ("preserved", "malformed"), ("created", 0), ("created", 9)):
            with job._owner.db as db:
                original, = db.execute(f"SELECT {column} FROM recurring_requests WHERE request_id=?", (RID,)).fetchone()
                db.execute(f"UPDATE recurring_requests SET {column}=? WHERE request_id=?", (bad, RID))
            for call in (job.submit_manual, job.lookup_manual):
                with pytest.raises(note_requests.RequestsUnavailable):
                    call(RID)
            with job._owner.db as db:
                db.execute(f"UPDATE recurring_requests SET {column}=? WHERE request_id=?", (original, RID))
        assert job._worker is worker and len(s.calls) == before


def test_racing_first_posts_share_one_durable_admission(fixture):
    from concurrent.futures import ThreadPoolExecutor
    store, s = fixture
    year_month(s)
    with manual(store, s) as job, ThreadPoolExecutor(max_workers=4) as clients:
        ready = threading.Barrier(4, timeout=5)

        def press(_):
            ready.wait()
            decision, receipt = job.submit_manual(RID)
            return decision, receipt["date_jst"]

        replies = list(clients.map(press, range(4)))
        assert sorted(d for d,_ in replies) == ["accepted", "replayed", "replayed", "replayed"]
        assert {day for _,day in replies} == {"2024-02-29"}
        job._worker.join(10)
        assert not job._worker.is_alive()
        assert job.lookup_manual(RID)["created"] == 1
        assert [p for m,p,_ in s.calls if m == "PUT"] == [DESTINATION]
