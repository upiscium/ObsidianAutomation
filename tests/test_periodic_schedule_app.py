"""Actual fresh-app hook and served settings script against an isolated Unix DAV."""
from collections import Counter
from contextlib import closing
from datetime import timedelta
import json
from pathlib import Path
from queue import Queue
import shutil
import subprocess
import sys
import threading

import pytest

from obsidian_automation import snapshot_app
from obsidian_automation.periodic_note_job import PeriodicNotesJob
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.vault_root_activation import DashboardJobFence
from test_303_v1b2_dav_verifier import VERIFIED
from test_periodic_job_dav import FEB29, tick_and_drain
from test_periodic_note_create import DAILY, MONTHLY, rendered, setup, target_path
from test_periodic_preview import preview_args
from test_periodic_preview_http import post, serving
from test_periodic_schedule_binding import setting, start
from test_recurring_run_once_http import _request

ROUTE = "/api/v1/periodic/settings"


def test_served_settings_cycle_on_shared_timer(setup, monkeypatch):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node required to drive the served panel")
    store, s = setup
    clock = [FEB29]
    wake, dispatched = threading.Event(), Queue()
    made = snapshot_app.make_server
    measurements = {}

    class GatedJob(PeriodicNotesJob):
        # Keep the real app timer/lock/worker. Release one timer wake at a time
        # so we can measure saving a mode separately from the subsequent DAV.
        def tick(self):
            if not wake.is_set():
                return False
            wake.clear()
            result = super().tick()
            dispatched.put(result)
            return result

    monkeypatch.setattr(snapshot_app, "PeriodicNotesJob", lambda *args, **kw: GatedJob(
        *args, **kw, clock=lambda: clock[0], qualified_scope=s.qualification, transport_factory=s.factory,
        proof=VERIFIED, preview_factory=preview_args(s)["read_factory"]))

    def server(**kwargs):
        app = made(**kwargs)
        loop = app.serve_forever

        def run(**_):
            app.serve_forever = loop
            with serving(app) as port:
                owner = app.snapshot_job
                jobs = [h.__self__ for h in owner._tick_hooks if isinstance(h.__self__, GatedJob)]
                assert len(jobs) == 1 and jobs[0].schedule is app.periodic_settings
                job = jobs[0]
                assert app.periodic_preview is app.periodic_run_once is app.recurring_run_once is app.subscription_run_once is None
                assert len(owner._tick_hooks) == 5

                def panel(action, *args):
                    before = len(s.calls)
                    command = [node, str(Path(__file__).with_name("note_settings_wire.cjs")), "periodic", str(port), action, *args]
                    proc = subprocess.run(command, capture_output=True, text=True, timeout=15)
                    assert proc.returncode == 0, proc.stderr
                    assert len(s.calls) == before  # including fetching HTML/asset/session + confirming a lost response
                    return json.loads(proc.stdout)

                def tick(expected):
                    wake.set()
                    assert dispatched.get(timeout=8) is expected
                    if expected:
                        job._worker.join(10)
                        assert not job._worker.is_alive()

                first = panel("read")["view"]
                assert first["mode"] == first["effective_mode"] == "off"
                assert first["next_due_at"] is first["last_attempted"] is first["last_verified"] is None
                tick(False)
                assert not s.calls
                active = panel("lose-dry-run", "07:05", "1800")["view"]  # save committed, response lost
                assert active["mode"] == active["effective_mode"] == "dry_run"
                assert active["next_due_at"] == FEB29.isoformat() and active["last_attempted"] is None
                tick(True)
                preview = panel("read")
                assert preview["view"]["next_due_at"] == "2024-02-29T15:05:00+00:00"  # 00:05 JST March 1
                assert preview["view"]["last_verified"] is None and "作成候補 2 件" in preview["history"]
                measurements["dry_missing"] = Counter(m for m, _, _ in s.calls)
                assert set(measurements["dry_missing"]) == {"PROPFIND", "GET"}
                journal = store.state / "periodic-create.sqlite3"
                assert not journal.exists()
                before = len(s.calls)
                noop = panel("dry_run")["view"]
                assert noop["revision"] == active["revision"] and noop["next_due_at"] == preview["view"]["next_due_at"]
                tick(False)
                assert len(s.calls) == before
                assert panel("on")["view"]["last_verified"] is None
                tick(True)
                real_calls = s.calls[before:]
                measurements["on_missing"] = Counter(m for m, _, _ in real_calls)
                confirmed = panel("read")["view"]["last_verified"]
                assert confirmed["mode"] == "on" and confirmed["daily"] == confirmed["monthly"] == "created_verified"
                for t in (DAILY, MONTHLY):
                    path = target_path(t)
                    assert s.contents[path] == rendered(s, t)
                    guards = [h for m,p,h in real_calls if m == "PUT" and p == path]
                    assert len(guards) == 1 and guards[0]["If-None-Match"] == "*" and "If" in guards[0]
                    assert any(m == "GET" and p == path and "If-Match" in h for m,p,h in real_calls)

                edited = b"my monthly, keep it"
                s.file(target_path(MONTHLY), edited)
                del s.contents[target_path(DAILY)], s.nc.nodes[target_path(DAILY)]
                before, intents = len(s.calls), journal.read_bytes()
                assert panel("dry_run")["view"]["last_verified"] == confirmed
                tick(True)
                history = panel("read")
                attempt = history["view"]["last_attempted"]
                assert (attempt["status"], attempt["daily"], attempt["monthly"]) == ("preview_ready", "create_if_absent", "preserve")
                assert history["view"]["last_verified"] == confirmed and attempt["confirmed_at"] is None
                assert "作成候補 1 件" in history["history"] and "新規作成確認 2 件" in history["history"]
                measurements["dry_after_edit"] = Counter(m for m, _, _ in s.calls[before:])
                assert [p for m,p,_ in s.calls[before:] if m == "GET"] != [] and not any(
                    m not in ("GET","PROPFIND") or (m == "GET" and p == target_path(MONTHLY)) for m,p,_ in s.calls[before:])
                assert journal.read_bytes() == intents
                stopped = panel("off")["view"]
                assert stopped["effective_mode"] == "off" and stopped["next_due_at"] is None
                before = len(s.calls)
                clock[0] += timedelta(days=2)
                tick(False)
                assert panel("read")["view"]["last_attempted"] == attempt and s.contents[target_path(MONTHLY)] == edited
                assert len(s.calls) == before and target_path(DAILY) not in s.contents
                assert not owner.db.execute("SELECT 1 FROM runs").fetchall() and not owner.settings()["enabled"]
                assert not owner.db.execute("SELECT 1 FROM sqlite_master WHERE name='periodic_note_requests'").fetchone()
                assert owner.db.execute("SELECT mode,status FROM periodic_note_runs ORDER BY id").fetchall() == [
                    ("dry_run","preview_ready"), ("on","confirmed"), ("dry_run","preview_ready")]
                print(json.dumps(dict(measurements, settings_dav_calls=0, off_tick_dav_calls=0), sort_keys=True))

        app.serve_forever = run
        return app

    monkeypatch.setattr(snapshot_app, "make_server", server)
    monkeypatch.setattr(sys, "argv", ["snapshot-app","--state",str(store.state),"--port","0","--periodic-schedule-ui"])
    assert snapshot_app.main() == 0


