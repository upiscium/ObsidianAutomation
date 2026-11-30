"""Dashboard handoff for redacted historical ordered-change evidence."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import threading

import pytest

from obsidian_automation.admin_dashboard import make_server
from obsidian_automation import admin_dashboard, core_audit_status_file, managed_promotion_deployment
from obsidian_automation import core_ordered_observation as ordered_model
from test_admin_dashboard import fixture_observer, response


@contextmanager
def _serving(*, observer=fixture_observer, **kwargs):
    with make_server(port=0, observer=observer, **kwargs) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=3)
            assert not thread.is_alive()


def _ordered():
    return ordered_model.CoreOrderedObservation(
        verified_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        base_commit="1" * 40,
        head_commit="2" * 40,
        scope_sha256="3" * 64,
        receipt_sha256="4" * 64,
        applied=2,
        recovered=1,
        already_applied=0,
    )


def test_ordered_observer_is_passed_as_separate_optional_evidence():
    calls = []
    evidence = _ordered()
    with _serving(core_observer=lambda: None,
                  core_ordered_observer=lambda: calls.append(True) or evidence) as server:
        status, _, raw = response(server)
    assert status == 200 and calls
    view = json.loads(raw)
    assert view["core_promotion"]["last_verified_promotion"] is None


def test_ordered_observer_failure_keeps_history_unknown():
    def fail():
        raise OSError("private telemetry")

    with _serving(core_observer=lambda: None, core_ordered_observer=fail) as server:
        status, _, raw = response(server)
    assert status == 200
    assert json.loads(raw)["core_promotion"]["last_verified_promotion"] is None
    assert b"private telemetry" not in raw


def test_dashboard_html_loads_existing_static_application():
    with _serving(core_observer=lambda: None) as server:
        status, _, raw = response(server, path="/")
        assert status == 200
        assert b"/static/app.js" in raw


@pytest.mark.parametrize("flags,expected", [
    ([], []), (["--core-audit-status"], ["audit"]),
    (["--core-audit-status","--core-ordered-status"],
     ["audit","ordered","conflict","policy","history"]),
])
def test_dashboard_cli_enables_only_selected_fixed_readers(monkeypatch, flags, expected):
    calls = []
    monkeypatch.setattr(core_audit_status_file,"read_last_audit",lambda:calls.append("audit"))
    monkeypatch.setattr(core_audit_status_file,"read_last_ordered",lambda:calls.append("ordered"))
    monkeypatch.setattr(core_audit_status_file,"read_last_conflict",lambda:calls.append("conflict"))
    monkeypatch.setattr(core_audit_status_file,"read_last_policy_mismatch",lambda:calls.append("policy"))
    monkeypatch.setattr(core_audit_status_file,"read_checkpoint_history",lambda:calls.append("history"))
    @contextmanager
    def server(**kw):
        class OneRead:
            def serve_forever(self, **_):
                kw["core_observer"]()
                kw["core_ordered_observer"]()
                kw["core_conflict_observer"]()
                kw["core_policy_observer"]()
                kw["core_history_observer"]()
        yield OneRead()
    monkeypatch.setattr(admin_dashboard,"make_server",server)
    assert admin_dashboard.main(flags) == 0 and calls == expected


@pytest.mark.parametrize("entry",[admin_dashboard.main, managed_promotion_deployment.main])
def test_lone_ordered_flag_neither_runs_nor_reads_anything(entry):
    with pytest.raises(SystemExit) as err:
        entry(["--core-ordered-status"])
    assert err.value.code == 2
