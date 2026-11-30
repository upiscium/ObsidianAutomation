"""#317: actual synthetic audit → fixed local record → observed-only Dashboard HTTP."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os

import pytest

from obsidian_automation import core_audit_observation as model
from obsidian_automation import core_audit_status_file as handoff
from obsidian_automation import core_promotion_transport as transport
from obsidian_automation import managed_promotion_deployment as managed
from test_admin_dashboard import fixture_observer, response, serving
from test_core_live_reconciliation import REL, SECRET, configured_cycle, setup


NOW = datetime(2026, 11, 1, tzinfo=timezone.utc)
AUDIT = model.CoreAuditObservation(NOW, "1" * 40, "2" * 64, 3, 0)


@pytest.fixture
def status_dir(tmp_path):
    directory = tmp_path / "declassified"
    directory.mkdir(mode=0o700)
    fd = os.open(directory, handoff._DIR)
    try:
        yield directory, fd, os.geteuid()
    finally:
        os.close(fd)


def test_get_only_audit_appears_separately_from_last_execution(configured_cycle, status_dir):
    kwargs, _, head, dav, checkpoint = configured_cycle
    directory, fd, uid = status_dir
    original = checkpoint.read_bytes()
    def sink(e):
        handoff._write_at(fd, uid, e)
    for drift, expected in [(0, "matched_when_read"), (1, "live_drift")]:
        if drift:
            dav.files[REL] = SECRET.encode()
        actual = managed.run_promotion_cycle(**kwargs, audit_sink=sink)
        assert actual.audit_delivery == "recorded"
        assert actual.live_audit == handoff._read_at(fd, uid)
        with serving(fixture_observer, core_observer=lambda: handoff._read_at(fd, uid)) as server:
            status, _, raw = response(server)
            view = json.loads(raw)
            assert status == 200 and view["services"][0]["health"] == "observed_success"
            audit = view["core_promotion"]
            assert (audit["result"], audit["observed_core_commit"], audit["audited_files"], audit["drift_count"]) == (
                expected, head, 1, drift)
            assert audit["up_to_date"] is audit["last_verified_promotion"] is None
            assert audit["freshness"] == "fresh"
            for private in (SECRET, REL, kwargs["base_url"], actual.live_audit.plan_sha256):
                assert private.encode() not in raw
        content = (directory / handoff._LEAF).read_text()
        assert json.loads(content)["version"] == 1 and "scope_sha256" not in content
        assert all(s not in content for s in (SECRET, REL, kwargs["base_url"]))
    assert checkpoint.read_bytes() == original and all(method == "GET" for method, _, _ in dav.requests)


def test_unproven_body_and_unavailable_handoff_do_not_replay_any_effect(configured_cycle):
    kwargs, _, _, dav, checkpoint = configured_cycle
    original = checkpoint.read_bytes()
    dav.complete_get = False
    r = managed.run_promotion_cycle(**kwargs, audit_sink=lambda _: pytest.fail("unproven read"))
    assert r.live_audit is None and r.audit_delivery == "unverified"
    dav.complete_get = True
    def unavailable(_):
        raise PermissionError(SECRET)
    r = managed.run_promotion_cycle(**kwargs, audit_sink=unavailable)
    assert r.audit_delivery == "unavailable" and r.result == "up_to_date"
    assert checkpoint.read_bytes() == original and not dav.puts


@pytest.mark.parametrize("drift", [False, True])
def test_incomplete_get_never_publishes_drift_or_refreshes_handoff(configured_cycle, status_dir, drift):
    kwargs, _, _, dav, checkpoint = configured_cycle
    directory, fd, uid = status_dir
    handoff._write_at(fd, uid, AUDIT)
    previous_handoff = (directory / handoff._LEAF).read_bytes()
    plan_dir = kwargs["state_root"] / "drift" / "plans"
    plan_dir.mkdir(parents=True)
    prior_artifact = plan_dir / "prior.json"
    prior_artifact.write_bytes(b"prior")
    before_requests = len(dav.requests)
    original_checkpoint = checkpoint.read_bytes()
    if drift:
        dav.files[REL] = SECRET.encode()
    dav.complete_get = False

    result = managed.run_promotion_cycle(**kwargs, audit_sink=lambda _: pytest.fail("unverified audit"))

    assert result.result == "audit_unverified"
    assert result.plan_path is None and result.live_audit is None
    assert result.audit_delivery == "unverified"
    assert len(dav.requests) == before_requests + 1
    assert all(method == "GET" for method, _, _ in dav.requests)
    assert checkpoint.read_bytes() == original_checkpoint
    assert (directory / handoff._LEAF).read_bytes() == previous_handoff
    assert sorted(p.name for p in plan_dir.iterdir()) == ["prior.json"]
    assert prior_artifact.read_bytes() == b"prior"


def test_miscounted_audit_cannot_report_cli_success(configured_cycle, monkeypatch, capsys):
    kwargs, _, _, dav, checkpoint = configured_cycle
    before = checkpoint.read_bytes()
    audit = managed.audit_live
    run = managed.run_promotion_cycle

    def miscount(**opts):
        plan = audit(**opts)
        return {**plan, "audited_files": plan["audited_files"] + 1}

    monkeypatch.setattr(managed, "audit_live", miscount)
    monkeypatch.setattr(managed, "run_promotion_cycle", lambda **_: run(**kwargs))
    assert managed.main([]) == 2
    exposed = json.loads(capsys.readouterr().out)
    assert (exposed["result"], exposed["audit_scope"], exposed["audit_delivery"]) == (
        "audit_unverified", "core_tracked_managed_paths", "unverified")
    assert exposed["plan_path"] is exposed["core_promotion"]["last_verified_promotion"] is None
    assert exposed["core_promotion"]["result"] == "unknown"
    assert [m for m, _, _ in dav.requests] == ["GET"]
    assert checkpoint.read_bytes() == before


@pytest.mark.parametrize("field", ["core_commit", "policy_sha256", "target_binding"])
def test_source_or_binding_mismatch_never_records_an_audit(configured_cycle, monkeypatch, field):
    kwargs, _, _, dav, _ = configured_cycle
    original = managed.audit_live
    def wrong_scope(**opts):
        plan = original(**opts)
        return {**plan, field: "a" * len(plan[field])}
    monkeypatch.setattr(managed, "audit_live", wrong_scope)
    with pytest.raises(managed.ReconciliationError):
        managed.run_promotion_cycle(**kwargs, audit_sink=lambda _: pytest.fail("wrong scope"))
    assert not dav.puts


@pytest.mark.parametrize("seconds,freshness", [(-1, "invalid"), (899, "fresh"), (900, "stale")])
def test_age_is_measured_from_reads_not_file_or_render_time(seconds, freshness):
    r = model.project_core_audit(AUDIT, now=NOW + timedelta(seconds=seconds))
    assert r["freshness"] == freshness
    assert r["result"] == ("matched_when_read" if freshness == "fresh" else "unknown")
    assert r["up_to_date"] is r["last_verified_promotion"] is None


def test_only_exact_acknowledged_audit_is_intentional_and_still_divergent():
    commit, digest = model._ACKNOWLEDGED
    recorded = replace(AUDIT, core_commit=commit, plan_sha256=digest, audited_files=329, drift_count=3)
    assert model.project_core_audit(recorded, now=NOW)["result"] == "intentional_drift"
    assert model.project_core_audit(replace(recorded, plan_sha256="0" * 64), now=NOW)["result"] == "live_drift"
    assert model.project_core_audit(replace(recorded, drift_count=0), now=NOW)["result"] == "unknown"


def test_idempotent_record_newer_wins_and_invalid_record_is_not_erased(status_dir):
    directory, fd, uid = status_dir
    handoff._write_at(fd, uid, AUDIT)
    p = directory / handoff._LEAF
    inode = p.stat().st_ino
    handoff._write_at(fd, uid, AUDIT)
    assert p.stat().st_ino == inode
    newer = replace(AUDIT, observed_at=NOW + timedelta(seconds=1), drift_count=1)
    handoff._write_at(fd, uid, newer)
    with pytest.raises(ValueError, match="not_newer"):
        handoff._write_at(fd, uid, AUDIT)
    assert handoff._read_at(fd, uid) == newer
    p.write_bytes(b'{"version":1,"private":"do not relay it"}')
    with pytest.raises((KeyError, ValueError)):
        handoff._write_at(fd, uid, newer)
    assert b"private" in p.read_bytes()


@pytest.mark.parametrize("bad", ["link", "hardlink", "fifo", "writable", "oversize", "other_owner"])
def test_status_reader_refuses_untrusted_sources_without_following_links(status_dir, bad):
    directory, fd, uid = status_dir
    p = directory / handoff._LEAF
    if bad == "link":
        p.symlink_to(directory.parent / "elsewhere")
    elif bad == "fifo":
        os.mkfifo(p, 0o600)
    else:
        handoff._write_at(fd, uid, AUDIT)
        if bad == "hardlink":
            os.link(p, directory / "second")
        elif bad == "writable":
            p.chmod(0o660)
        elif bad == "oversize":
            p.write_bytes(b"x" * (handoff._LIMIT + 1))
        else:
            uid += 1
    with pytest.raises((OSError, ValueError)):
        handoff._read_at(fd, uid)


@pytest.mark.parametrize("headers,complete", [
    ({"Content-Length": "4"}, True), ({}, False),
    ({"Transfer-Encoding": "chunked"}, False),
    ({"Content-Length": "4", "Content-Range": "bytes 0-3/8"}, False),
    ({"Content-Length": "4", "Content-Encoding": "gzip"}, False),
    ({"Content-Length": "5"}, None), ({"Content-Length": "4, 4"}, None),
])
def test_real_get_adapter_marks_only_complete_representations(monkeypatch, headers, complete):
    class Reply:
        status = 200
        def getheader(self, name):
            return headers.get(name)
        def read(self, limit):
            return b"test"
    class Connection:
        def request(self, *a, **kw):
            assert a[0] == "GET"
        def close(self):
            pass
        def getresponse(self):
            return Reply()
    monkeypatch.setattr(transport, "_connection", lambda *a, **kw: Connection())
    args = dict(method="GET", target_url="https://example.invalid/dav/file", username="synthetic", password="synthetic")
    if complete is None:
        with pytest.raises(transport.PromotionTransportNetworkError):
            transport._real_http_request(**args)
    else:
        assert transport._real_http_request(**args).complete_get is complete
