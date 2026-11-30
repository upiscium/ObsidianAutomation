"""Loopback HTTP contract for durable manual subscription runs."""
import http.client
import json
from pathlib import Path
import shutil
import subprocess
import threading
from urllib.parse import quote

import pytest

from obsidian_automation import admin_dashboard
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.subscription_job import SubscriptionJob
from obsidian_automation.subscription_plans import SubscriptionMonth
from obsidian_automation.vault_root_activation import DashboardJobFence
from test_303_v1b2_dav_verifier import ORIGIN, PREFIX
from test_periodic_note_create import VAULT, setup
from test_subscription_job_dav import NOW, options
from test_subscription_posting import MONTHLY, REG, SRC, definition, original, vault


def _request(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


@pytest.fixture
def server(vault):
    store, s = vault
    owner = SnapshotJob(store.state, None)
    fence = DashboardJobFence(store, snapshot_job=owner)
    job = SubscriptionJob(
        store, owner, fence, manual_enabled=True, enabled=False, clock=lambda: NOW,
        **options(s),
    )
    app = admin_dashboard.make_server(port=0, subscription_run_once=job)
    thread = threading.Thread(target=app.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        yield s, job, app.server_address[1]
    finally:
        app.shutdown()
        thread.join(5)
        app.server_close()
        job.close()
        owner.close()
        assert not thread.is_alive()


def _session(port):
    status, body = _request(port, "GET", "/api/v1/operation-session")
    assert status == 200
    return json.loads(body)["csrf_token"]


def _post(port, token, request_id, month="2025-02", *, body=None, origin=None):
    return _request(port, "POST", "/api/v1/subscriptions/runs",
                    body if body is not None else json.dumps({
                        "request_id": request_id, "target_month": month,
                    }), {
                        "Origin": origin or f"http://127.0.0.1:{port}",
                        "Content-Type": "application/json",
                        "X-Obsidian-CSRF": token,
                    })


def _run(port, request_id, month="2025-02"):
    status, body = _post(port, _session(port), request_id, month)
    assert status == 202
    return json.loads(body)


def test_manual_run_once_target_receipt_and_replay_is_dav_silent(server):
    s, job, port = server
    # Jan 31 in JST. Feb 28's clamped charge is not due in automatic mode.
    selected = VAULT + "/" + SubscriptionMonth("2025-02").path
    parent = selected.rpartition("/")[0]
    s.file(selected, original("2025-02"))
    s.nc.perms[selected] = "RGDNVW"
    key = b"[subscription_key:: svc@2025-02]"
    etag, tag = s.etag(selected), s.etag(parent)
    assert not job.tick()  # the manual flag does not start the schedule

    accepted = _run(port, "a" * 32)
    assert accepted["decision"] == "accepted"
    job._worker.join(10)
    assert not job._worker.is_alive()
    status, body = _request(port, "GET", "/api/v1/subscriptions/requests/" + "a" * 32)
    assert status == 200
    receipt = json.loads(body)
    assert receipt["request_id"] == "a" * 32
    assert receipt["target_month"] == "2025-02"
    assert (receipt["status"], receipt["posting"], receipt["verified_count"]) == ("confirmed", "posted_verified", 1)
    assert accepted["receipt"]["status"] == "queued" and accepted["receipt"]["verified_count"] == 0

    writes = [(m, p, h) for m, p, h in s.calls if m in ("PUT", "MKCOL", "DELETE")]
    (method, target, put_headers), = writes
    assert (method, target, put_headers["If-Match"]) == ("PUT", selected, etag)
    assert put_headers["If"] == f"<{ORIGIN}{PREFIX}{quote(parent, safe='/')}/> ([{tag}])"
    assert "手入力  ".encode() in s.contents[selected] and s.contents[selected].count(key) == 1
    assert b"[date:: 2025-02-28] [expense:: 120]" in s.contents[selected]
    assert s.contents[MONTHLY] == original()
    put_index = next(i for i, (m, p, _) in enumerate(s.calls) if m == "PUT" and p == selected)
    assert any(m == "GET" and p == selected and h["If-Match"] == s.etag(selected) for m, p, h in s.calls[put_index + 1:])

    before = list(s.calls)
    s.file(SRC, definition("svc", "999"))
    s.file(REG + "/new.md", definition("another", "20"))
    s.file(selected, original("2025-02") + b"Human correction; do not apply this request again.")
    replay_status, replay_body = _post(port, _session(port), "a" * 32)
    assert replay_status == 200
    assert json.loads(replay_body) == {"decision": "replayed", "receipt": receipt}
    assert s.calls == before
    assert _post(port, _session(port), "a" * 32, "2025-01")[0] == 409 and s.calls == before
    assert key not in s.contents[selected]


def test_run_once_strict_payload_and_origin_csrf(server):
    s, job, port = server
    rid = "b" * 32
    bad_payloads = (
        {"request_id": rid},
        {"request_id": rid, "target_month": "2024-13"},
        {"request_id": rid, "target_month": "2024-06", "x": 1},
        {"request_id": "B" * 32, "target_month": "2024-06"},
    )
    for data in bad_payloads:
        assert _post(port, _session(port), rid, body=json.dumps(data))[0] == 400
    duplicate = ('{"request_id":"' + rid + '","request_id":"' + rid +
                 '","target_month":"2024-06"}')
    assert _post(port, _session(port), rid, body=duplicate)[0] == 400
    token = _session(port)
    assert _post(port, token, rid, origin="http://localhost:1")[0] == 403
    assert _post(port, "not-the-token", rid)[0] == 403
    assert job.lookup_manual(rid) is None and not s.calls
    assert _post(port, token, rid)[0] == 202
    assert _post(port, token, "d" * 32)[0] == 403


def test_manual_refuses_missing_monthly_without_creating_or_falling_back(server):
    s, job, port = server
    rid = "5" * 32
    _run(port, rid, "2025-02")
    job._worker.join(10)
    receipt = json.loads(_request(port, "GET", "/api/v1/subscriptions/requests/" + rid)[1])
    assert (receipt["posting"], receipt["verified_count"], receipt["reason"]) == (
        "blocked", 0, "monthly_not_a_regular_file")
    assert not any(m in ("PUT","MKCOL","DELETE") for m, _, _ in s.calls)


def test_served_panel_handlers_through_http_to_isolated_dav(server):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node unavailable for the served-panel wire test")
    s, job, port = server
    selected = VAULT + "/" + SubscriptionMonth("2025-02").path
    s.file(selected, original("2025-02"))
    s.nc.perms[selected] = "RGDNVW"

    def panel(*args):
        result = subprocess.run([node, str(Path(__file__).with_name("subscription_run_once_wire.cjs")),
                                 str(port), *args], capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    saved = panel("loss")
    job._worker.join(10)
    assert not job._worker.is_alive()
    assert s.contents[selected].count(b"[subscription_key:: svc@2025-02]") == 1
    assert [p for m, p, _ in s.calls if m == "PUT"] == [selected]
    before = list(s.calls)
    edited = original("2025-02") + b"Do not reapply the old request"
    s.file(selected, edited)
    assert panel("lookup", saved) == saved  # same tab restored, explicit GET
    assert panel("submit-again") == saved   # explicit same-ID POST from another tab
    assert s.calls == before and s.contents[selected] == edited


def test_lost_admission_and_concurrent_replays_do_not_wait_for_or_repeat_put(server, monkeypatch):
    s, job, port = server
    rid = "c" * 32
    at_put, release = threading.Event(), threading.Event()

    def hold_put(*_):
        at_put.set()
        assert release.wait(10)

    s.before_update = hold_put
    respond = admin_dashboard.Handler._reply

    def drop_first(handler, code, *args, **kw):
        if handler.path == "/api/v1/subscriptions/runs" and code == 202:
            handler.close_connection = True
            return  # the request is committed but the client receives no receipt
        return respond(handler, code, *args, **kw)

    monkeypatch.setattr(admin_dashboard.Handler, "_reply", drop_first)
    try:
        with pytest.raises(http.client.RemoteDisconnected):
            _post(port, _session(port), rid, "2025-01")
        assert at_put.wait(5)
        calls = list(s.calls)
        # The real worker holds the Snapshot/connection fence inside put_monthly.
        # The same-ID POST and read-only GET still return the RUNNING receipt.
        code, data = _post(port, _session(port), rid, "2025-01")
        assert code == 200
        replay = json.loads(data)
        assert replay["decision"] == "replayed" and replay["receipt"]["status"] == "running"
        assert json.loads(_request(port, "GET", "/api/v1/subscriptions/requests/" + rid)[1]) == replay["receipt"]
        assert _post(port, _session(port), rid, "2024-12")[0] == 409
        code, body = _post(port, _session(port), "d" * 32, "2025-01")
        assert code == 409 and json.loads(body) == {"error": "jobs_busy"}
        assert s.calls == calls
    finally:
        release.set()
        if job._worker:
            job._worker.join(10)
    assert len([c for c in s.calls if c[0] == "PUT"]) == 1 and not job._worker.is_alive()
    done = json.loads(_request(port, "GET", "/api/v1/subscriptions/requests/" + rid)[1])
    assert done["posting"] == "posted_verified" and done["verified_count"] == 1
    assert _request(port, "GET", "/api/v1/subscriptions/requests/" + "d"*32)[0] == 404


def test_manual_disabled_exposes_no_run_controls(setup):
    store, s = setup
    owner = SnapshotJob(store.state, None)
    job = SubscriptionJob(store, owner, DashboardJobFence(store, snapshot_job=owner),
                          manual_enabled=False, enabled=False, clock=lambda: NOW,
                          **options(s))
    app = admin_dashboard.make_server(port=0, subscription_run_once=job)
    thread = threading.Thread(target=app.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        port = app.server_address[1]
        assert b'id="subscription-run"' not in _request(port, "GET", "/")[1]
        assert _request(port, "GET", "/static/subscription-run-once.js")[0] == 404
        assert _request(port, "GET", "/api/v1/subscriptions/requests/" + "c" * 32)[0] == 404
        assert _post(port, _session(port), "c" * 32)[0] == 405
    finally:
        app.shutdown()
        thread.join(5)
        app.server_close()
        job.close()
        owner.close()
        assert not thread.is_alive()
