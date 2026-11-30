"""One server-selected Daily/Monthly pair; two independent create intents, one durable request."""
from collections import Counter
from contextlib import closing, contextmanager
from datetime import timedelta
import json
import multiprocessing
import os
import shutil
import threading
from urllib.parse import quote

import pytest

from obsidian_automation import admin_dashboard
from obsidian_automation.periodic_create_journal import PendingCreates
from obsidian_automation.periodic_note_job import PeriodicNotesJob
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.snapshot_setup import SetupStore
from obsidian_automation.vault_root_activation import DashboardJobFence
from test_303_v1b2_dav_verifier import ORIGIN, PREFIX
from test_periodic_job_dav import FEB29
from test_periodic_note_create import DAILY, MONTHLY, puts, rendered, setup, target_path
from test_recurring_run_once_http import _panel, _request, _session

RID = "4" * 32
BASE = "/api/v1/periodic"
QUEUED = dict(request_id=RID, date_jst="2024-02-29", status="queued", reason="accepted", daily=None, monthly=None)


@contextmanager
def periodic(store, s, *, manual=True, schedule=False, clock=lambda: FEB29, qualified=True):
    with closing(SnapshotJob(store.state, None)) as owner, PeriodicNotesJob(
        store, owner, DashboardJobFence(store, snapshot_job=owner), manual_enabled=manual, enabled=schedule,
        clock=clock, qualified_scope=s.qualification if qualified else None, transport_factory=s.factory,
    ) as job:
        yield job


@contextmanager
def http(job):
    with admin_dashboard.make_server(port=0, periodic_run_once=job) as app:
        thread = threading.Thread(target=app.serve_forever, kwargs={"poll_interval": .01})
        thread.start()
        try:
            yield app.server_port
        finally:
            app.shutdown()
            thread.join(5)
            assert not thread.is_alive()


def post(port, rid=RID, *, body=None, token=None, origin=None):
    return _request(port, "POST", BASE + "/runs", json.dumps({"request_id": rid}) if body is None else body,
                    {"Origin": origin or f"http://127.0.0.1:{port}", "Content-Type": "application/json",
                     "X-Obsidian-CSRF": token or _session(port)})


def replay(port, receipt):
    code, data = post(port, receipt["request_id"])
    assert code == 200 and json.loads(data) == {"decision": "replayed", "receipt": receipt}
    code, data = _request(port, "GET", BASE + "/requests/" + receipt["request_id"])
    assert code == 200 and json.loads(data) == receipt


def drain(job):
    job._worker.join(10)
    assert not job._worker.is_alive()


def _restart(state, address, qualification, expected):
    from periodic_dav_fixture import _ServerState
    s = _ServerState()
    s._address, s.qualification = address, qualification
    with periodic(SetupStore(state), s, clock=lambda: FEB29 + timedelta(minutes=1)) as job, http(job) as port:
        assert job._today().isoformat() == "2024-03-01"
        replay(port, expected)
        assert job._worker is None


def spawn(target, args, expected_exit):
    with closing(multiprocessing.get_context("spawn").Process(target=target, args=args)) as child:
        child.start()
        child.join(20)
        if child.is_alive():
            child.terminate()
            child.join()
            pytest.fail("test worker did not reach exit boundary")
        assert child.exitcode == expected_exit


def test_pair_once_even_after_deletion_and_next_month_restart(setup):
    store, s = setup
    targets = (DAILY, MONTHLY)
    paths = [target_path(t) for t in targets]
    expected = {target_path(t): rendered(s, t) for t in targets}
    at_monthly, release = threading.Event(), threading.Event()
    tags = []

    def before_create(server, method, path):
        if method == "PUT":
            parent = path.rpartition("/")[0]
            tags.append(f"<{ORIGIN}{PREFIX}{quote(parent, safe='/')}/> ([{server.etag(parent)}])")
            if path == paths[1]:
                at_monthly.set()
                assert release.wait(10)

    s.before_create = before_create
    deltas = {}
    with periodic(store, s) as job, http(job) as port:
        try:
            code, data = post(port)
            assert code == 202 and json.loads(data) == {"decision": "accepted", "receipt": QUEUED}
            assert at_monthly.wait(5)
            assert s.contents[paths[0]] == expected[paths[0]] and paths[1] not in s.contents
            before = len(s.calls)
            replay(port, {**QUEUED, "status": "running", "reason": "checking"})
            assert post(port, "5" * 32)[0] == 409
            deltas["during_monthly"] = len(s.calls) - before
        finally:
            release.set()
        drain(job)
        assert [p for p,_ in puts(s)] == paths and all(h["If-None-Match"] == "*" for _,h in puts(s))
        assert [h["If"] for _,h in puts(s)] == tags
        for path in paths:
            assert s.contents[path] == expected[path]
            i = next(i for i,(m,p,h) in enumerate(s.calls) if m == "PUT" and p == path)
            assert any(m == "GET" and p == path and h.get("If-Match") == s.etag(path) for m,p,h in s.calls[i+1:])
        observed = job.lookup_manual(RID)
        assert observed == {**QUEUED, "status": "confirmed", "reason": "current_pair_checked",
                            "daily": "created_verified", "monthly": "created_verified"}
        for path in paths:
            del s.contents[path], s.nc.nodes[path]
        before = len(s.calls)
        replay(port, observed)
        deltas["after_delete"] = len(s.calls) - before
    before = len(s.calls)
    spawn(_restart, (store.state, s._address, s.qualification, observed), 0)
    deltas["next_month_restart"] = len(s.calls) - before
    assert not any(deltas.values()) and not any(p in s.nc.nodes for p in paths) and len(puts(s)) == 2
    print(json.dumps({"periodic_dav_methods": Counter(m for m,_,_ in s.calls), "additional_dav_calls": deltas}))


