"""Saved billing settings never turn a trial or an old receipt into instructions to append."""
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
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.subscription_job import SubscriptionJob
from obsidian_automation.subscription_journal import PendingPostings
from obsidian_automation.subscription_plans import SubscriptionMonth
from obsidian_automation.vault_root_activation import DashboardJobFence
from test_periodic_job_dav import tick_and_drain
from test_periodic_note_create import setup
from test_periodic_preview_http import post, serving
from test_periodic_schedule_binding import setting
from test_recurring_run_once_http import _request
from test_subscription_job_dav import NOW, options
from test_subscription_posting import KEY, MONTH, MONTHLY, PARENT, original, vault
from test_subscription_preview import args as preview_args

ROUTE = "/api/v1/subscriptions/settings"


def test_three_schedules_one_timer_only_billing_activated(vault, monkeypatch):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node needed to exercise the served setting form")
    store, s = vault
    del s.contents[MONTHLY], s.nc.nodes[MONTHLY], s.nc.nodes[PARENT]
    clock = [NOW - timedelta(hours=1)]
    gate, dispatched = threading.Event(), Queue()
    class Gated(SubscriptionJob):
        def tick(self):
            if not gate.is_set():
                return False
            gate.clear()
            accepted = super().tick()
            dispatched.put(accepted)
            return accepted
    opt = options(s)
    opt.update(preview_factory=preview_args(s)["read_factory"], quote_source=lambda _:pytest.fail("JPY requires no FX"))
    monkeypatch.setattr(snapshot_app,"SubscriptionJob", lambda *a,**kw:Gated(*a,**kw,clock=lambda:clock[0],**opt))
    make_server = snapshot_app.make_server
    def server(**kw):
        app = make_server(**kw)
        loop = app.serve_forever
        def inspect(**_):
            app.serve_forever = loop
            with serving(app) as port:
                owner = app.snapshot_job
                jobs = [h.__self__ for h in owner._tick_hooks if isinstance(h.__self__, Gated)]
                assert len(jobs) == 1 and jobs[0].schedule is app.subscription_settings and len(owner._tick_hooks) == 7
                job = jobs[0]
                assert app.subscription_run_once is app.recurring_run_once is app.periodic_run_once is app.periodic_preview is None
                other = [app.periodic_settings.read(),app.recurring_settings.read()]
                for v in other:
                    assert post(port,path=ROUTE,body=json.dumps(setting(v,"on")))[0] == 409
                    assert v["mode"] == "off"
                assert post(port,path="/api/v1/subscriptions/runs")[0] == 405
                def panel(action):
                    n = len(s.calls)
                    proc = subprocess.run([node,str(Path(__file__).with_name("note_settings_wire.cjs")),
                                           "subscription",str(port),action],capture_output=True,text=True,timeout=15)
                    assert proc.returncode == 0, proc.stderr
                    assert len(s.calls) == n
                    return json.loads(proc.stdout)
                def tick(expected):
                    gate.set()
                    assert dispatched.get(timeout=8) is expected
                    if expected:
                        job._worker.join(12)
                        assert not job._worker.is_alive()
                def methods(n):
                    return Counter(m for m,_,_ in s.calls[n:])
                assert panel("read")["view"]["last_attempted"] is None
                tick(False); assert not s.calls
                panel("lose-dry-run")
                tick(True)
                trial = panel("read")
                receipt = trial["view"]["last_attempted"]
                assert (receipt["monthly_action"],receipt["planned_count"],receipt["target_month"]) == ("create_if_absent",1,"2025-01")
                assert receipt["confirmed_at"] is receipt["monthly"] is receipt["posting"] is trial["view"]["last_verified"] is None
                assert "候補 1 件" in trial["history"] and not (store.state/"periodic-create.sqlite3").exists()
                measured = {"dry_missing":methods(0)}
                n = len(s.calls)
                assert panel("on")["view"]["last_verified"] is None
                tick(True)
                verified = panel("read")["view"]["last_verified"]
                assert (verified["monthly"],verified["posting"],verified["verified_count"]) == ("created_verified","posted_verified",1)
                guards = [(p,h) for m,p,h in s.calls[n:] if m == "PUT"]
                assert [p for p,h in guards] == [MONTHLY,MONTHLY]
                assert guards[0][1]["If-None-Match"] == "*" and "If-Match" not in guards[0][1]
                assert "If-Match" in guards[1][1] and "If-None-Match" not in guards[1][1]
                assert all("If" in h for p,h in guards)
                assert s.contents[MONTHLY].count(KEY) == 1
                measured["on_missing"] = methods(n)
                s.file(MONTHLY,s.contents[MONTHLY]+b"\nhuman edit\n")
                n = len(s.calls)
                panel("dry_run"); tick(True)
                checked = panel("read")["view"]
                assert checked["last_verified"] == verified and checked["last_attempted"]["planned_count"] == 0
                measured["dry_with_key"] = methods(n)
                s.file(MONTHLY,original()+b"keep this also")
                clock[0] += timedelta(minutes=1)  # next whole JST hour, still Jan 31
                n = len(s.calls); tick(True)
                checked = panel("read")["view"]
                assert checked["last_attempted"]["monthly_action"] == "preserve" and checked["last_attempted"]["planned_count"] == 1
                measured["dry_after_key_removed"] = methods(n)
                assert checked["last_verified"] == verified and s.contents[MONTHLY] == original()+b"keep this also"
                assert all(set(c) == {"GET","PROPFIND"} for k,c in measured.items() if k.startswith("dry"))
                assert panel("off")["view"]["effective_mode"] == "off"
                n = len(s.calls); tick(False); assert len(s.calls) == n
                assert [app.periodic_settings.read(),app.recurring_settings.read()] == other
                assert not owner.db.execute("SELECT 1 FROM subscription_runs WHERE mode IS NULL").fetchone()
                assert not owner.db.execute("SELECT 1 FROM sqlite_master WHERE name='subscription_requests'").fetchone()
                assert not owner.db.execute("SELECT 1 FROM recurring_runs UNION ALL SELECT 1 FROM periodic_note_runs").fetchone()
                print(json.dumps(dict(measured,settings_dav_calls=0,off_tick_dav_calls=0),sort_keys=True))
        app.serve_forever = inspect
        return app
    monkeypatch.setattr(snapshot_app,"make_server",server)
    monkeypatch.setattr(sys,"argv",["app","--state",str(store.state),"--port","0","--subscription-schedule-ui",
                                    "--recurring-schedule-ui","--periodic-schedule-ui"])
    assert snapshot_app.main() == 0


