"""Explicit preview-only button → loopback HTTP → read-only isolated DAV."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading

import pytest

from obsidian_automation import admin_dashboard, snapshot_app
from obsidian_automation.periodic_note_job import PeriodicNotesJob
from obsidian_automation.periodic_preview import PeriodicPreview
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.vault_root_activation import DashboardJobFence
from test_periodic_job_dav import FEB29, tick_and_drain
from test_periodic_note_create import DAILY, setup, target_path
from test_periodic_preview import assert_blocked, preview_args
from test_recurring_run_once_http import _request, _session


ROUTE = "/api/v1/periodic/previews"


@contextmanager
def serving(app):
    thread = threading.Thread(target=app.serve_forever, kwargs={"poll_interval": .01})
    thread.start()
    try:
        yield app.server_port
    finally:
        app.shutdown()
        thread.join(5)
        assert not thread.is_alive()


def post(port, *, body=b"{}", path=ROUTE, token=None, origin=None):
    return _request(port, "POST", path, body, {
        "Origin":origin or f"http://127.0.0.1:{port}", "Content-Type":"application/json",
        "X-Obsidian-CSRF": token if token is not None else _session(port)})


def test_real_app_serves_only_stand_alone_preview_no_note_jobs_or_request_records(setup, monkeypatch):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable for served-button test")
    store, s = setup
    original_server = snapshot_app.make_server
    monkeypatch.setattr(snapshot_app, "PeriodicPreview", lambda st,fence: PeriodicPreview(st, fence, **preview_args(s)))

    def server(**kw):
        app = original_server(**kw)
        loop = app.serve_forever

        def run_ui(**_):
            app.serve_forever = loop
            with serving(app) as port:
                assert app.periodic_run_once is app.recurring_run_once is app.subscription_run_once is None
                assert not any(isinstance(h.__self__, PeriodicNotesJob) for h in app.snapshot_job._tick_hooks)
                assert not s.calls
                for method in ("HEAD","GET"):
                    assert _request(port, method, ROUTE)[0] == 404  # no implicit DAV contact
                assert post(port, path="/api/v1/periodic/runs")[0] == 405 and not s.calls
                result = subprocess.run([node, str(Path(__file__).with_name("periodic_preview_wire.cjs")), str(port)],
                                        capture_output=True, text=True, timeout=20)
                assert result.returncode == 0, result.stderr
                assert {m for m,p,h in s.calls} == {"PROPFIND","GET"}
                with app.snapshot_job._lock:
                    assert not app.snapshot_job.db.execute("SELECT name FROM sqlite_master WHERE name IN "
                        "('periodic_note_runs','periodic_note_requests','periodic_note_manual_binding',"
                        "'periodic_note_schedule_binding')").fetchall()
                    assert not app.snapshot_job.db.execute("SELECT 1 FROM runs").fetchall()
                assert not (store.state / "periodic-create.sqlite3").exists()

        app.serve_forever = run_ui
        return app

    monkeypatch.setattr(snapshot_app, "make_server", server)
    monkeypatch.setattr(sys, "argv", ["snapshot-app","--state",str(store.state),"--port","0","--periodic-dry-run"])
    assert snapshot_app.main() == 0


def test_preview_does_not_wait_for_or_join_another_observation(setup):
    store, s = setup
    entered, release = threading.Event(), threading.Event()
    def hold(*_):
        entered.set()
        assert release.wait(8)
    s.on_get = hold
    with closing(SnapshotJob(store.state, None)) as owner:
        service = PeriodicPreview(store, DashboardJobFence(store, snapshot_job=owner), **preview_args(s))
        with admin_dashboard.make_server(port=0, periodic_preview=service) as app, serving(app) as port, ThreadPoolExecutor(1) as pool:
            first = pool.submit(post, port)
            try:
                assert entered.wait(4)
                before = len(s.calls)
                code, data = post(port)
                assert code == 200
                assert_blocked(json.loads(data),"jobs_busy")
                assert len(s.calls) == before
            finally:
                release.set()
            code, data = first.result(timeout=10)
            assert code == 200 and json.loads(data)["status"] == "preview_ready"
    assert all(m in ("PROPFIND","GET") for m,p,h in s.calls)


def test_no_client_targets_csrf_replay_alias_or_implicit_effect(setup):
    store, s = setup
    with closing(SnapshotJob(store.state, None)) as owner:
        service = PeriodicPreview(store, DashboardJobFence(store, snapshot_job=owner), **preview_args(s))
        with admin_dashboard.make_server(port=0, periodic_preview=service) as app, serving(app) as port:
            for obj in ({"date_jst":"2040-02-29"},{"path":"private/path"},{"mode":"on"},
                        {"qualified_scope":True}, {"request_id":"a"*32}, [], None):
                assert post(port, body=json.dumps(obj))[0] == 400
            for alias in (ROUTE+"?today=other", "/"+ROUTE, ROUTE+"/"):
                assert post(port, path=alias)[0] == 405
            token = _session(port)
            assert post(port, origin="http://localhost:1", token=token)[0] == 403
            assert post(port, body=b"{", token=token)[0] == 400
            assert post(port, token=token)[0] == 403 and not s.calls
        with admin_dashboard.make_server(port=0) as app, serving(app) as port:
            assert post(port)[0] == 405 and _request(port,"GET","/static/periodic-preview.js")[0] == 404
            assert b'id="periodic-preview-run"' not in _request(port,"GET","/")[1] and not s.calls


def test_not_mountable_on_legacy_config(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["snapshot-app","--config","not-opened","--periodic-dry-run"])
    with pytest.raises(SystemExit) as e:
        snapshot_app.main()
    assert e.value.code == 2


def test_preview_of_deleted_daily_does_not_change_existing_manual_or_scheduled_success(setup):
    store, s = setup
    with closing(SnapshotJob(store.state, None)) as owner:
        fence = DashboardJobFence(store, snapshot_job=owner)
        with PeriodicNotesJob(store, owner, fence, enabled=True, manual_enabled=True, clock=lambda:FEB29,
                              qualified_scope=s.qualification, transport_factory=s.factory) as job:
            assert tick_and_drain(job)
            rid = "f"*32
            job.submit_manual(rid)
            job._worker.join(10)
            assert not job._worker.is_alive()
            history, manual, changes = job.status(), job.lookup_manual(rid), owner.db.total_changes
            assert history["last_confirmed"]["daily"] == "created_verified" and manual["daily"] == "preserved"
            db = store.state / "periodic-create.sqlite3"
            journal = db.read_bytes()
            del s.contents[target_path(DAILY)], s.nc.nodes[target_path(DAILY)]
            check = PeriodicPreview(store, fence, **preview_args(s))
            before = len(s.calls)
            with admin_dashboard.make_server(port=0, periodic_preview=check, periodic_run_once=job) as app, serving(app) as port:
                code, result = post(port)
                assert code == 200 and json.loads(result)["daily"]["action"] == "create_if_absent"
            assert owner.db.total_changes == changes and job.status() == history and job.lookup_manual(rid) == manual
            assert db.read_bytes() == journal and target_path(DAILY) not in s.contents
            assert {m for m,p,h in s.calls[before:]} == {"PROPFIND","GET"}
