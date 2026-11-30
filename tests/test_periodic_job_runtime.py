"""#596: actual scheduler hook, Job fencing, shutdown and interrupted-run recovery."""
from contextlib import closing
from datetime import timedelta
import multiprocessing
import os
import sys
import threading

import pytest

from obsidian_automation import snapshot_app
from obsidian_automation.periodic_create_journal import PendingCreates
from obsidian_automation.periodic_note_job import PeriodicNotesJob
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.snapshot_setup import SetupStore
from obsidian_automation.vault_bindings import BINDINGS_FILE
from obsidian_automation.vault_layout import role_folder
from obsidian_automation.vault_root_activation import DashboardJobFence
from test_303_v1d_vault_root_activation import FakeFence, _Formatter, _Job
from test_periodic_job_dav import FEB29, scheduled, tick_and_drain
from test_periodic_note_create import DAILY, MONTHLY, puts, setup, target_path, template_path


def test_fresh_app_dispatches_on_the_one_shared_scheduler_and_drains_it(setup, monkeypatch):
    store, dav = setup
    entered = threading.Event()
    observation = {}

    def local_job(store, owner, fence, *, enabled, manual_enabled, managed):
        assert not managed  # --periodic-notes still selects the existing hourly path
        # Application does not issue a qualification or accept one via its flags.
        def clock():
            entered.set()
            return FEB29
        return PeriodicNotesJob(store, owner, fence, enabled=enabled, manual_enabled=manual_enabled, clock=clock,
                                qualified_scope=dav.qualification, transport_factory=dav.factory)

    class Server:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def serve_forever(self, **_):
            owner = self.snapshot_job
            hooks = owner._tick_hooks
            assert len(hooks) == 5
            periodic = hooks[-1].__self__
            assert isinstance(periodic, PeriodicNotesJob) and periodic._owner is owner
            assert not self.daily_job.settings()["enabled"] and not owner.settings()["enabled"]
            assert self.daily_job.publisher is None  # independent of --daily-publish
            assert entered.wait(8)  # the real shared timer, not a direct call to tick()
            with owner._lock:
                worker = periodic._worker
            worker.join(8)
            assert periodic.status()["last_run"]["status"] == "confirmed"
            assert not owner.db.execute("SELECT 1 FROM runs").fetchone()
            observation.update(scheduler=owner._scheduler, worker=worker)

    monkeypatch.setattr(snapshot_app, "PeriodicNotesJob", local_job)
    monkeypatch.setattr(snapshot_app, "make_server", lambda **_: Server())
    monkeypatch.setattr(sys, "argv", ["snapshot-app", "--state", str(store.state), "--periodic-notes"])
    assert snapshot_app.main() == 0
    assert [p for p, _ in puts(dav)] == [target_path(DAILY), target_path(MONTHLY)]
    assert not any(t.is_alive() for t in observation.values())


def test_legacy_config_cannot_enable_periodic_schedule(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["snapshot-app", "--config", "unused", "--periodic-notes"])
    with pytest.raises(SystemExit) as exception:
        snapshot_app.main()
    assert exception.value.code == 2


def test_busy_dashboard_never_starts_periodic_dav(setup):
    store, dav = setup
    clock = [FEB29 - timedelta(minutes=25)]
    with closing(SnapshotJob(store.state, None)) as owner:
        b3 = _Job(busy=True)
        fence = DashboardJobFence(store, snapshot_job=owner, daily_job=_Job(), formatter_job=_Formatter(),
                                  b3_observer_job=b3)
        with PeriodicNotesJob(store, owner, fence, enabled=True, clock=lambda: clock[0],
                              qualified_scope=dav.qualification, transport_factory=dav.factory) as job:
            assert tick_and_drain(job)
            assert job.status()["last_run"]["status"] == "deferred_busy" and not job.tick()
            assert not dav.calls
            b3.db.execute("UPDATE runs SET status='complete'")
            clock[0] += timedelta(minutes=5)
            assert tick_and_drain(job) and job.status()["last_run"]["status"] == "confirmed"


