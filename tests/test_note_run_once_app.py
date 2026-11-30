"""Fresh-app wiring for the independently opted-in note panels and tick hooks."""
import json
import sys
import threading

import pytest

from obsidian_automation import snapshot_app
from obsidian_automation.periodic_note_job import PeriodicNotesJob
from obsidian_automation.recurring_job import RecurringJob
from obsidian_automation.subscription_job import SubscriptionJob
from test_periodic_note_create import DAILY, MONTHLY, setup, target_path
from test_periodic_run_once_http import post as post_periodic
from test_recurring_inventory import fixture
from test_recurring_job_runtime import NOW, options
from test_recurring_run_once_http import _request, _post
from test_recurring_task_create import DESTINATION


@pytest.mark.parametrize("flags", [
    ("--recurring-run-once",), ("--recurring-run-once", "--subscription-run-once"), ("--recurring-tasks",),
    ("--periodic-run-once",), ("--periodic-run-once","--recurring-run-once","--subscription-run-once"),
    ("--periodic-notes",), ("--periodic-notes","--periodic-run-once")
])
def test_fresh_app_manual_console_and_schedule_flags(fixture, monkeypatch, flags):
    store, s = fixture
    real_make_server = snapshot_app.make_server
    if flags == ("--recurring-run-once",):
        monkeypatch.setattr(snapshot_app, "RecurringJob", lambda *a, **kw: RecurringJob(
            *a, **kw, clock=lambda: NOW, **options(s)))
    if "--periodic-run-once" in flags or "--periodic-notes" in flags:
        monkeypatch.setattr(snapshot_app, "PeriodicNotesJob", lambda *a, **kw: PeriodicNotesJob(
            *a, **kw, clock=lambda: NOW, qualified_scope=s.qualification, transport_factory=s.factory))

    def make_server(**kwargs):
        app = real_make_server(**kwargs)
        serve = app.serve_forever

        def inspect_app(**_):
            thread = threading.Thread(target=serve, kwargs={"poll_interval": 0.01})
            thread.start()
            try:
                port = app.server_address[1]
                status, page = _request(port, "GET", "/")
                assert status == 200
                common = "/static/note-run-once.js"
                show_common = any(f.endswith("-run-once") for f in flags)
                assert page.count(common.encode()) == int(show_common)
                assert _request(port, "GET", common)[0] == (200 if show_common else 404)
                for name in ("recurring", "subscription", "periodic"):
                    enabled = f"--{name}-run-once" in flags
                    assert page.count(f'id="{name}-run"'.encode()) == int(enabled)
                    path = f"/static/{name}-run-once.js"
                    assert page.count(path.encode()) == int(enabled)
                    assert _request(port, "GET", path)[0] == (200 if enabled else 404)
                    if enabled:
                        assert page.index(common.encode()) < page.index(path.encode())
                for cls, flag, manual_attr in (
                    (RecurringJob, "--recurring-tasks", "recurring_run_once"),
                    (PeriodicNotesJob, "--periodic-notes", "periodic_run_once"),
                    (SubscriptionJob, "--subscriptions", "subscription_run_once"),
                ):
                    jobs = [h.__self__ for h in app.snapshot_job._tick_hooks if isinstance(h.__self__, cls)]
                    assert len(jobs) == int(flag in flags)
                    manual = getattr(app, manual_attr)
                    if jobs and manual:
                        assert jobs == [manual]
                rid = "d" * 32
                if flags == ("--recurring-run-once",):
                    assert _post(port, rid)[0] == 202
                    app.recurring_run_once._worker.join(10)
                    status, body = _request(port, "GET", "/api/v1/recurring/requests/" + rid)
                    assert status == 200 and json.loads(body)["created"] == 1
                    assert [p for m,p,_ in s.calls if m == "PUT"] == [DESTINATION]
                elif "--recurring-run-once" not in flags:
                    assert _post(port, rid)[0] == 405
                    assert _request(port, "GET", "/api/v1/recurring/requests/" + rid)[0] == 404
                if flags == ("--periodic-run-once",):
                    assert post_periodic(port, rid)[0] == 202
                    app.periodic_run_once._worker.join(10)
                    code, body = _request(port, "GET", "/api/v1/periodic/requests/" + rid)
                    assert code == 200 and json.loads(body)["status"] == "confirmed"
                    assert [p for m,p,_ in s.calls if m == "PUT"] == [target_path(DAILY), target_path(MONTHLY)]
                elif "--periodic-run-once" not in flags:
                    assert post_periodic(port, rid)[0] == 405
            finally:
                app.shutdown()
                thread.join(5)
                assert not thread.is_alive()

        app.serve_forever = inspect_app
        return app

    monkeypatch.setattr(snapshot_app, "make_server", make_server)
    monkeypatch.setattr(sys, "argv", ["snapshot-app", "--state", str(store.state), "--port", "0", *flags])
    assert snapshot_app.main() == 0


@pytest.mark.parametrize("flag", ["--recurring-run-once", "--periodic-run-once"])
def test_manual_flag_rejects_legacy_config_before_opening(monkeypatch, flag):
    monkeypatch.setattr(
        "sys.argv",
        ["snapshot-app", "--config", "/path/that/does/not/exist", flag],
    )
    with pytest.raises(SystemExit) as exc:
        snapshot_app.main()
    assert exc.value.code == 2
