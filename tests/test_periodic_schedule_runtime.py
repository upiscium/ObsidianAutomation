"""Qualification, wall-clock cadence, source-local settings history, and process exit."""
from contextlib import closing
from datetime import timedelta
import json
import multiprocessing
import os
import sqlite3
import threading

import pytest

from obsidian_automation.note_mode_settings import SettingsConflict, SettingsUnavailable
from obsidian_automation.periodic_note_job import PeriodicNotesJob
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.snapshot_setup import SetupStore
from obsidian_automation.vault_root_activation import DashboardJobFence
from test_303_v1b2_dav_verifier import VERIFIED
from test_periodic_job_dav import FEB29, tick_and_drain
from test_periodic_note_create import DAILY, MONTHLY, setup, target_path
from test_periodic_preview import preview_args
from test_periodic_schedule_binding import setting, start


def test_editing_cadence_is_not_run_once_and_missed_slots_coalesce(setup):
    store, s = setup
    clock = [FEB29]  # Feb 29 23:59 JST
    with closing(SnapshotJob(store.state, None)) as owner, PeriodicNotesJob(
        store, owner, DashboardJobFence(store, snapshot_job=owner), managed=True, clock=lambda:clock[0],
        proof=VERIFIED, preview_factory=preview_args(s)["read_factory"],
    ) as job:
        panel = job.schedule
        panel.save(setting(panel.read(), "dry_run"))
        assert tick_and_drain(job)
        view = panel.read()
        assert view["next_due_at"] == "2024-02-29T15:00:00+00:00"
        edited = panel.save({**setting(view, "dry_run"), "anchor_local_time":"07:05", "interval_seconds":1800})
        assert edited["next_due_at"] == "2024-02-29T15:05:00+00:00"
        clock[0] += timedelta(minutes=1)
        calls = len(s.calls)
        assert not job.tick() and len(s.calls) == calls
        clock[0] += timedelta(days=2, minutes=27)
        assert tick_and_drain(job) and not job.tick()
        view = panel.read()
        assert view["last_attempted"]["date_jst"] == "2024-03-03" and view["last_verified"] is None
        assert view["next_due_at"] == "2024-03-02T15:35:00+00:00"
        assert owner.db.execute("SELECT date_jst FROM periodic_note_runs ORDER BY id").fetchall() == [("2024-02-29",), ("2024-03-03",)]
        assert {m for m,_,_ in s.calls} == {"PROPFIND","GET"} and not (store.state/"periodic-create.sqlite3").exists()


def test_production_defaults_and_wrong_scope_cannot_be_armed(setup):
    store, s = setup
    cases = [({}, False), ({"qualified_scope":s.qualification}, False), ({"proof":VERIFIED}, True)]
    with closing(SnapshotJob(store.state, None)) as owner:
        for args, can_read in cases:
            with PeriodicNotesJob(store, owner, DashboardJobFence(store, snapshot_job=owner), managed=True, **args) as job:
                view = job.schedule.read()
                assert view["can_dry_run"] is can_read and not view["can_enable_on"]
                for mode in (("on",) if can_read else ("on","dry_run")):
                    with pytest.raises(SettingsConflict, match="provider_unqualified"):
                        job.schedule.save(setting(view, mode))
                assert job.schedule.read() == view and not job.tick() and not s.calls


def _die_after_create(state, address, qualification):
    from obsidian_automation import periodic_note_create
    from periodic_dav_fixture import _ServerState
    client = _ServerState()
    client._address, client.qualification = address, qualification
    periodic_note_create._readback = lambda *args, **kwargs: os._exit(83)
    with closing(SnapshotJob(state, None)) as owner, start(SetupStore(state), client, owner) as job:
        assert job.schedule.read()["mode"] == "on" and job.tick()
        job._worker.join()


def test_real_process_exit_then_unqualified_restart_dry_run_does_not_recover_a_put(setup):
    store, s = setup
    with closing(SnapshotJob(store.state, None)) as owner, start(store, s, owner) as job:
        on = job.schedule.save(setting(job.schedule.read(), "on"))
        assert job.schedule.read()["last_attempted"] is None
    with closing(multiprocessing.get_context("spawn").Process(
        target=_die_after_create, args=(store.state, s._address, s.qualification),
    )) as child:
        child.start()
        child.join(15)
        if child.is_alive():
            child.terminate()
            child.join()
            pytest.fail("crash fixture timed out")
        assert child.exitcode == 83
    assert [p for m,p,_ in s.calls if m == "PUT"] == [target_path(DAILY)]
    before, journal = len(s.calls), store.state / "periodic-create.sqlite3"
    pending = journal.read_bytes()
    with closing(SnapshotJob(store.state, None)) as owner, start(store, s, owner, qualified=False) as job:
        view = job.schedule.read()
        assert view["revision"] != on["revision"] and view["mode"] == "on" and view["effective_mode"] == "off"
        last = view["last_attempted"]
        assert last["status"] == "interrupted" and last["mode"] == "on"
        assert last["daily"] is last["monthly"] is view["last_verified"] is None and not job.tick()
        with pytest.raises(SettingsConflict, match="stale_settings"):
            job.schedule.save(setting(on, "dry_run"))
        job.schedule.save(setting(view, "dry_run"))
        assert tick_and_drain(job)
        view = job.schedule.read()
        assert (view["last_attempted"]["status"], view["last_attempted"]["reason"]) == ("preview_blocked", "pending_create_intent")
        assert view["last_attempted"]["daily"] is view["last_attempted"]["monthly"] is view["last_verified"] is None
        assert journal.read_bytes() == pending and len(s.calls) == before and target_path(MONTHLY) not in s.contents


def test_unrecognized_setting_after_admission_refuses_worker_without_falling_back_to_on(setup):
    store, s = setup
    entered, release = threading.Event(), threading.Event()
    with closing(SnapshotJob(store.state, None)) as owner, start(store, s, owner) as job:
        panel = job.schedule
        panel.save(setting(panel.read(), "dry_run"))
        original = job._perform
        def hold(*args):
            entered.set()
            assert release.wait(6)
            return original(*args)
        job._perform = hold
        assert job.tick()
        try:
            assert entered.wait(5)
            with closing(sqlite3.connect(store.state / "snapshot.sqlite3")) as db, db:
                db.execute("UPDATE note_mode_settings SET mode='on'")
        finally:
            release.set()
            job._worker.join(6)
        assert not job._worker.is_alive()
        assert owner.db.execute("SELECT mode,status,confirmed_at FROM periodic_note_runs").fetchall() == [("dry_run","skipped",None)]
        with pytest.raises(SettingsUnavailable):
            panel.read()
        assert not s.calls


@pytest.mark.parametrize("corruption", [
    "reason='PRIVATE text'", "daily=zeroblob(100000)", "mode='dry_run'", "status='not a known status'",
    "admitted_at='9999-12-31T23:59:00+00:00',date_jst='9999-12-31'",
])
def test_unknown_or_oversized_history_never_becomes_a_public_receipt(setup, corruption):
    store, s = setup
    with closing(SnapshotJob(store.state, None)) as owner, start(store, s, owner) as job:
        job.schedule.save(setting(job.schedule.read(), "on"))
        assert tick_and_drain(job)
        before = len(s.calls)
        with owner.db as db:
            db.execute(f"UPDATE periodic_note_runs SET {corruption}")
        view = job.schedule.read()
        assert view["last_attempted"] is view["last_verified"] is None
        assert "PRIVATE" not in json.dumps(view) and len(s.calls) == before
