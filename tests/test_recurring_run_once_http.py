"""Loopback HTTP contract for durable manual recurring-task runs."""
from collections import Counter
from contextlib import closing, contextmanager
from datetime import timedelta
import http.client
import json
import multiprocessing
from pathlib import Path
import shutil
import subprocess
import threading
from urllib.parse import quote

import pytest

from obsidian_automation import admin_dashboard
from obsidian_automation.recurring_job import RecurringJob
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.snapshot_setup import SetupStore
from obsidian_automation.vault_root_activation import DashboardJobFence
from test_303_v1b2_dav_verifier import ORIGIN, PREFIX
from test_periodic_note_create import setup
from test_recurring_inventory import fixture, year_month
from test_recurring_job_runtime import NOW, options
from test_recurring_task_create import DESTINATION


def _request(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def _session(port):
    status, body = _request(port, "GET", "/api/v1/operation-session")
    assert status == 200
    return json.loads(body)["csrf_token"]


def _post(port, request_id, *, token=None, body=None, origin=None):
    return _request(port, "POST", "/api/v1/recurring/runs",
                    json.dumps({"request_id": request_id}) if body is None else body,
                    {"Origin": origin or f"http://127.0.0.1:{port}",
                     "Content-Type": "application/json",
                     "X-Obsidian-CSRF": token or _session(port)})


@contextmanager
def _server(store, s, *, now=NOW, manual=True):
    with closing(SnapshotJob(store.state, None)) as owner, RecurringJob(
        store, owner, DashboardJobFence(store, snapshot_job=owner),
        manual_enabled=manual, clock=lambda: now, **options(s)
    ) as job, admin_dashboard.make_server(port=0, recurring_run_once=job) as app:
        thread = threading.Thread(target=app.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield job, app.server_port
        finally:
            app.shutdown()
            thread.join(5)
            assert not thread.is_alive()


def _replay(port, rid):
    status, data = _post(port, rid)
    assert status == 200
    observation = json.loads(data)
    assert observation["decision"] == "replayed"
    receipt = observation["receipt"]
    status, body = _request(port, "GET", f"/api/v1/recurring/requests/{rid}")
    assert status == 200 and json.loads(body) == receipt
    return receipt


def _panel(node, port, *args, feature="recurring"):
    script = Path(__file__).with_name("note_run_once_wire.cjs")
    result = subprocess.run([node, str(script), feature, str(port), *args], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _replay_in_restarted_process(state, address, qualification, rid, expected, node):
    from periodic_dav_fixture import _ServerState
    s = _ServerState()
    s._address, s.qualification = address, qualification
    # Same app state and remote DAV, new interpreter, flock and calendar day.
    with _server(SetupStore(state), s, now=NOW + timedelta(days=1)) as (job, port):
        assert job._today().isoformat() == "2024-03-01"
        if node:
            # The same served click handler in a clean tab (explicit same-ID POST).
            assert json.loads(_panel(node, port, "submit-again")) == {"request_id": rid, "date_jst": expected["date_jst"]}
        assert _replay(port, rid) == expected
        assert job._worker is None


def _restart_and_replay(store, s, receipt, node=None):
    with closing(multiprocessing.get_context("spawn").Process(
        target=_replay_in_restarted_process,
        args=(store.state, s._address, s.qualification, receipt["request_id"], receipt, node)
    )) as child:
        child.start()
        child.join(30)
        if child.is_alive():
            child.terminate()
            child.join()
            pytest.fail("restarted server did not return the receipt")
        assert child.exitcode == 0


def test_http_run_once_is_durable_replay_and_never_repeats_dav(fixture):
    store, s = fixture
    year_month(s)
    at_put, release = threading.Event(), threading.Event()

    def hold_put(state, method, path):
        assert (method, path) == ("PUT", DESTINATION) and path not in state.contents
        at_put.set()
        assert release.wait(10)

    s.before_create = hold_put
    parent = DESTINATION.rpartition("/")[0]
    guard = f"<{ORIGIN}{PREFIX}{quote(parent, safe='/')}/> ([{s.etag(parent)}])"
    rid = "a" * 32
    queued = dict(request_id=rid, date_jst="2024-02-29", status="queued", reason="accepted",
                  planned=None, preserved=None, created=None, reconciled=None)
    deltas = {}
    with _server(store, s) as (job, port):
        try:
            status, body = _post(port, rid)
            assert status == 202 and json.loads(body) == {"decision": "accepted", "receipt": queued}
            assert at_put.wait(5)
            before = len(s.calls)
            assert _replay(port, rid) == {**queued, "status": "running", "reason": "checking"}
            code, data = _post(port, "b" * 32)
            assert code == 409 and json.loads(data) == {"error": "jobs_busy"}
            assert _request(port, "GET", "/api/v1/recurring/requests/" + "b" * 32)[0] == 404
            deltas["in_flight"] = len(s.calls) - before
        finally:
            release.set()
        job._worker.join(10)
        assert not job._worker.is_alive()
        status, body = _request(port, "GET", f"/api/v1/recurring/requests/{rid}")
        receipt = json.loads(body)
        assert status == 200 and receipt == {
            **queued, "status": "complete", "reason": "current_occurrences_checked",
            "planned": 1, "preserved": 0, "created": 1, "reconciled": 0,
        }
        # Count *all* mutations, not just a canonical URL. Readback must follow the PUT.
        (i, method, path, headers), = [(i,m,p,h) for i,(m,p,h) in enumerate(s.calls) if m not in ("GET", "PROPFIND")]
        assert (method, path, headers["If-None-Match"], headers["If"]) == ("PUT", DESTINATION, "*", guard)
        assert any(m == "GET" and p == path and h.get("If-Match") == s.etag(path) for m,p,h in s.calls[i+1:])
        assert b"type: task\n" in s.contents[path]

        edited = b"---\ntype: task\nstatus: done\n---\nHuman edit; do not recreate.\n"
        s.file(DESTINATION, edited)
        before = len(s.calls)
        assert _replay(port, rid) == receipt and s.contents[DESTINATION] == edited
        deltas["after_edit"] = len(s.calls) - before
        # Without receipt idempotency a fresh same-day plan could create the deleted file again.
        del s.contents[DESTINATION], s.nc.nodes[DESTINATION]
        before = len(s.calls)
        assert _replay(port, rid) == receipt and DESTINATION not in s.nc.nodes
        deltas["after_delete"] = len(s.calls) - before

    before = len(s.calls)
    _restart_and_replay(store, s, receipt)
    deltas["after_restart"] = len(s.calls) - before
    totals = Counter(m for m, _, _ in s.calls)
    assert not any(deltas.values()) and totals["PUT"] == 1 and DESTINATION not in s.nc.nodes
    print(json.dumps({"dav_methods": totals, "additional_dav_calls": deltas, "date_jst": receipt["date_jst"]}))


def test_run_once_http_strict_payload_origin_and_csrf(fixture):
    store, s = fixture
    rid = "c" * 32
    with _server(store, s) as (job, port):
        for payload in (
            {"request_id": rid, "date_jst": "2024-02-29"},
            {"request_id": rid, "uid": "rct_a"},
            {"request_id": rid, "path": "02-Task"},
            {"request_id": rid, "extra": True},
            {"request_id": rid.upper()},
            {"request_id": rid + "\n"},
            {"request_id": 1234},
            {"request_id": rid, "qualified_scope": True},
        ):
            assert _post(port, rid, body=json.dumps(payload))[0] == 400
        assert _post(port, rid, body='{"request_id":"' + rid +
                     '","request_id":"' + rid + '"}')[0] == 400
        token = _session(port)
        assert _post(port, rid, token=token, origin="http://localhost:1")[0] == 403
        assert _post(port, rid, token="not-the-token")[0] == 403
        assert job.lookup_manual(rid) is None and not s.calls
        assert _post(port, rid, token=token)[0] == 202
        # A one-time operation-session token cannot authorize another request.
        assert _post(port, "d" * 32, token=token)[0] == 403
        job._worker.join(10)
        assert not job._worker.is_alive()


def test_manual_run_once_disabled_is_not_routable(fixture):
    store, s = fixture
    with _server(store, s, manual=False) as (_, port):
        rid = "e" * 32
        assert _post(port, rid)[0] == 405
        assert _request(port, "GET", f"/api/v1/recurring/requests/{rid}")[0] == 404
        assert not s.calls


def test_served_run_once_panel_uses_loopback_receipts_and_replay(fixture):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node unavailable for the served-panel wire test")
    store, s = fixture
    year_month(s)
    at_put, release = threading.Event(), threading.Event()

    def hold_put(_, method, path):
        assert (method, path) == ("PUT", DESTINATION)
        at_put.set()
        assert release.wait(10)

    s.before_create = hold_put
    with _server(store, s) as (job, port):
        try:
            saved = _panel(node, port, "loss")
            assert at_put.wait(5)
            before = len(s.calls)
            bound = _panel(node, port, "in-flight")
            assert json.loads(bound) == {**json.loads(saved), "date_jst": "2024-02-29"}
            assert len(s.calls) == before
        finally:
            release.set()
        job._worker.join(10)
        assert not job._worker.is_alive()
        receipt = job.lookup_manual(json.loads(saved)["request_id"])
        assert (receipt["date_jst"], receipt["status"], receipt["created"]) == ("2024-02-29", "complete", 1)
        assert [p for m,p,_ in s.calls if m == "PUT"] == [DESTINATION]
        del s.contents[DESTINATION], s.nc.nodes[DESTINATION]
        before = len(s.calls)
        assert _panel(node, port, "lookup", saved) == bound
        assert _panel(node, port, "submit-again") == bound
        assert len(s.calls) == before
    _restart_and_replay(store, s, receipt, node=node)
    assert len(s.calls) == before and DESTINATION not in s.nc.nodes
    assert [p for m,p,_ in s.calls if m == "PUT"] == [DESTINATION]