@pytest.mark.parametrize("lacking", ["create_scope","qualified_scope","proof"])
def test_degraded_persisted_on_cannot_create_append_or_reconcile(vault,lacking):
    store, s = vault
    with closing(SnapshotJob(store.state,None)) as owner:
        def launch(**overrides):
            return SubscriptionJob(store,owner,DashboardJobFence(store,snapshot_job=owner),managed=True,clock=lambda:NOW,
                                   preview_factory=preview_args(s)["read_factory"], **{**options(s),**overrides})
        with launch() as first:
            first.schedule.save(setting(first.schedule.read(),"on"))
        journal = PendingPostings(store.state)
        pending, _ = journal.arm(MONTH,"1"*64,"2"*64,"3"*64,(("4"*64,"5"*64),))
        del s.nc.nodes[MONTHLY], s.contents[MONTHLY]
        with launch(**{lacking:None}) as degraded:
            view = degraded.schedule.read()
            assert view["mode"] == "on" and view["effective_mode"] == "off" and not view["can_enable_on"] and not degraded.tick()
            with pytest.raises(SettingsConflict,match="provider_unqualified"):
                degraded.schedule.save(setting(view,"on"))
            if view["can_dry_run"]:
                view = degraded.schedule.save(setting(view,"dry_run"))
                assert tick_and_drain(degraded) and degraded.schedule.read()["last_attempted"]["reason"] == "pending_subscription_intent"
            assert degraded.schedule.save(setting(view,"off"))["effective_mode"] == "off"
        assert journal.get(MONTH) == pending and not s.calls and MONTHLY not in s.contents


def test_disabled_routes_and_aliases_remain_404_405():
    with snapshot_app.make_server(port=0) as app, serving(app) as port:
        for p in (ROUTE, "/api/v1/subscription/settings","/static/subscription-settings.js","/static/note-schedule-settings.js"):
            assert _request(port,"GET",p)[0] == 404
        assert _request(port,"POST",ROUTE)[0] == 405
        assert b'id="subscription-settings-load"' not in _request(port,"GET","/")[1]


def test_old_scoped_unattributed_mode_migrates_without_inventing_a_preview_or_a_new_confirmation(vault):
    from obsidian_automation.note_job_schedule import _source
    from obsidian_automation.vault_bindings import BINDINGS_FILE
    store,s = vault
    with closing(SnapshotJob(store.state,None)) as owner:
        with owner.db as db:
            db.execute("CREATE TABLE subscription_runs (id INTEGER PRIMARY KEY, admitted_at TEXT NOT NULL,date_jst TEXT NOT NULL,"
                       "scope TEXT,status TEXT NOT NULL,monthly TEXT NOT NULL,posting TEXT NOT NULL,reason TEXT,verified_count INTEGER NOT NULL,confirmed_at TEXT)")
            db.execute("INSERT INTO subscription_runs VALUES (1,?, '2025-01-31',?,'confirmed','preserved','unchanged',"
                       "'no_unposted_entries',0,?)",(NOW.isoformat(),_source(store)[1],NOW.isoformat()))
        with SubscriptionJob(store,owner,DashboardJobFence(store,snapshot_job=owner),managed=True,clock=lambda:NOW,
                             **options(s)) as job:
            view = job.schedule.read()
            assert view["last_verified"]["mode"] == "legacy" and view["last_verified"]["verified_count"] == 0
            assert view["last_verified"]["monthly_action"] is view["last_verified"]["planned_count"] is None
            enabled = job.schedule.save(setting(view,"on"))
            (store.state/BINDINGS_FILE).unlink()
            now = job.schedule.read()
            assert now["mode"] == "on" and now["effective_mode"] == "off" and now["source_state"] == "rearm_required"
            assert now["last_verified"] is now["last_attempted"] is None
            with pytest.raises(SettingsConflict,match="stale_settings"):
                job.schedule.save(setting(enabled,"off"))
            with pytest.raises(SettingsConflict,match="rearm_required"):
                job.schedule.save(setting(now,"dry_run"))
            assert job.schedule.save(setting(now,"off"))["mode"] == "off" and not s.calls


@pytest.mark.parametrize("args", [["--config","not-read","--subscription-schedule-ui"],
                                  ["--state","/unused","--subscriptions","--subscription-schedule-ui"]])
def test_invalid_subscription_settings_invocations(args,monkeypatch):
    monkeypatch.setattr(sys,"argv",["snapshot-app",*args])
    with pytest.raises(SystemExit) as err:
        snapshot_app.main()
    assert err.value.code == 2
