import json
from datetime import datetime, timezone

import pytest

from obsidian_automation.admin_dashboard import _StatusSingleFlight, make_server
from obsidian_automation.github_publication_status import (
    PublicationHistory, RefCheck, project_publication,
)


def test_publication_history_is_projected_inside_status_singleflight():
    now = datetime.now(timezone.utc)
    event = RefCheck(now, "a" * 40, "matched")
    history = PublicationHistory(event, event)
    result = _StatusSingleFlight(
        lambda: [], lambda: {"health": "unknown"},
        lambda: history,
    ).get()
    body = json.loads(result[1])
    assert result[0] == 200
    assert body["github_pipeline"]["public_projection"] == project_publication(history, now=now)
    assert body["github_pipeline"]["last_verified_pipeline_success"] is None


def test_malicious_raw_dict_is_projected_unknown_without_erasing_other_fields():
    result = _StatusSingleFlight(
        lambda: [{"id": "github-sync"}],
        lambda: {"health": "healthy"},
        lambda: {"scope": "public_core_main", "last_ref_check": {"outcome": "matched",
            "observed_at": "bad", "freshness": "fresh", "secret": "must-not-leak"}},
    ).get()
    body = json.loads(result[1])
    assert body["services"] == [{"id": "github-sync"}]
    assert body["ai_pipeline"] == {"health": "healthy"}
    assert body["github_pipeline"]["public_projection"]["last_ref_check"] is None
    assert "must-not-leak" not in result[1].decode()


def test_default_publication_observer_is_unknown_and_does_not_read(monkeypatch):
    from obsidian_automation import github_publication_status_file as store
    monkeypatch.setattr(store, "read_publication_history", lambda: pytest.fail("reader must not run"))
    server = make_server(port=0, observer=lambda: [], ai_observer=lambda: {"health": "unknown"})
    try:
        # Default wiring is the no-read opt-out. No listener is served.
        result = server.status_singleflight.get()
        body = json.loads(result[1])
        assert body["github_pipeline"]["public_projection"]["last_ref_check"] is None
    finally:
        server.server_close()


def test_admin_cli_flag_off_is_no_read_and_opt_in_passes_fixed_reader(monkeypatch):
    import obsidian_automation.admin_dashboard as dashboard
    import obsidian_automation.github_publication_status_file as history_file

    seen = []

    class FakeServer:
        def __enter__(self): return self
        def __exit__(self, *_): return None
        def serve_forever(self, **_): return None

    monkeypatch.setattr(dashboard, "make_server",
                        lambda **kw: (seen.append(kw) or FakeServer()))
    monkeypatch.setattr(history_file, "read_publication_history",
                        lambda: seen.append("read") or None)
    assert dashboard.main(["--port", "0"]) == 0
    assert callable(seen[0]["publication_observer"])
    assert seen[0]["publication_observer"]() is None
    assert "read" not in seen
    assert dashboard.main(["--port", "0", "--github-publication-status"]) == 0
    assert seen[1]["publication_observer"] is history_file.read_publication_history
    assert "read" not in seen
    seen[1]["publication_observer"]()
    assert seen[-1] == "read"


def test_publication_projection_failure_keeps_systemd_and_ai_results():
    result = _StatusSingleFlight(
        lambda: [{"id": "unchanged"}], lambda: {"health": "healthy"},
        lambda: (_ for _ in ()).throw(OSError("reader unavailable")),
    ).get()
    body = json.loads(result[1])
    assert body["services"] == [{"id": "unchanged"}]
    assert body["ai_pipeline"] == {"health": "healthy"}
    assert body["github_pipeline"]["public_projection"]["last_ref_check"] is None


@pytest.mark.parametrize("enabled", [False, True])
def test_fresh_app_flag_passes_only_a_reader(tmp_path, monkeypatch, enabled):
    import sys
    from obsidian_automation import github_publication_status_file as history_file, snapshot_app
    from obsidian_automation.snapshot_job import SnapshotJob

    seen = []
    def reader():
        seen.append("read")
        return None

    class FakeServer:
        def __init__(self, *, publication_observer, **_):
            self.reader = publication_observer
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def serve_forever(self, **_):
            assert self.daily_job.publisher is None
            assert not self.snapshot_job.settings()["enabled"]
            assert not seen  # no IO at startup, even when enabled
            assert (self.reader is reader) == enabled
            assert self.reader() is None

    monkeypatch.setattr(history_file, "read_publication_history", reader)
    monkeypatch.setattr(snapshot_app, "make_server", FakeServer)
    monkeypatch.setattr(SnapshotJob, "start_scheduler", lambda self, **_: None)
    argv = ["snapshot-app", "--state", str(tmp_path / "fresh"), "--port", "0"]
    monkeypatch.setattr(sys, "argv", argv + (["--github-publication-status"] if enabled else []))
    assert snapshot_app.main() == 0
    assert seen == (["read"] if enabled else [])
