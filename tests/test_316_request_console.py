import json
import sys

import pytest

from obsidian_automation import admin_dashboard


def test_request_history_uses_status_singleflight_and_projects_without_mutation():
    calls = []

    def history():
        calls.append("read")
        return object()  # Invalid history fails closed in the pure projection.

    flight = admin_dashboard._StatusSingleFlight(
        lambda: [], lambda: {"freshness": "unavailable"},
        request_history_observer=history,
    )
    code, body = flight.get()
    assert code == 200
    requests = json.loads(body)["github_pipeline"]["status_requests"]
    assert requests["coverage"] == "unknown"
    assert requests["unresolved"] is None
    assert calls == ["read"]
    assert flight.get()[0] == 200
    assert calls == ["read"]


def test_status_request_history_flag_is_default_off_and_lazy(monkeypatch):
    observed = []

    class Server:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def serve_forever(self, **_): pass

    monkeypatch.setattr(admin_dashboard, "make_server", lambda **kw: (observed.append(kw) or Server()))
    monkeypatch.setattr(admin_dashboard, "capabilities_from_socket", lambda: {})
    monkeypatch.setattr(admin_dashboard, "preview_from_socket", lambda *a, **k: {})
    admin_dashboard.main([])
    assert observed[-1]["request_history_observer"]() is None

    def reader():
        return "history"
    monkeypatch.setattr("obsidian_automation.github_status_request_file.read_request_history", reader)
    admin_dashboard.main(["--github-status-request-history"])
    assert observed[-1]["request_history_observer"] is reader


@pytest.mark.parametrize("enabled", [False, True])
def test_fresh_app_selects_reader_only_not_a_new_writer(tmp_path,monkeypatch,enabled):
    from obsidian_automation import github_status_request_file, snapshot_app

    calls = []
    def reader():
        calls.append("read")
        return None

    class NoListener:
        def __init__(self, *, request_history_observer, **_):
            self.read = request_history_observer
        def __enter__(self): return self
        def __exit__(self,*_): pass
        def serve_forever(self, **_):
            assert not calls and self.daily_job.publisher is None
            assert self.read() is None

    monkeypatch.setattr(github_status_request_file, "read_request_history", reader)
    monkeypatch.setattr(snapshot_app, "make_server", NoListener)
    monkeypatch.setattr(snapshot_app.SnapshotJob, "start_scheduler", lambda self, **_: None)
    argv = ["snapshot-app","--state",str(tmp_path/"fresh"),"--port","0"]
    monkeypatch.setattr(sys, "argv", argv+(["--github-status-request-history"] if enabled else []))
    assert snapshot_app.main() == 0
    assert calls == (["read"] if enabled else [])
