"""Manual admission survives effect ambiguity. No client data is write authority."""
from contextlib import closing, contextmanager
import json
import multiprocessing
import os
import sys
import threading

import pytest

from obsidian_automation import note_requests, snapshot_app, subscription_requests
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.snapshot_setup import SetupStore
from obsidian_automation.subscription_job import SubscriptionJob
from obsidian_automation.subscription_journal import PendingPostings
from obsidian_automation.vault_bindings import BINDINGS_FILE
from obsidian_automation.vault_root_activation import DashboardJobFence
from test_periodic_note_create import setup
from test_subscription_job_dav import NOW, options
from test_subscription_posting import KEY, MONTH, MONTHLY, original, vault
from test_subscription_run_once_http import _post, _request, _session


RID = "0123456789abcdef" * 2


@contextmanager
def manual(store, s, **kwargs):
    with closing(SnapshotJob(store.state, None)) as owner, SubscriptionJob(
        store, owner, DashboardJobFence(store, snapshot_job=owner), manual_enabled=True, clock=lambda: NOW,
        **{**options(s), **kwargs}
    ) as job:
        yield job


def drain(job):
    job._worker.join(10)
    assert not job._worker.is_alive()


def _crash(state, address, qualified, stage):
    from periodic_dav_fixture import _ServerState

    s = _ServerState()
    s._address, s.qualification = address, qualified

    def writer(*a):
        edge = s.subscription_write_factory(*a)
        send = edge.put_monthly

        def crash(*args, **kw):
            if stage == "after_put":
                assert send(*args, **kw) == 204
            os._exit(73)

        edge.put_monthly = crash
        return edge

    with manual(SetupStore(state), s, write_factory=writer) as job:
        if stage == "queued":
            job._run_manual = lambda *args: os._exit(73)
        elif stage == "after_readback":
            transition = job._requests.transition

            def before_receipt(*args):
                if args[-1][0] == "confirmed":
                    os._exit(73)  # journal already retired, final request receipt not committed
                return transition(*args)

            job._requests.transition = before_receipt
            job._args["write_factory"] = s.subscription_write_factory
        job.submit_manual(RID, MONTH.label)
        job._worker.join()


@pytest.mark.parametrize("stage", ["queued", "before_put", "after_put", "after_readback"])
def test_process_exit_then_same_id_reads_receipt_only(vault, stage):
    store, s = vault
    process = multiprocessing.get_context("spawn").Process(
        target=_crash, args=(store.state, s._address, s.qualification, stage))
    with closing(process) as child:
        child.start()
        child.join(20)
        if child.is_alive():
            child.terminate()
            child.join()
            pytest.fail("manual worker did not reach crash injection")
        assert child.exitcode == 73
    assert bool(PendingPostings(store.state).get(MONTH)) == (stage in ("before_put", "after_put"))
    n = int(stage in ("after_put", "after_readback"))
    assert sum(m == "PUT" for m, _, _ in s.calls) == n and s.contents[MONTHLY].count(KEY) == n
    before = list(s.calls)
    with manual(SetupStore(store.state), s) as reopened:
        receipt = reopened.lookup_manual(RID)
        assert receipt == dict(request_id=RID, target_month=MONTH.label, status="interrupted",
                               posting="unconfirmed", verified_count=0, reason="interrupted")
        assert reopened.submit_manual(RID, MONTH.label) == ("replayed", receipt)
        assert reopened._worker is None and s.calls == before


def test_412_is_not_retried_by_old_request_but_a_new_manual_run_may_replan(vault):
    store, s = vault
    newer = original() + b"Preserve this edit.\r\n"
    s.before_update = lambda state, path: state.file(path, newer)
    with manual(store, s) as job:
        assert job.submit_manual(RID, MONTH.label)[0] == "accepted"
        drain(job)
        first = job.lookup_manual(RID)
        assert first["posting"] == "precondition_failed" and not PendingPostings(store.state).get(MONTH)
    before = list(s.calls)
    s.before_update = None
    with manual(SetupStore(store.state), s) as job:
        assert job.submit_manual(RID, MONTH.label) == ("replayed", first) and s.calls == before
        job.submit_manual("b" * 32, MONTH.label)
        drain(job)
        assert job.lookup_manual("b" * 32)["posting"] == "posted_verified" and job.lookup_manual(RID) == first
    assert s.contents[MONTHLY].endswith(b"Preserve this edit.\r\n") and s.contents[MONTHLY].count(KEY) == 1


def test_capacity_does_not_recycle_request_ids(vault, monkeypatch):
    monkeypatch.setattr(note_requests, "MAX_REQUESTS", 1)
    store, s = vault
    with manual(store, s) as job:
        job.submit_manual(RID, MONTH.label)
        drain(job)
        receipt = job.lookup_manual(RID)
    before = list(s.calls)
    with manual(SetupStore(store.state), s) as job:
        with pytest.raises(subscription_requests.RequestConflict, match="^receipt_capacity$"):
            job.submit_manual("b" * 32, MONTH.label)
        assert job.lookup_manual("b" * 32) is None and job.submit_manual(RID, MONTH.label) == ("replayed", receipt)
    assert s.calls == before


