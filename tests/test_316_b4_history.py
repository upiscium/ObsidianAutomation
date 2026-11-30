"""Read-only, bounded history projection tests for B4 DailyJob receipts.

Rows inserted directly here are synthetic validation fixtures, not evidence of
provider activity or a completed publication.
"""
from datetime import datetime, timezone
import sqlite3
import threading

import pytest

from obsidian_automation.github_daily_job import DailyJob
from obsidian_automation.github_daily_history import LIMIT, daily_run_history


NOW = datetime(2026, 11, 20, tzinfo=timezone.utc)
SHA_A, SHA_B = "a" * 64, "b" * 64


@pytest.fixture
def job(tmp_path):
    value = DailyJob(tmp_path / "state", lambda: pytest.fail("runner called"),
                     configured=lambda: pytest.fail("configured called"),
                     publisher=lambda _: pytest.fail("publisher called"))
    try:
        yield value
    finally:
        value.close()


def receipt(job, n, *, status="failed", created=100.0, completed=200.0,
            day=None, capture=None, digest=None, counts=(None, None),
            outcome=None, failure=("source_pull", "pull_failed"),
            run_id=None, request_id=None, trigger="manual"):
    """Insert a deliberately synthetic receipt directly into the test DB."""
    job.db.execute(
        "INSERT INTO runs(run_id,request_id,trigger,status,created,completed,date_jst,"
        "capture_sha256,digest_sha256,original_event_count,rendered_entity_count,"
        "publication_outcome,failure_stage,failure_code) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id or f"{n:032x}", request_id or f"{n + 1000:032x}", trigger,
         status, created, completed, day, capture, digest, *counts, outcome,
         *(failure or (None, None))),
    )
    job.db.commit()


def test_empty_and_unattached_or_closed_job_are_explicitly_unavailable(job):
    assert daily_run_history(job, now=NOW) == {
        "scope": "b4_daily_runs", "coverage": "recent", "runs": [],
    }
    assert daily_run_history(object(), now=NOW)["coverage"] == "unavailable"
    assert daily_run_history(job, now=NOW.replace(tzinfo=None))["coverage"] == "unavailable"
    job.db.close()  # simulate an unavailable connection; the fixture still owns the lock
    assert daily_run_history(job, now=NOW)["coverage"] == "unavailable"


def test_recent_sixteen_are_newest_admission_first_even_with_equal_wall_times(job):
    # Identical timestamps prove admission ordering is rowid, not wall-clock time.
    for n in range(1, LIMIT + 4):
        receipt(job, n, created=100.0, completed=200.0)
    result = daily_run_history(job, now=NOW)
    assert result["coverage"] == "truncated"
    assert [r["run_id"] for r in result["runs"]] == [
        f"{n:032x}" for n in range(LIMIT + 3, 3, -1)
    ]
    assert all(set(r) == {
        "run_id", "status", "date_jst", "created_at", "completed_at",
        "publication_outcome",
    } for r in result["runs"])


def test_preview_and_publish_receipts_project_only_safe_fields(job):
    receipt(job, 1, status="preview_ready", day="2026-11-19",
            capture=SHA_A, digest=SHA_B, counts=(4, 3), failure=None)
    receipt(job, 2, status="published", day="2026-11-19", capture=SHA_A,
            digest=SHA_B, counts=(4, 3), outcome="recovered", failure=None)
    records = daily_run_history(job, now=NOW)["runs"]
    assert records[0]["publication_outcome"] == "recovered"
    assert records[1]["publication_outcome"] is None
    assert all("request_id" not in r and SHA_A not in repr(r) for r in records)


@pytest.mark.parametrize("status", ["failed", "publish_failed"])
def test_legacy_missing_failure_diagnosis_is_allowed_but_not_promoted(job, status):
    # Missing diagnosis is a legacy limitation, never evidence of a successful write.
    evidence = dict(day="2026-11-19", capture=SHA_A, digest=SHA_B, counts=(1,1)) if status == "publish_failed" else {}
    receipt(job, 1, status=status, failure=None, **evidence)
    record, = daily_run_history(job, now=NOW)["runs"]
    assert record["status"] == status
    assert record["publication_outcome"] is None


