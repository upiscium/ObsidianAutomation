"""Actual scheduler dispatch, independent failures, redaction, and process death."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import multiprocessing
import os
import sys
import threading

import pytest

from obsidian_automation import snapshot_app
from obsidian_automation.periodic_create_journal import PendingCreates
from obsidian_automation.recurring_job import RecurringJob
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.snapshot_setup import SetupStore
from obsidian_automation.subscription_job import SubscriptionJob
from test_303_v1b2_dav_verifier import VERIFIED
from test_303_v1d_vault_root_activation import FakeFence
from test_periodic_job_dav import tick_and_drain
from test_periodic_note_create import VAULT, setup
from test_recurring_inventory import DAY, REG, fixture, year_month
from test_recurring_task_create import DESTINATION, SOURCE, TARGET, qualifier
from test_subscription_job_dav import NOW as JANUARY, options as subscription_options
from test_subscription_posting import SRC, definition, vault

NOW = datetime(2024, 2, 29, 14, 58, tzinfo=timezone.utc)


def options(s):
    return dict(proof=VERIFIED, qualified_scope=qualifier(s),
                read_factory=s.inventory_factory, create_factory=s.recurring_factory)


def test_recurring_and_billing_have_separate_outcomes_on_the_same_real_scheduler(fixture, vault, monkeypatch):
    store, s = fixture
    assert fixture == vault
    s.file(SRC, definition("usd", "1.10", "currency: USD\nexchange_rate_mode: auto\n"))
    launched = {}

    def scoped(cls):
        def build(store, owner, fence, *, enabled, **manual):
            event = threading.Event()

            def clock():
                event.set()
                return JANUARY

            def no_quote(_):
                raise OSError("offline fixture")

            args = options(s) if cls is RecurringJob else {**subscription_options(s), "quote_source": no_quote}
            job = cls(store, owner, fence, enabled=enabled, clock=clock, **args, **manual)
            launched[cls] = event, job
            return job
        return build

    class Server:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def serve_forever(self, **_):
            assert not self.daily_job.settings()["enabled"] and self.daily_job.publisher is None
            hooks = [h.__self__ for h in self.snapshot_job._tick_hooks]
            assert len(hooks) == 6  # the normal four, then Subscription and Recurring; Periodic is Off
            for event, job in launched.values():
                assert job in hooks and event.wait(10)
                with self.snapshot_job._lock:
                    worker = job._worker
                worker.join(15)
                assert not worker.is_alive()
            billing = launched[SubscriptionJob][1].status()
            tasks = launched[RecurringJob][1].status()
            assert billing["last_confirmed"] is None and billing["last_run"]["reason"] == "fx_quote_unavailable"
            assert tasks["last_confirmed"] == tasks["last_run"]
            assert (tasks["last_run"]["status"], tasks["last_run"]["created"]) == ("complete", 1)
            assert "rct_a" not in repr(tasks) and not self.snapshot_job.db.execute("SELECT 1 FROM runs").fetchone()

    monkeypatch.setattr(snapshot_app, "make_server", lambda **_: Server())
    monkeypatch.setattr(snapshot_app, "RecurringJob", scoped(RecurringJob))
    monkeypatch.setattr(snapshot_app, "SubscriptionJob", scoped(SubscriptionJob))
    monkeypatch.setattr(sys, "argv", ["snapshot-app", "--state", str(store.state), "--subscriptions", "--recurring-tasks"])
    assert snapshot_app.main() == 0
    assert [p for m, p, _ in s.calls if m == "PUT"] == [f"{VAULT}/02-Task/2025/01/20250131-R-rct_a.md"]


def test_off_and_unqualified_make_no_dav_calls(fixture):
    store, s = fixture
    with closing(SnapshotJob(store.state, None)) as owner:
        with RecurringJob(store, owner, FakeFence(), **options(s)) as off:
            assert not off.tick() and off.status()["last_run"] is None
            assert not owner.db.execute("SELECT 1 FROM sqlite_master WHERE name='recurring_runs'").fetchone()
        with RecurringJob(store, owner, FakeFence(), enabled=True, clock=lambda: NOW) as unqualified:
            assert tick_and_drain(unqualified)
            assert unqualified.status()["last_run"]["reason"] == "inventory_provider_unverified"
            assert unqualified.status()["last_confirmed"] is None and not s.calls


def test_new_day_failure_keeps_the_previous_verified_counts(fixture):
    store, s = fixture
    clock = [NOW]
    with closing(SnapshotJob(store.state, None)) as owner, RecurringJob(
        store, owner, FakeFence(), enabled=True, clock=lambda: clock[0], **options(s)
    ) as job:
        assert tick_and_drain(job)
        confirmed = job.status()["last_confirmed"]
        assert (confirmed["date_jst"], confirmed["status"], confirmed["created"]) == (DAY.isoformat(), "complete", 1)
        assert not job.tick()
        clock[0] += timedelta(days=3)
        s.file(f"{REG}/duplicate.md", s.contents[SOURCE])
        s.calls.clear()
        assert tick_and_drain(job)
        fail = job.status()["last_run"]
        assert (fail["date_jst"], fail["reason"], fail["planned"]) == ("2024-03-03", "duplicate_recurring_uid", None)
        assert job.status()["last_confirmed"] == confirmed
        assert not any(m in ("PUT", "MKCOL") for m, _, _ in s.calls)


def _crash_in_writer(state, address, qualification, stage):
    from periodic_dav_fixture import _ServerState
    s = _ServerState()
    s._address, s.qualification = address, qualification
    args = options(s)

    def crashing(*connection):
        edge = s.recurring_factory(*connection)
        send = edge.create_task

        def crash(*a, **kw):
            if stage == "after":
                assert send(*a, **kw) == 201
            os._exit(72)

        edge.create_task = crash
        return edge

    args["create_factory"] = crashing
    with closing(SnapshotJob(state, None)) as owner, RecurringJob(
        SetupStore(state), owner, FakeFence(), enabled=True, clock=lambda: NOW, **args
    ) as job:
        job.tick()
        job._worker.join()


@pytest.mark.parametrize("stage", ["before", "after"])
def test_crash_with_definition_removed_and_civil_day_changed_only_reads_armed_occurrence(fixture, stage):
    store, s = fixture
    year_month(s)
    proc = multiprocessing.get_context("spawn").Process(
        target=_crash_in_writer, args=(store.state, s._address, s.qualification, stage))
    with closing(proc) as child:
        child.start()
        child.join(20)
        if child.is_alive():
            child.terminate()
            child.join()
            pytest.fail("Recurring process did not reach armed effect")
        assert child.exitcode == 72
    journal = PendingCreates(store.state)
    assert journal.get(TARGET)
    del s.nc.nodes[SOURCE]
    s.calls.clear()
    with closing(SnapshotJob(store.state, None)) as owner, RecurringJob(
        SetupStore(store.state), owner, FakeFence(), enabled=True, clock=lambda: NOW + timedelta(minutes=2),
        proof=VERIFIED, read_factory=s.inventory_factory,  # no create authority
    ) as recovered:
        assert recovered.status()["last_run"]["status"] == "interrupted"
        assert recovered.status()["last_confirmed"] is None and tick_and_drain(recovered)
        r = recovered.status()["last_run"]
        assert (r["planned"], r["created"], r["reconciled"]) == (None, 0, int(stage == "after"))
        assert r["status"] == ("recovery_only" if stage == "after" else "unconfirmed")
        assert bool(recovered.status()["last_confirmed"]) == (stage == "after")
        assert bool(journal.get(TARGET)) == (stage == "before")
        assert not recovered.tick()
    assert [p for m, p, _ in s.calls if m == "GET"] == ([DESTINATION] if stage == "after" else [])
    assert not any(m in ("PUT", "MKCOL", "DELETE") or p.startswith(REG) for m, p, _ in s.calls)


def test_recurring_flag_rejected_on_legacy_config(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["snapshot-app", "--config", "not-opened", "--recurring-tasks"])
    with pytest.raises(SystemExit) as e:
        snapshot_app.main()
    assert e.value.code == 2