def test_no_production_write_authority_is_granted_by_manual_flag(vault):
    store, s = vault
    with closing(SnapshotJob(store.state, None)) as owner, SubscriptionJob(
        store, owner, DashboardJobFence(store, snapshot_job=owner), manual_enabled=True, clock=lambda: NOW
    ) as job:  # the real launcher's default proof and lack of writer qualification
        job.submit_manual(RID, MONTH.label)
        drain(job)
        receipt = job.lookup_manual(RID)
        assert (receipt["status"], receipt["posting"], receipt["reason"]) == (
            "incomplete", "blocked", "inventory_provider_unverified")
        assert job.submit_manual(RID, MONTH.label) == ("replayed", receipt) and not s.calls


def test_malformed_stored_receipt_is_neither_public_data_nor_new_work(vault):
    store, s = vault
    with manual(store, s) as job:
        job.submit_manual(RID, MONTH.label)
        drain(job)
        previous = list(s.calls)
        with job._owner.db as db:
            db.execute("UPDATE subscription_requests SET reason=? WHERE request_id=?", ("unexpected private text", RID))
        for call in (lambda: job.lookup_manual(RID), lambda: job.submit_manual(RID, MONTH.label)):
            with pytest.raises(subscription_requests.RequestsUnavailable):
                call()
        assert s.calls == previous


def test_scope_rebind_does_not_disclose_or_reuse_an_old_request(vault):
    store, s = vault
    with manual(store, s) as job:
        job.submit_manual(RID, MONTH.label)
        drain(job)
        assert job.lookup_manual(RID)["status"] == "confirmed"
        (store.state / BINDINGS_FILE).unlink()  # launch binding is now stale
        with pytest.raises(subscription_requests.RequestsUnavailable):
            job.lookup_manual(RID)
    before = list(s.calls)
    with manual(store, s) as stale:
        with pytest.raises(subscription_requests.RequestsUnavailable):
            stale.submit_manual(RID, MONTH.label)
    with closing(SnapshotJob(store.state, None)) as owner, SubscriptionJob(
        store, owner, DashboardJobFence(store, snapshot_job=owner)
    ) as off:  # explicit Off releases the launch binding, not admission records
        assert not off.manual_enabled
    with manual(store, s) as rebound:
        assert rebound.lookup_manual(RID) is None
        with pytest.raises(subscription_requests.RequestConflict, match="^request_conflict$"):
            rebound.submit_manual(RID, MONTH.label)
    assert s.calls == before


def test_real_fresh_app_mounts_manual_panel_without_enabling_any_schedule(vault, monkeypatch):
    store, s = vault
    original_job = snapshot_app.SubscriptionJob
    serving = snapshot_app.make_server
    entered = threading.Event()

    def fixture_job(store, owner, fence, **kwargs):
        return original_job(store, owner, fence, clock=lambda: NOW, **kwargs, **options(s))

    def server(**kwargs):
        app = serving(**kwargs)
        loop = app.serve_forever

        def simulate_browser(**_):
            thread = threading.Thread(target=loop, kwargs={"poll_interval": 0.01})
            thread.start()
            try:
                port = app.server_port
                assert app.subscription_run_once.manual_enabled
                assert not any(isinstance(h.__self__, original_job) for h in app.snapshot_job._tick_hooks)
                code, page = _request(port, "GET", "/")
                assert code == 200 and page.count(b'id="subscription-run"') == 1
                assert b'/static/subscription-run-once.js' in page
                assert _request(port, "GET", "/static/subscription-run-once.js")[0] == 200 and not s.calls
                assert _post(port, _session(port), RID, MONTH.label)[0] == 202
                drain(app.subscription_run_once)
                code, body = _request(port, "GET", "/api/v1/subscriptions/requests/" + RID)
                assert code == 200 and json.loads(body)["posting"] == "posted_verified"
                entered.set()
            finally:
                app.shutdown()
                thread.join(5)

        app.serve_forever = simulate_browser
        return app

    monkeypatch.setattr(snapshot_app, "SubscriptionJob", fixture_job)
    monkeypatch.setattr(snapshot_app, "make_server", server)
    monkeypatch.setattr(sys, "argv", ["snapshot-app", "--state", str(store.state), "--port", "0", "--subscription-run-once"])
    assert snapshot_app.main() == 0 and entered.is_set()
    assert len([p for m,p,_ in s.calls if m == "PUT"]) == 1 and s.contents[MONTHLY].count(KEY) == 1


def test_legacy_config_cannot_opt_into_manual_posting(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["snapshot-app", "--config", "not-opened", "--subscription-run-once"])
    with pytest.raises(SystemExit) as exc:
        snapshot_app.main()
    assert exc.value.code == 2