@pytest.mark.parametrize("field,value", [
    ("run_id", "not-an-id"),
    ("request_id", "also-not-an-id"),
    ("created", "invalid clock"),
    ("created", float("inf")),
    ("created", NOW.timestamp() + 60),
    ("completed", NOW.timestamp() + 60),
    ("date_jst", "2026-02-30"),
    ("status", "provider-says-yes"),
    ("publication_outcome", "successful"),
])
def test_malformed_or_future_receipt_is_unavailable_without_echo(job, field, value):
    options = {}
    if field in ("run_id", "request_id"):
        options[field] = value
    elif field == "date_jst":
        options.update(status="preview_ready", day=value, capture=SHA_A,
                       digest=SHA_B, counts=(1, 1), failure=None)
    elif field == "publication_outcome":
        options.update(status="published", day="2026-11-19", capture=SHA_A,
                       digest=SHA_B, counts=(1, 1), outcome=value, failure=None)
    else:
        options[field] = value
    receipt(job, 1, **options)
    response = daily_run_history(job, now=NOW)
    assert response == {"scope": "b4_daily_runs", "coverage": "unavailable", "runs": None}
    assert str(value) not in repr(response)


def test_duplicate_identity_and_evidence_contradictions_fail_closed(job):
    receipt(job, 1)
    with pytest.raises(sqlite3.IntegrityError):
        receipt(job, 2, run_id=f"{1:032x}")
    receipt(job, 3, status="failed", day="2026-11-19", capture=SHA_A,
            digest=SHA_B, counts=(1, 1))
    assert daily_run_history(job, now=NOW)["coverage"] == "unavailable"


def test_reader_is_one_bounded_reverse_rowid_query_and_never_writes_or_calls_status(job):
    for n in range(1, LIMIT + 4):
        receipt(job, n)
    statements = []
    job.db.set_trace_callback(statements.append)
    job.status = lambda: pytest.fail("status called")
    result = daily_run_history(job, now=NOW)
    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 1
    assert "ORDER BY ROWID DESC LIMIT 17" in selects[0].upper()
    assert not any(s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))
                   for s in statements)
    plan = job.db.execute("EXPLAIN QUERY PLAN " + selects[0]).fetchall()
    assert not any("TEMP B-TREE" in str(row).upper() for row in plan)
    assert len(result["runs"]) == LIMIT


def test_unattached_foreign_object_is_not_opened_or_discovered():
    class Intruder:
        def __getattribute__(self, name):
            raise AssertionError("foreign object inspected")

    assert daily_run_history(Intruder(), now=NOW)["coverage"] == "unavailable"


def test_persistently_busy_owner_is_unavailable_not_an_old_snapshot(job):
    receipt(job, 1)
    assert len(daily_run_history(job, now=NOW)["runs"]) == 1
    held, release = threading.Event(), threading.Event()
    def hold():
        with job._lock:
            held.set()
            assert release.wait(5)
    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert held.wait(2)
        assert daily_run_history(job, now=NOW)["runs"] is None
    finally:
        release.set()
        thread.join(2)


def test_short_overlap_with_the_daily_settings_read_still_shows_history(job):
    """The home refresh requests B4 settings and the status snapshot concurrently."""
    receipt(job, 1)
    checking, history_start = threading.Event(), threading.Event()
    def checking_config():
        checking.set()  # settings() is inside DailyJob._lock
        return history_start.wait(3)
    job.is_configured = checking_config
    thread = threading.Thread(target=job.status)
    thread.start()
    try:
        assert checking.wait(2)
        history_start.set()
        assert len(daily_run_history(job, now=NOW)["runs"]) == 1
    finally:
        history_start.set()
        thread.join(3)
