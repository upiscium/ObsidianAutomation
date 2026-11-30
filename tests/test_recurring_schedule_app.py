"""Saved recurring settings → actual fresh Dashboard JS and shared scheduler → disposable DAV."""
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
from obsidian_automation.note_mode_settings import SettingsConflict
from obsidian_automation.recurring_job import RecurringJob
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.vault_root_activation import DashboardJobFence
from test_periodic_note_create import setup
from test_periodic_preview_http import post, serving
from test_periodic_schedule_binding import setting
from test_periodic_job_dav import tick_and_drain
from test_recurring_inventory import fixture, REG, year_month
from test_recurring_job_runtime import NOW, options
from test_recurring_pending import seed
from test_recurring_run_once_http import _request
from test_recurring_task_create import DESTINATION, SOURCE

ROUTE = "/api/v1/recurring/settings"


def test_both_settings_panels_one_timer_real_only_for_qualified_recurring_on(fixture, monkeypatch):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node needed for served JS")
    store, s = fixture
    year_month(s)
    gate, dispatched = threading.Event(), Queue()
    when = [NOW]
    class Gated(RecurringJob):
        def tick(self):
            if not gate.is_set():
                return False
            gate.clear()
            launched = super().tick()
            dispatched.put(launched)
            return launched
    monkeypatch.setattr(snapshot_app,"RecurringJob",lambda *a,**kw:Gated(*a,**kw,clock=lambda:when[0],**options(s)))
    made = snapshot_app.make_server

    def server(**kw):
        app = made(**kw)
        loop = app.serve_forever
        def inspect(**_):
            app.serve_forever = loop
            with serving(app) as port:
                owner = app.snapshot_job
                hooks = [h.__self__ for h in owner._tick_hooks if isinstance(h.__self__,Gated)]
                assert len(hooks) == 1 and hooks[0].schedule is app.recurring_settings and len(owner._tick_hooks) == 6
                job = hooks[0]
                assert app.recurring_run_once is app.periodic_preview is app.periodic_run_once is app.subscription_run_once is None
                periodic = app.periodic_settings.read()
                assert periodic["mode"] == "off"
                assert post(port, path=ROUTE, body=json.dumps(setting(periodic,"dry_run")))[0] == 409
                assert post(port,path="/api/v1/recurring/runs")[0] == 405 and not s.calls
                def panel(action):
                    n = len(s.calls)
                    proc = subprocess.run([node,str(Path(__file__).with_name("note_settings_wire.cjs")),"recurring",str(port),action],
                                          capture_output=True,text=True,timeout=15)
                    assert proc.returncode == 0, proc.stderr
                    assert len(s.calls) == n
                    return json.loads(proc.stdout)
                def tick(expected):
                    gate.set()
                    assert dispatched.get(timeout=8) is expected
                    if expected:
                        job._worker.join(10)
                        assert not job._worker.is_alive()
                def methods(n):
                    return Counter(m for m,_,_ in s.calls[n:])
                assert panel("read")["view"]["last_attempted"] is None
                tick(False)
                assert not s.calls
                dry = panel("lose-dry-run")["view"]
                assert dry["effective_mode"] == "dry_run" and dry["last_verified"] is None
                tick(True)
                n = len(s.calls)
                view = panel("read")
                trial = view["view"]["last_attempted"]
                assert trial["candidates"] == 1 and trial["existing"] == 0 and trial["created"] is trial["planned"] is None
                assert "作成候補 1 件" in view["history"] and not (store.state/"periodic-create.sqlite3").exists()
                measured = {"dry_missing": methods(0)}
                assert set(measured["dry_missing"]) == {"GET","PROPFIND"}
                panel("on")
                tick(True)
                measured["on_missing"] = methods(n)
                confirmed = panel("read")["view"]["last_verified"]
                assert (confirmed["status"],confirmed["created"],confirmed["planned"]) == ("complete",1,1)
                guards = [h for m,p,h in s.calls[n:] if m == "PUT" and p == DESTINATION]
                assert len(guards) == 1 and guards[0]["If-None-Match"] == "*" and "If" in guards[0]
                assert [p for m,p,h in s.calls[n:] if m == "GET" and p == DESTINATION and h.get("If-Match")] == [DESTINATION]
                orig = s.contents[DESTINATION]
                edited = orig+b"\nhuman edit\n"
                s.file(DESTINATION,edited)
                n = len(s.calls)
                panel("dry_run"); tick(True)
                kept = panel("read")["view"]
                assert kept["last_attempted"]["existing"] == 1 and kept["last_attempted"]["candidates"] == 0
                assert kept["last_verified"] == confirmed and s.contents[DESTINATION] == edited
                measured["dry_edited"] = methods(n)
                del s.contents[DESTINATION], s.nc.nodes[DESTINATION]
                when[0] += timedelta(minutes=1)  # edit only cadence: wait for the next wall slot
                same = job.schedule.save({**setting(kept,"dry_run"), "anchor_local_time":"23:59","interval_seconds":60})
                assert same["next_due_at"] == "2024-02-29T15:00:00+00:00"
                n = len(s.calls); tick(False); assert len(s.calls) == n
                when[0] += timedelta(minutes=1)  # JST Mar 1, UTC still Feb 29
                tick(True)
                missing = panel("read")["view"]
                assert missing["last_attempted"]["date_jst"] == "2024-03-01" and missing["last_attempted"]["candidates"] == 1
                assert missing["last_verified"] == confirmed
                measured["dry_next_day"] = methods(n)
                assert not any(m not in ("GET","PROPFIND") for label in ("dry_edited","dry_next_day") for m in measured[label])
                assert panel("off")["view"]["effective_mode"] == "off"
                n = len(s.calls); tick(False); assert len(s.calls) == n
                assert app.periodic_settings.read() == periodic and not owner.db.execute("SELECT 1 FROM periodic_note_runs").fetchone()
                assert not owner.db.execute("SELECT 1 FROM sqlite_master WHERE name='recurring_requests'").fetchone()
                assert [p for m,p,_ in s.calls if m == "PUT"] == [DESTINATION] and DESTINATION not in s.contents
                print(json.dumps(dict(measured,settings_dav_calls=0,off_tick_dav_calls=0),sort_keys=True))
        app.serve_forever=inspect
        return app
    monkeypatch.setattr(snapshot_app,"make_server",server)
    monkeypatch.setattr(sys,"argv",["snapshot-app","--state",str(store.state),"--port","0","--recurring-schedule-ui","--periodic-schedule-ui"])
    assert snapshot_app.main() == 0


