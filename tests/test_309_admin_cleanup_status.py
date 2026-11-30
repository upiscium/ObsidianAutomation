from datetime import datetime, timezone
from pathlib import Path

import pytest

from obsidian_automation import admin_cleanup_status as status
from obsidian_automation.admin_cleanup_status import STAGES, load_cleanup_status, parse_cleanup_snapshot
from obsidian_automation.artifact_lifecycle import _canonical_json_bytes


def snapshot(**changes):
    value = {
        "record_version": 1,
        "kind": "cleanup_journal_observation",
        "observed_at": "2026-01-01T00:00:00Z",
        "coverage": "complete",
        "cases": [],
    }
    value.update(changes)
    return _canonical_json_bytes(value)


def test_parse_canonical_empty_complete_snapshot():
    assert parse_cleanup_snapshot(snapshot())["coverage"] == "complete"


def test_reject_noncanonical_and_unknown_with_cases():
    with pytest.raises(ValueError):
        parse_cleanup_snapshot(snapshot() + b"\n")
    with pytest.raises(ValueError):
        parse_cleanup_snapshot(snapshot(coverage="unknown", cases=[{"generation_id": "a" * 64, "targets": None}]))


def test_disabled_loader_does_not_access_path():
    result = load_cleanup_status(path=None)
    assert result == {"freshness": "disabled", "coverage": "unknown", "observed_at": None, "cases": []}


def case():
    return {"generation_id": "a"*64,
            "targets": [dict(stage=s, attempt=0, reply=None, settled=None, hold=None) for s in STAGES]}


def projected(monkeypatch, raw, *, minute=1, hour=0):
    monkeypatch.setattr(status, "_read", lambda *args: raw)  # parsing only; real custody is a separate UID test
    return load_cleanup_status(path=Path("/fixture/cleanup-status.json"), sync_uid=10012,
                               now=datetime(2026, 1, 1, hour, minute, tzinfo=timezone.utc))


@pytest.mark.parametrize(("reply","settled","expected"), [
    (None,None,"reply_missing"), ("unknown",None,"response_unknown"), (412,None,"conflict_412"),
    (204,None,"awaiting_readback"), (404,None,"http_uncertain"), (503,None,"http_uncertain"),
    (409,None,"refused_http"), (204,"absent_after_ack","absent_after_ack"),
    ("unknown","absent_after_uncertain","absent_after_uncertain"),
])
def test_classifies_scoped_latest_attempt(monkeypatch, reply, settled, expected):
    c = case()
    c["targets"][0].update(attempt=1, reply=reply, settled=settled)
    result = projected(monkeypatch, snapshot(cases=[c]))
    assert result["freshness"] == "fresh" and result["coverage"] == "complete"
    targets = result["cases"][0]["targets"]
    assert targets[0] == dict(stage="input", state=expected, attempt=1,
                              http_status=reply if type(reply) is int else None, hold=None)
    assert [t["state"] for t in targets[1:]] == ["not_attempted"] * 3


@pytest.mark.parametrize("bad", ["gap", "duplicate", "order", "hold", "attribution", "type", "extra", "waiting"])
def test_rejects_inconsistent_or_unsanitized_records(monkeypatch, bad):
    c = case()
    cases = [c]
    if bad == "gap":
        c["targets"][1].update(attempt=1,reply=412)
    elif bad == "duplicate":
        cases *= 2
    elif bad == "order":
        c["targets"].reverse()
    elif bad == "hold":
        for t in c["targets"][:2]: t["hold"] = "content_changed"
    elif bad == "attribution":
        c["targets"][0].update(attempt=1,reply="unknown",settled="absent_after_ack")
    elif bad == "type":
        c["targets"][0].update(attempt=True,reply=412)
    elif bad == "extra":
        c["endpoint"] = "unsafe field must not escape"
    else:
        c["targets"][0].update(attempt=1,reply=412)
        c["targets"][1].update(attempt=1,reply=204)
    assert projected(monkeypatch, snapshot(cases=cases)) == dict(
        freshness="invalid", coverage="unknown", observed_at=None, cases=[])


def test_freshness_uses_observation_time_not_file_or_dashboard_clock(monkeypatch):
    raw = snapshot(cases=[case()])
    assert projected(monkeypatch, raw, minute=14)["cases"]
    for hour, minute in ((0,15),(2,0)):
        result = projected(monkeypatch, raw, hour=hour, minute=minute)
        assert result == dict(freshness="stale", coverage="unknown", cases=[],
                              observed_at="2026-01-01T00:00:00Z")
    future = snapshot(observed_at="2026-01-02T00:00:00Z", cases=[case()])
    assert projected(monkeypatch, future)["freshness"] == "invalid" and not projected(monkeypatch, future)["cases"]


@pytest.mark.parametrize("raw", [b"\xff", b"[0]", b"x"*65537, b"["*4000+b"]"*4000,
                                 snapshot().replace(b'"cases":[]',b'"cases":[],"cases":[]')])
def test_bad_bytes_have_no_visible_details(monkeypatch, raw):
    with pytest.raises(ValueError, match="invalid cleanup snapshot"):
        parse_cleanup_snapshot(raw)
    assert projected(monkeypatch, raw)["cases"] == []


@pytest.mark.parametrize(("path","uid"), [("/fixture/cleanup-status.json",None),(None,10012),
    ("fixture/cleanup-status.json",10012),("/a/../fixture/cleanup-status.json",10012),
    ("//host/cleanup-status.json",10012),("/fixture/cleanup-status.json",True),
    ("/fixture/cleanup-status.json",0),("/fixture/cleanup-status.json",2**32-1)])
def test_invalid_enrollment_never_opens_file(monkeypatch, path, uid):
    monkeypatch.setattr(status, "_read", lambda *a: pytest.fail("unexpected open"))
    assert load_cleanup_status(path=Path(path) if path else None, sync_uid=uid)["freshness"] == "invalid"
