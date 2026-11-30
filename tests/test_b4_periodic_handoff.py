"""Isolated Standard CAS → enrolled periodic DAV handoff integration tests."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
import uuid

import pytest

from obsidian_automation.github_daily_deterministic_writer import publish_verified_daily
from obsidian_automation.b4_periodic_note import B4DailyPrerequisite
from obsidian_automation import snapshot_app
from obsidian_automation.github_daily_job import DailyJob, DailyStageFailure
from obsidian_automation.github_daily_progress import DailyProgressError, daily_target_path
from obsidian_automation.github_daily_runonce import run_once
from obsidian_automation.github_daily_setup import DailySetup
from obsidian_automation import github_daily_source_route
from obsidian_automation.periodic_create_journal import PendingCreates
from obsidian_automation.periodic_notes import PeriodicTarget
from obsidian_automation.vault_bindings import physical_folder
from obsidian_automation.vault_root_activation import B4PublicationFence
from test_303_v1d_vault_root_activation import FakeFence, _Job, _Formatter
from test_github_daily_deterministic_writer import ORIGINAL, JST_YESTERDAY, previous_jst_preview
from test_github_daily_setup import TOKEN
from test_github_daily_source_route import _FakeClient
from test_periodic_note_create import setup, rendered, target_path

TARGET = PeriodicTarget("daily", date.fromisoformat(JST_YESTERDAY))


def _handoff(periodic_setup, preview):
    enrolled_store, server = periodic_setup
    _, cas_setup, receipt = preview
    prerequisite = B4DailyPrerequisite(
        FakeFence(), qualified_scope=server.qualification,
        transport_factory=server.factory,
    )
    return enrolled_store, server, receipt, cas_setup.state / "cas", prerequisite


def _publish(server, store, receipt, cas_root, prerequisite):
    return publish_verified_daily(
        receipt, cas_root=cas_root, shared=store,
        layout=lambda role: physical_folder(store.state, role),
        transport=server.section_request, periodic=prerequisite,
    )


def _daily_path():
    return target_path(TARGET)


def _section_calls(server):
    return [(method, path, headers) for method, path, headers in server.calls
            if headers.get("Accept") == "text/markdown"
            or (method == "PUT" and "If-Match" in headers)]


def test_handoff_creates_then_changes_only_cas_section(setup, previous_jst_preview):
    store, server, receipt, cas_root, prerequisite = _handoff(setup, previous_jst_preview)
    result = _publish(server, store, receipt, cas_root, prerequisite)
    assert result["status"] == "published"
    assert result["date_jst"] == JST_YESTERDAY
    path = _daily_path()
    data = server.contents[path]
    before = rendered(server, TARGET)
    assert data.startswith(before.partition(b"# Project Progress\n")[0] + b"# Project Progress\n")
    assert b"https://github.com/" in data and data.endswith(before[before.index(b"# Tasks\n"):])
    assert result["target_path"] == daily_target_path(JST_YESTERDAY)
    writes = [(p, h) for m, p, h in server.calls if m == "PUT"]
    assert [p for p, h in writes] == [path, path]
    assert writes[0][1]["If-None-Match"] == "*" and "If-Match" not in writes[0][1]
    assert "If-Match" in writes[1][1] and "If-None-Match" not in writes[1][1]
    assert [m for m, _, _ in _section_calls(server)] == ["GET", "PUT", "GET"]


def test_existing_hand_edit_is_preserved_and_no_create_occurs(setup, previous_jst_preview):
    store, server, receipt, cas_root, prerequisite = _handoff(setup, previous_jst_preview)
    path = _daily_path()
    hand_edit = ORIGINAL.replace(b"Keep my personal note.", b"Human edit.")
    parent = path.rpartition("/")[0]
    server.folder(parent.rpartition("/")[0])
    server.folder(parent)
    server.file(path, hand_edit)
    result = _publish(server, store, receipt, cas_root, replace(prerequisite, qualified_scope=None))
    assert result["status"] == "published"
    assert b"Human edit." in server.contents[path]
    assert server.contents[path].endswith(b"# Other\nKeep this section exactly.\n")
    assert not any(method == "PUT" and headers.get("If-None-Match") == "*"
                   for method, _, headers in server.calls)


@pytest.mark.parametrize("bad_cas", [True, False])
def test_prerequisite_refusal_prevents_section_reads_and_writes(
        setup, previous_jst_preview, bad_cas):
    store, server, receipt, cas_root, prerequisite = _handoff(setup, previous_jst_preview)
    if bad_cas:
        receipt = {**receipt, "capture_sha256": "0" * 64}
    else:
        prerequisite = replace(prerequisite, qualified_scope=None)
    with pytest.raises(DailyProgressError if bad_cas else DailyStageFailure):
        _publish(server, store, receipt, cas_root, prerequisite)
    assert not _section_calls(server)
    assert not any(m in ("MKCOL", "PUT") for m, _, _ in server.calls)
    if bad_cas:
        assert not server.calls


@pytest.mark.parametrize("outcome", [412, "drop"])
@pytest.mark.parametrize("visible", ["matching", "different", "absent", "read_denied"])
def test_only_reconciled_create_can_reach_b4(setup, previous_jst_preview, outcome, visible):
    store, server, receipt, cas, prerequisite = _handoff(setup, previous_jst_preview)
    path = _daily_path()

    def concurrent(s, p, intended):
        if visible != "absent":
            s.file(p, ORIGINAL if visible == "different" else intended)
        return outcome

    server.on_put = concurrent
    if visible == "read_denied":
        server.on_get = lambda s, p: 403 if p == path else None
    if visible == "matching":
        assert _publish(server, store, receipt, cas, prerequisite)["publication_outcome"] == "applied"
        assert b"https://github.com/" in server.contents[path]
        assert len(_section_calls(server)) == 3
        return
    diagnosis = "daily_note_conflict" if visible == "different" else "daily_note_unconfirmed"
    for attempt in range(2):
        server.calls.clear()
        with pytest.raises(DailyStageFailure) as refused:
            _publish(server, store, receipt, cas, prerequisite)
        assert (refused.value.stage, refused.value.code) == ("publication", diagnosis)
        assert not _section_calls(server)
        assert len([m for m, _, _ in server.calls if m == "PUT"]) == (1 if attempt == 0 else 0)
        assert PendingCreates(store.state).get(TARGET) is not None
        if visible == "different":
            assert server.contents[path] == ORIGINAL
    server.calls.clear()
    server.on_get = None
    server.file(path, rendered(server, TARGET))
    assert _publish(server, store, receipt, cas, prerequisite)["publication_outcome"] == "applied"
    assert not any("If-None-Match" in h for m, _, h in server.calls if m == "PUT")
    assert PendingCreates(store.state).get(TARGET) is None


def test_different_section_mapping_is_refused_before_ensure(setup, previous_jst_preview):
    store, server, receipt, cas, prerequisite = _handoff(setup, previous_jst_preview)
    with pytest.raises(DailyStageFailure, match="daily_stage_failed"):
        publish_verified_daily(receipt, cas_root=cas, shared=store,
                               layout=lambda _: "Elsewhere", periodic=prerequisite, transport=server.section_request)
    assert not server.calls
    assert PendingCreates(store.state).get(TARGET) is None


def test_edit_between_ensure_and_section_get_is_not_overwritten(setup, previous_jst_preview):
    store, server, receipt, cas, prerequisite = _handoff(setup, previous_jst_preview)
    path = _daily_path()

    def edit(s, p):
        if p == path and s.calls[-1][2].get("Accept") == "text/markdown":
            s.file(path, ORIGINAL)

    server.on_get = edit
    with pytest.raises(DailyProgressError):
        _publish(server, store, receipt, cas, prerequisite)
    assert server.contents[path] == ORIGINAL
    assert [m for m, _, _ in _section_calls(server)] == ["GET"]


def test_partial_http_200_cannot_truncate_a_preserved_daily(setup, previous_jst_preview, monkeypatch):
    from obsidian_automation import core_promotion_transport as http
    from periodic_dav_fixture import _UnixHttpConnection

    store, server, receipt, cas, prerequisite = _handoff(setup, previous_jst_preview)
    path = _daily_path()
    parent = path.rpartition("/")[0]
    server.folder(parent.rpartition("/")[0])
    server.folder(parent)
    server.file(path, ORIGINAL + b"important trailing text\n")

    server.truncate_section_get = True
    monkeypatch.setattr(http, "_connection", lambda parsed, *, timeout:
                        _UnixHttpConnection(parsed.hostname, server._address, timeout))
    with pytest.raises(http.PromotionTransportError, match="framing"):
        publish_verified_daily(receipt, cas_root=cas, shared=store,
                               layout=lambda role: physical_folder(store.state, role), periodic=prerequisite)
    assert [m for m, _, _ in _section_calls(server)] == ["GET"]
    assert server.contents[path].endswith(b"important trailing text\n")


@pytest.mark.parametrize(("outcome", "expected"), [
    ("create", None), ("different", "daily_note_conflict"), ("lost", "daily_note_unconfirmed"),
])
def test_b4_job_persists_the_verified_handoff_or_refusal(setup, monkeypatch, outcome, expected):
    store, server = setup
    # Just after midnight in Tokyo: subtracting one UTC day would select Oct 4.
    instant = datetime.fromisoformat("2026-10-05T15:01:00+00:00")
    monkeypatch.setattr(github_daily_source_route, "_utc_now", lambda: instant)
    def copy_project(connections, destination):
        assert connections.rclone_remote == "nextcloud:Selected Vault"
        (destination / "Project.md").write_text(
            "---\ntype: project\nstatus: running\ngithub_repo: upiscium/Test\ngithub_watch: true\n---\n")
        return True
    daily_setup = DailySetup(store.state / "github-daily", store, probe=lambda _: True,
                             copier=copy_project, layout=lambda role: physical_folder(store.state, role))
    assert daily_setup.save({"github_token": TOKEN})
    def runner():
        with daily_setup.project_source() as (config, _):
            return run_once(config, _FakeClient(visible_pr=True, include_commit=True),
                            cas_root=daily_setup.state / "cas", preview_root=daily_setup.state / "preview",
                            now=instant)
    if outcome == "different":
        def arrive(s, method, path):
            if method == "PUT":
                s.file(path, ORIGINAL)
        server.before_create = arrive
    if outcome == "lost":
        server.on_put = lambda *_: "drop"
    real = snapshot_app.publish_verified_daily
    monkeypatch.setattr(snapshot_app, "publish_verified_daily",
                        lambda *a, **kw: real(*a, **kw, transport=server.section_request))
    guard = snapshot_app.job_guards(snapshot_app.JobRootGuard(
        store, transport_factory=lambda _: server.nc))["daily"]
    request = uuid.uuid4().hex
    with DailyJob(daily_setup.state, snapshot_app.guard_daily_runner(guard, runner),
                  configured=daily_setup.configured) as job:
        fence = B4PublicationFence(store, snapshot_job=_Job(), daily_job=job,
                                   formatter_job=_Formatter(), b3_observer_job=_Job())
        job.publisher = snapshot_app.make_daily_publisher(
            daily_setup, daily_setup.state, store, guard, lambda role: physical_folder(store.state, role),
            periodic=B4DailyPrerequisite(fence, qualified_scope=server.qualification,
                                         transport_factory=server.factory))
        status, row = job.submit(request)
        assert status == "accepted"
        job._worker.join(5)
        assert not job._worker.is_alive()
        result = job.run(row["run_id"])
        assert result["date_jst"] == JST_YESTERDAY and result["capture_sha256"]
        assert {p for m, p, _ in server.calls if m == "PUT"} == {_daily_path()}
        assert result["failure_code"] == expected
        if expected is None:
            assert (result["status"], result["publication_outcome"]) == ("published", "applied")
            assert [m for m, _, _ in _section_calls(server)] == ["GET", "PUT", "GET"]
        else:
            assert (result["status"], result["publication_outcome"]) == ("publish_failed", None)
            assert not _section_calls(server)
        server.calls.clear()
        assert job.submit(request) == ("replayed", result)
        assert not server.calls