def test_pending_from_another_date_cannot_become_a_current_batch_success(fixture):
    store, s = fixture
    journal, [target] = seed(fixture, 1)
    with closing(SnapshotJob(store.state,None)) as owner, RecurringJob(
        store,owner,DashboardJobFence(store,snapshot_job=owner),managed=True,clock=lambda:NOW+timedelta(days=1),**options(s)
    ) as job:
        view = job.schedule
        view.save(setting(view.read(),"dry_run"))
        private = (store.state/"periodic-create.sqlite3").read_bytes()
        assert tick_and_drain(job)
        assert view.read()["last_attempted"]["reason"] == "pending_recurring_intent" and view.read()["last_verified"] is None
        assert not s.calls and (store.state/"periodic-create.sqlite3").read_bytes() == private
        view.save(setting(view.read(),"on"))
        assert tick_and_drain(job)
        prior = view.read()["last_verified"]
        assert (prior["status"],prior["reason"],prior["planned"],prior["created"],prior["reconciled"]) == (
            "recovery_only","pending_intents_reconciled",None,0,1)
        assert not journal.get(target) and not any(m == "PUT" or p.startswith(REG) for m,p,_ in s.calls)
        view.save(setting(view.read(),"dry_run"))
        assert tick_and_drain(job) and view.read()["last_attempted"]["candidates"] == 1 and view.read()["last_verified"] == prior


@pytest.mark.parametrize("args", [["--config","not-read","--recurring-schedule-ui"],
                                  ["--state","/unused","--recurring-tasks","--recurring-schedule-ui"]])
def test_invalid_recurring_schedule_invocation_before_any_io(args,monkeypatch):
    monkeypatch.setattr(sys,"argv",["snapshot-app",*args])
    with pytest.raises(SystemExit) as exc:
        snapshot_app.main()
    assert exc.value.code == 2


def test_restart_cannot_transfer_periodic_authority_or_clear_stale_binding(fixture):
    from obsidian_automation.vault_bindings import BINDINGS_FILE
    store, s = fixture
    with closing(SnapshotJob(store.state,None)) as owner:
        def launch(**opts):
            return RecurringJob(store,owner,DashboardJobFence(store,snapshot_job=owner),clock=lambda:NOW,managed=True,
                                **{**options(s),**opts})
        with launch() as job:
            on = job.schedule.save(setting(job.schedule.read(),"on"))
            assert tick_and_drain(job)
            old = job.schedule.read()["last_verified"]
        before = len(s.calls)
        with launch(qualified_scope=s.qualification) as no:  # real Periodic qualification, not Recurring
            v = no.schedule.read()
            assert v["mode"] == "on" and v["effective_mode"] == "off" and v["last_verified"] == old
            with pytest.raises(SettingsConflict,match="provider_unqualified"):
                no.schedule.save(setting(v,"on"))
            with pytest.raises(SettingsConflict,match="stale_settings"):
                no.schedule.save(setting(on,"off"))
            assert not no.tick()
        (store.state/BINDINGS_FILE).unlink()
        with launch() as rebound:
            v = rebound.schedule.read()
            assert v["last_attempted"] is v["last_verified"] is None and v["source_state"] == "rearm_required"
            with pytest.raises(SettingsConflict,match="rearm_required"):
                rebound.schedule.save(setting(v,"dry_run"))
            off = rebound.schedule.save(setting(v,"off"))
            assert rebound.schedule.save(setting(off,"dry_run"))["mode"] == "dry_run" and len(s.calls) == before
