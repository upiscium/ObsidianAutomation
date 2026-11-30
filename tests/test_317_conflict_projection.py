from datetime import datetime, timedelta, timezone
import json

import pytest

from obsidian_automation.core_audit_observation import CoreAuditObservation, project_core_audit
from obsidian_automation.core_ordered_observation import CoreConflictObservation, CoreOrderedObservation
from test_317_ordered_dashboard import _serving
from test_admin_dashboard import response


NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
SCOPE = "a" * 64


def audit(*, observed=NOW - timedelta(seconds=10), version2=True):
    return CoreAuditObservation(observed, "1" * 40, "2" * 64, 10, 0,
                                SCOPE if version2 else None)


def conflict(*, observed=NOW - timedelta(seconds=20), scope=SCOPE):
    return CoreConflictObservation(observed, "3" * 40, "4" * 40, scope, "5" * 64)


def test_valid_conflict_is_separate_historical_projection():
    result = project_core_audit(audit(), now=NOW, conflict=conflict())
    assert result["freshness"] == "fresh"
    assert result["result"] == "matched_when_read"
    assert result["last_promotion_conflict"] == {
        "scope": "ordered_core_changes", "result": "conflict",
        "reason": "conditional_put_412_readback_mismatch",
        "observed_at": "2026-11-20T11:59:40.000000Z",
        "base_commit": "3" * 40, "head_commit": "4" * 40,
    }
    assert result["up_to_date"] is None


@pytest.mark.parametrize("evidence,incident", [
    (audit(observed=NOW - timedelta(seconds=16 * 60)), conflict()),
    (audit(observed=NOW + timedelta(seconds=1)), conflict()),
    (None, conflict()),
    (audit(version2=False), conflict()),
    (audit(), conflict(scope="b" * 64)),
])
def test_conflict_gates_require_fresh_scoped_v2_audit(evidence, incident):
    result = project_core_audit(evidence, now=NOW, conflict=incident)
    assert result["last_promotion_conflict"] is None


@pytest.mark.parametrize("broken", ["success", "incident"])
def test_either_reader_can_fail_without_erasing_the_other(broken):
    now = datetime.now(timezone.utc)
    success = CoreOrderedObservation(now-timedelta(seconds=10), "6"*40, "3"*40, SCOPE, "7"*64, 1, 0, 0)
    def fail():
        raise OSError("private reader diagnostic")
    with _serving(core_observer=lambda: audit(observed=now-timedelta(seconds=5)),
                  core_ordered_observer=fail if broken == "success" else lambda: success,
                  core_conflict_observer=fail if broken == "incident" else lambda: conflict(observed=now)) as app:
        status, _, raw = response(app)
    result = json.loads(raw)["core_promotion"]
    assert status == 200 and result["freshness"] == "fresh" and result["up_to_date"] is None
    assert (result["last_verified_promotion"] is None) == (broken == "success")
    assert (result["last_promotion_conflict"] is None) == (broken == "incident")
    assert b"private reader diagnostic" not in raw


def test_conflict_can_be_newer_than_audit_but_not_newer_than_render_time():
    recent_audit = audit(observed=NOW - timedelta(minutes=2))
    later_incident = conflict(observed=NOW - timedelta(minutes=1))
    assert project_core_audit(recent_audit, now=NOW, conflict=later_incident)[
        "last_promotion_conflict"] is not None
    future_incident = conflict(observed=NOW + timedelta(seconds=1))
    assert project_core_audit(audit(), now=NOW, conflict=future_incident)[
        "last_promotion_conflict"] is None