def test_mapping_change_between_launch_and_dispatch_has_no_effect(setup):
    store, dav = setup
    with scheduled(store, [FEB29], dav) as job:
        (store.state / BINDINGS_FILE).unlink()  # default Daily is not the bound Daily
        assert tick_and_drain(job)
        assert job.status()["last_run"]["status"] == "source_unavailable"
        assert not dav.calls


def test_restart_does_not_authorize_a_new_mapping_or_forget_an_old_intent(setup):
    store, dav = setup
    daily = target_path(DAILY)
    dav.on_put = lambda _, path, body: "drop" if path == daily else None
    with scheduled(store, [FEB29], dav) as job:
        assert tick_and_drain(job)
        assert job.status()["last_run"]["daily"] == "unconfirmed"
    # Same account and pinned Vault, different physical Daily role. A service
    # restart alone must not be taken as an operator's change of destination.
    (store.state / BINDINGS_FILE).unlink()
    dav.folder(f"Selected Vault/{role_folder('daily')}")
    dav.calls.clear()
    with scheduled(SetupStore(store.state), [FEB29], dav) as job:
        assert tick_and_drain(job)
        assert job.status()["last_run"]["status"] == "source_unavailable"
        assert not dav.calls
    with scheduled(store, [FEB29], dav, enabled=False) as off:
        assert not off.tick() and not dav.calls
    with scheduled(store, [FEB29], dav) as rearmed:
        assert tick_and_drain(rearmed)
        last = rearmed.status()["last_run"]
        assert (last["daily"], last["monthly"]) == ("unconfirmed", "preserved")
        assert PendingCreates(store.state).get(DAILY) is not None
        assert all(m == "PROPFIND" for m, _, _ in dav.calls)


def test_midnight_during_template_get_does_not_start_yesterdays_create(setup):
    store, dav = setup
    clock = [FEB29]
    def midnight(_server, path):
        if path == template_path(DAILY):
            clock[0] += timedelta(minutes=1)
    dav.on_get = midnight
    with scheduled(store, clock, dav) as job:
        assert tick_and_drain(job)
        last = job.status()["last_run"]
        assert (last["date_jst"], last["status"], last["monthly"]) == ("2024-02-29", "date_changed", "not_attempted")
        assert not any(m in ("PUT", "MKCOL") for m, _, _ in dav.calls)
        assert tick_and_drain(job)
        assert job.status()["last_run"]["date_jst"] == "2024-03-01"
        assert job.status()["last_run"]["status"] == "confirmed"


def _crash_after_put(state, unix_address, qualification):
    """A fresh process: abrupt exit after DAV 201, before the local receipt."""
    from obsidian_automation import periodic_note_create
    from periodic_dav_fixture import _ServerState

    store = SetupStore(state)
    client = _ServerState()
    client._address = unix_address
    def crash(*_args, **_kwargs):
        os._exit(73)
    periodic_note_create._readback = crash
    with closing(SnapshotJob(state, None)) as owner, PeriodicNotesJob(
        store, owner, FakeFence(), enabled=True, clock=lambda: FEB29,
        qualified_scope=qualification, transport_factory=client.factory,
    ) as job:
        job.tick()
        job._worker.join()


def test_process_crash_after_remote_create_reconciles_without_a_second_put(setup):
    store, dav = setup
    process = multiprocessing.get_context("spawn").Process(
        target=_crash_after_put, args=(store.state, dav._address, dav.qualification))
    with closing(process) as child:
        child.start()
        child.join(10)
        if child.is_alive():
            child.terminate()
            child.join()
            pytest.fail("crash injection timed out")
        assert child.exitcode == 73
    assert [p for p, _ in puts(dav)] == [target_path(DAILY)]
    assert PendingCreates(store.state).get(DAILY) is not None
    dav.calls.clear()
    with scheduled(SetupStore(store.state), [FEB29], dav) as recovered:
        interrupted = recovered.status()["last_run"]
        assert (interrupted["status"], interrupted["daily"], interrupted["monthly"]) == (
            "interrupted", "unconfirmed", "not_attempted")
        assert tick_and_drain(recovered)
        last = recovered.status()["last_run"]
        assert (last["daily"], last["monthly"], last["status"]) == ("reconciled", "created_verified", "confirmed")
        assert [p for p, _ in puts(dav)] == [target_path(MONTHLY)]
        assert PendingCreates(store.state).get(DAILY) is None