@pytest.mark.parametrize("args", [
    ["--config","never-opened","--periodic-schedule-ui"], ["--state","/unused","--periodic-notes","--periodic-schedule-ui"],
])
def test_invalid_invocations_refused_before_any_setup(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["snapshot-app", *args])
    with pytest.raises(SystemExit) as error:
        snapshot_app.main()
    assert error.value.code == 2


def test_existing_state_without_flag_is_dormant_even_if_saved_on(setup):
    store, s = setup
    with closing(SnapshotJob(store.state, None)) as owner:
        with start(store, s, owner) as job:
            saved = job.schedule.save(setting(job.schedule.read(), "on"))
        with PeriodicNotesJob(store, owner, DashboardJobFence(store, snapshot_job=owner)) as plain:
            assert plain.schedule is None and not plain.tick() and not s.calls
        with start(store, s, owner) as back:
            assert back.schedule.read()["mode"] == "on" and back.schedule.read()["revision"] != saved["revision"]
            assert back.schedule.read()["last_attempted"] is None and not s.calls


def test_http_cannot_disable_inflight_put_or_launch_a_second_worker(setup):
    store, s = setup
    held, release = threading.Event(), threading.Event()

    def stop_before_put(_, path, body):
        if path == target_path(MONTHLY):
            held.set()
            assert release.wait(8)

    s.on_put = stop_before_put
    with closing(SnapshotJob(store.state, None)) as owner, PeriodicNotesJob(
        store, owner, DashboardJobFence(store, snapshot_job=owner), managed=True, manual_enabled=True,
        clock=lambda:FEB29, qualified_scope=s.qualification, transport_factory=s.factory, proof=VERIFIED
    ) as job, snapshot_app.make_server(port=0, periodic_settings=job.schedule, periodic_run_once=job) as app, serving(app) as port:
        on = job.schedule.save(setting(job.schedule.read(), "on"))
        assert job.tick()
        try:
            assert held.wait(5)
            count = len(s.calls)
            code, data = post(port, path=ROUTE, body=json.dumps(setting(on, "off")))
            assert code == 409 and json.loads(data) == {"error":"jobs_busy"}
            assert _request(port, "GET", ROUTE)[0] == 409
            assert post(port, path="/api/v1/periodic/runs", body=json.dumps({"request_id":"e"*32}))[0] == 409
            assert len(s.calls) == count
        finally:
            release.set()
            job._worker.join(10)
        assert job.schedule.read()["mode"] == "on" and job.schedule.read()["last_verified"]["monthly"] == "created_verified"
        assert json.loads(post(port, path=ROUTE, body=json.dumps(setting(on, "off")))[1])["mode"] == "off"
        assert [p for m,p,_ in s.calls if m == "PUT"] == [target_path(DAILY), target_path(MONTHLY)]
