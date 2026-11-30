"""Exercise the actual in-app Subscription worker and its private HTTP DAV edges."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import multiprocessing
import os
import sys
import threading

import pytest

from obsidian_automation import snapshot_app, subscription_fx
from obsidian_automation.periodic_note_job import PeriodicNotesJob
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.snapshot_setup import SetupStore
from obsidian_automation.subscription_job import SubscriptionJob
from obsidian_automation.subscription_journal import PendingPostings
from obsidian_automation.vault_bindings import BINDINGS_FILE
from test_303_v1b2_dav_verifier import VERIFIED
from test_303_v1d_vault_root_activation import FakeFence
from test_periodic_note_create import setup
from test_periodic_job_dav import tick_and_drain
from test_subscription_posting import KEY, MONTH, MONTHLY, SRC, definition, qualified, vault

# 23:59 Jan 31 JST. Never ask the workstation calendar to pick a month.
NOW = datetime(2025, 1, 31, 14, 59, tzinfo=timezone.utc)


def options(s):
    return dict(create_scope=s.qualification, qualified_scope=qualified(s), proof=VERIFIED,
                periodic_factory=s.factory, read_factory=s.subscription_read_factory,
                write_factory=s.subscription_write_factory)


@pytest.mark.parametrize("periodic_enabled", [False, True])
def test_fresh_app_runs_only_opted_in_workers_and_one_monthly_create(vault, monkeypatch, periodic_enabled):
    store, s = vault
    del s.nc.nodes[MONTHLY]
    s.file(SRC, definition("usd", "1.10", "currency: USD\nexchange_rate_mode: auto\n"))
    fx_calls = []

    def fixture_quote():
        fx_calls.append(1)
        return b'{"base":"USD","quote":"JPY","date":"2025-01-30","rate":150.2}'

    monkeypatch.setattr(subscription_fx, "_network_quote", fixture_quote)
    launched, drained = {}, []

    def scoped(cls):
        def build(store, owner, fence, *, enabled, **manual):
            event = threading.Event()

            def clock():
                event.set()
                return NOW

            extra = options(s) if cls is SubscriptionJob else dict(qualified_scope=s.qualification, transport_factory=s.factory)
            job = cls(store, owner, fence, enabled=enabled, clock=clock, **extra, **manual)
            launched[cls] = (event, job)
            return job
        return build

    class Server:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def serve_forever(self, **_):
            owner = self.snapshot_job
            hooks = [hook.__self__ for hook in owner._tick_hooks]
            for cls, (started, job) in launched.items():
                if cls is PeriodicNotesJob and not periodic_enabled:
                    assert job not in hooks and not job.status()["enabled"]
                    continue
                assert job in hooks and started.wait(10)
                with owner._lock:
                    worker = job._worker
                worker.join(15)
                assert job.status()["last_run"]["status"] == "confirmed"
                drained.append(worker)
            receipt = launched[SubscriptionJob][1].status()["last_confirmed"]
            assert (receipt["date_jst"], receipt["posting"], receipt["verified_count"]) == (
                "2025-01-31", "posted_verified", 1)
            assert not owner.settings()["enabled"] and not self.daily_job.settings()["enabled"]
            assert not owner.db.execute("SELECT 1 FROM runs").fetchone()
            drained.append(owner._scheduler)

    monkeypatch.setattr(snapshot_app, "make_server", lambda **_: Server())
    monkeypatch.setattr(snapshot_app, "PeriodicNotesJob", scoped(PeriodicNotesJob))
    monkeypatch.setattr(snapshot_app, "SubscriptionJob", scoped(SubscriptionJob))
    args = ["snapshot-app", "--state", str(store.state), "--subscriptions"]
    monkeypatch.setattr(sys, "argv", args + (["--periodic-notes"] if periodic_enabled else []))
    assert snapshot_app.main() == 0
    assert not any(thread.is_alive() for thread in drained)
    puts = [(p, h) for m, p, h in s.calls if m == "PUT"]
    month_puts = [h for p, h in puts if p == MONTHLY]
    assert len(puts) == 2 + int(periodic_enabled)
    assert len(month_puts) == 2 and month_puts[0]["If-None-Match"] == "*" and "If-Match" in month_puts[1]
    assert fx_calls == [1] and b"[expense:: 166]" in s.contents[MONTHLY]
    assert b"[exchange_rate_date:: 2025-01-30]" in s.contents[MONTHLY]


def test_flag_alone_is_not_provider_authority_and_default_off_does_no_io(vault, monkeypatch):
    store, s = vault
    monkeypatch.setattr(subscription_fx, "_network_quote", lambda: pytest.fail("unqualified FX call"))
    with closing(SnapshotJob(store.state, None)) as owner:
        with SubscriptionJob(store, owner, FakeFence(), **options(s)) as off:
            assert off.status() == {"enabled": False, "next_due": None, "last_run": None, "last_confirmed": None}
            assert not off.tick() and not s.calls
            assert not owner.db.execute("SELECT 1 FROM sqlite_master WHERE name='subscription_runs'").fetchone()
        with SubscriptionJob(store, owner, FakeFence(), enabled=True, clock=lambda: NOW) as unqualified:
            assert tick_and_drain(unqualified)
            last = unqualified.status()["last_run"]
            assert (last["status"], last["monthly"], last["reason"]) == (
                "incomplete", "not_attempted", "inventory_provider_unverified")
            assert unqualified.status()["last_confirmed"] is None and not s.calls


def test_busy_right_before_jst_midnight_does_not_delay_new_month_or_replay_old(vault):
    store, s = vault
    clock, fence = [NOW], FakeFence(busy=True)
    with closing(SnapshotJob(store.state, None)) as owner, SubscriptionJob(
        store, owner, fence, enabled=True, clock=lambda: clock[0], **options(s)
    ) as job:
        assert tick_and_drain(job) and job.status()["last_run"]["status"] == "deferred_busy"
        assert job.status()["next_due"] == "2025-01-31T15:00:00+00:00" and not s.calls
        clock[0] += timedelta(minutes=1)
        fence.busy = False
        assert tick_and_drain(job)
        last = job.status()["last_run"]
        assert (last["date_jst"], last["monthly"], last["posting"], last["verified_count"]) == (
            "2025-02-01", "created_verified", "unchanged", 0)
        assert job.status()["last_confirmed"] == last
        assert not any(p == MONTHLY and m in ("PUT", "GET") for m, p, _ in s.calls)
        assert not job.tick()


def test_restart_with_changed_mapping_does_not_adopt_a_new_vault_or_project_old_confirmation(vault):
    store, s = vault
    with closing(SnapshotJob(store.state, None)) as owner, SubscriptionJob(
        store, owner, FakeFence(), enabled=True, clock=lambda: NOW, **options(s)
    ) as first:
        assert tick_and_drain(first) and first.status()["last_confirmed"]["posting"] == "posted_verified"
    with closing(SnapshotJob(store.state, None)) as owner:
        (store.state / BINDINGS_FILE).unlink()
        s.calls.clear()
        with SubscriptionJob(store, owner, FakeFence(), enabled=True, clock=lambda: NOW, **options(s)) as stale:
            assert tick_and_drain(stale) and stale.status()["last_run"]["status"] == "source_unavailable"
            assert stale.status()["last_confirmed"] is None and not s.calls
        with SubscriptionJob(store, owner, FakeFence()) as off:
            assert not off.tick()
        with SubscriptionJob(store, owner, FakeFence(), enabled=True, clock=lambda: NOW, **options(s)) as rebound:
            assert rebound.status()["last_confirmed"] is None  # historical receipt belongs to old binding
            assert tick_and_drain(rebound) and rebound.status()["last_confirmed"]["posting"] == "unchanged"
            assert not any(m == "PUT" for m, _, _ in s.calls)


def _crash_at_posting(state, address, scope, stage):
    from periodic_dav_fixture import _ServerState
    s = _ServerState()
    s._address, s.qualification = address, scope
    args = options(s)

    def crash_factory(*args):
        edge = s.subscription_write_factory(*args)
        send = edge.put_monthly

        def crash(*a, **kw):
            if stage == "after":
                assert send(*a, **kw) == 204
            os._exit(73)

        edge.put_monthly = crash
        return edge

    args["write_factory"] = crash_factory
    with closing(SnapshotJob(state, None)) as owner, SubscriptionJob(
        SetupStore(state), owner, FakeFence(), enabled=True, clock=lambda: NOW, **args
    ) as job:
        job.tick()
        job._worker.join()


@pytest.mark.parametrize("stage", ["before", "after"])
def test_interrupted_receipt_and_pending_append_have_distinct_restart_outcomes(vault, stage):
    store, s = vault
    process = multiprocessing.get_context("spawn").Process(
        target=_crash_at_posting, args=(store.state, s._address, s.qualification, stage))
    with closing(process) as child:
        child.start()
        child.join(20)
        if child.is_alive():
            child.terminate()
            child.join()
            pytest.fail("Subscription process did not reach crash injection")
        assert child.exitcode == 73
    assert PendingPostings(store.state).get(MONTH)
    if stage == "after":
        s.file(MONTHLY, s.contents[MONTHLY] + b"keep this note\r\n")
    n = len(s.calls)
    with closing(SnapshotJob(store.state, None)) as owner, SubscriptionJob(
        SetupStore(store.state), owner, FakeFence(), enabled=True, clock=lambda: NOW,
        proof=VERIFIED, read_factory=s.subscription_read_factory,
    ) as recovered:  # no create or append qualification on restart
        assert recovered.status()["last_run"]["status"] == "interrupted"
        assert recovered.status()["last_confirmed"] is None and tick_and_drain(recovered)
        r = recovered.status()["last_run"]
        expected = ("confirmed", "reconciled", 1) if stage == "after" else ("incomplete", "unconfirmed", 0)
        assert r["monthly"] == "not_attempted" and (r["status"], r["posting"], r["verified_count"]) == expected
        assert bool(recovered.status()["last_confirmed"]) == (stage == "after")
        assert not recovered.tick()
    assert s.contents[MONTHLY].count(KEY) == int(stage == "after")
    assert not any(m not in ("GET", "PROPFIND") for m, _, _ in s.calls[n:])
    assert {p for m, p, _ in s.calls[n:] if m == "GET"} == {MONTHLY}


def test_legacy_app_refuses_subscription_schedule(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["snapshot-app", "--config", "not-opened", "--subscriptions"])
    with pytest.raises(SystemExit) as e:
        snapshot_app.main()
    assert e.value.code == 2