def test_served_periodic_panel_after_lost_response(setup):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node unavailable for the served-panel test")
    store, s = setup
    with periodic(store, s) as job, http(job) as port:
        saved = _panel(node, port, "loss", feature="periodic")
        drain(job)
        assert [p for p,_ in puts(s)] == [target_path(DAILY), target_path(MONTHLY)]
        before = len(s.calls)
        del s.contents[target_path(DAILY)], s.nc.nodes[target_path(DAILY)]
        s.file(target_path(MONTHLY), b"user text")
        bound = _panel(node, port, "lookup", saved, feature="periodic")
        assert json.loads(bound) == {**json.loads(saved), "date_jst": "2024-02-29"}
        assert _panel(node, port, "submit-again", feature="periodic") == bound
        assert len(s.calls) == before and target_path(DAILY) not in s.nc.nodes and s.contents[target_path(MONTHLY)] == b"user text"


def test_post_accepts_only_id_and_needs_fresh_csrf(setup):
    store, s = setup
    with periodic(store, s) as job, http(job) as port:
        for bad in ({}, {"request_id": "A"*32}, {"request_id": None}, {"request_id": RID, "date_jst": "2024-03-01"},
                    {"request_id": RID, "role": "daily"}, {"request_id": RID, "path": "02-Task"}):
            assert post(port, body=json.dumps(bad))[0] == 400
        token = _session(port)
        assert post(port, token=token, origin="http://localhost:1")[0] == 403
        assert post(port, token=token, body='{"request_id":"'+RID+'","request_id":"'+RID+'"}')[0] == 400
        assert post(port, token=token)[0] == 403 and not s.calls and not job._worker


def test_schedule_only_instance_has_no_manual_route(setup):
    store, s = setup
    with periodic(store, s, schedule=True, manual=False) as job, http(job) as port:
        assert post(port)[0] == 405 and _request(port, "GET", BASE + "/requests/" + RID)[0] == 404
        assert b'id="periodic-run"' not in _request(port, "GET", "/")[1]
        assert _request(port, "GET", "/static/periodic-run-once.js")[0] == 404 and not s.calls


def test_day_changes_after_daily_does_not_finish_stale_month_or_undo_daily(setup):
    store, s = setup
    clock = [FEB29]
    def midnight(*_):
        clock[0] += timedelta(minutes=1)
    s.on_put = midnight
    with periodic(store, s, clock=lambda: clock[0]) as job:
        assert job.submit_manual(RID)[0] == "accepted"
        drain(job)
        result = job.lookup_manual(RID)
        assert result == {**QUEUED, "status": "incomplete", "reason": "date_changed",
                          "daily": "created_verified", "monthly": "not_attempted"}
        before = len(s.calls)
        assert job.submit_manual(RID) == ("replayed", result) and len(s.calls) == before
        assert [p for p,_ in puts(s)] == [target_path(DAILY)]


def test_no_write_qualification_never_mutates_and_does_not_infer_missing_effects(setup):
    store, s = setup
    with periodic(store, s, qualified=False) as job:
        assert job.submit_manual(RID)[0] == "accepted"
        drain(job)
        assert job.lookup_manual(RID) == {**QUEUED, "status": "incomplete", "reason": "provider_create_unqualified",
                                          "daily": "blocked", "monthly": "blocked"}
        assert {m for m,_,_ in s.calls} == {"GET", "PROPFIND"}


def _crash(state, address, qualification, stage):
    from obsidian_automation import periodic_note_create, periodic_note_job
    from periodic_dav_fixture import _ServerState
    s = _ServerState()
    s._address, s.qualification = address, qualification
    readback = periodic_note_create._readback
    ensure = periodic_note_job.ensure_periodic_note

    def after_put(vault, *args):
        if vault.target.role == stage:
            os._exit(74)
        return readback(vault, *args)

    def between(store, fence, target, **kwargs):
        if stage == "between" and target.role == "monthly":
            os._exit(74)
        return ensure(store, fence, target, **kwargs)

    periodic_note_create._readback = after_put
    periodic_note_job.ensure_periodic_note = between
    with periodic(SetupStore(state), s) as job:
        job.submit_manual(RID)
        job._worker.join()


@pytest.mark.parametrize("stage", ["daily","between","monthly"])
def test_crash_does_not_retransmit_or_finish_only_the_remaining_role(setup, stage):
    store, s = setup
    spawn(_crash, (store.state, s._address, s.qualification, stage), 74)
    assert [p for p,_ in puts(s)] == [target_path(DAILY)] + ([target_path(MONTHLY)] if stage == "monthly" else [])
    for target in (DAILY, MONTHLY):
        assert bool(PendingCreates(store.state).get(target)) == (target.role == stage)
    before = len(s.calls)
    with periodic(SetupStore(store.state), s) as job, http(job) as port:
        replay(port, {**QUEUED, "status": "interrupted", "reason": "interrupted"})
        assert job._worker is None and len(s.calls) == before
