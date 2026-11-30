"""Read-only, bounded #316 history from B4's existing single-owner run receipts.

The JST day and source CAS identities are *not* request identities. Each
admission keeps its own result, including failures, Preview-only and no-ops.
A recovered PUT belongs only to the run which performed its verifying GET.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import math
import sqlite3

from .github_daily_job import DailyJob, HISTORY_LIMIT as LIMIT, _DATE, _FAILURE_PAIRS, _ID, _SHA

_SCOPE = "b4_daily_runs"


def _require(ok):
    if not ok:
        raise ValueError("invalid_daily_history")


def _stamp(value, now):
    _require(type(value) in (int, float) and math.isfinite(value) and value >= 0)
    when = datetime.fromtimestamp(value, tz=timezone.utc)
    _require(when <= now)
    return when.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _project(row, now):
    run, request, status = row["run_id"], row["request_id"], row["status"]
    _require(all(type(v) is str and _ID.fullmatch(v) for v in (run, request)))
    _require(row["trigger"] in ("manual", "scheduled"))
    active = status in ("queued", "running")
    has_preview = status in ("preview_ready", "publish_failed", "published")
    _require(active or has_preview or status in ("failed", "unconfirmed"))
    created = _stamp(row["created"], now)
    completed = None
    if active:
        _require(row["completed"] is None)
    else:
        completed = _stamp(row["completed"], now)
        _require(row["created"] <= row["completed"])

    day, capture, digest = row["date_jst"], row["capture_sha256"], row["digest_sha256"]
    counts = row["original_event_count"], row["rendered_entity_count"]
    if has_preview:
        _require(type(day) is str and _DATE.fullmatch(day) and date.fromisoformat(day).isoformat() == day)
        _require(all(type(h) is str and _SHA.fullmatch(h) and h != "0" * 64 for h in (capture, digest)))
        _require(all(type(c) is int and 0 <= c <= 100000 for c in counts))
    else:
        # The Job does not store a date or CAS identity before obtaining a
        # valid preview. In particular, never assign today's date to a failure.
        _require(all(v is None for v in (day, capture, digest, *counts)))

    outcome = row["publication_outcome"]
    _require(outcome in ("applied", "recovered", "already_desired") if status == "published" else outcome is None)
    pair = row["failure_stage"], row["failure_code"]
    if pair != (None, None):  # older failure receipts may predate diagnostics
        _require(status in ("failed", "publish_failed") and pair in _FAILURE_PAIRS
                 and (status == "publish_failed") == (pair[0] == "publication"))

    return {"run_id": run, "status": status, "date_jst": day,
            "created_at": created, "completed_at": completed, "publication_outcome": outcome}


def daily_run_history(job: object, *, now: datetime | None = None) -> dict:
    """No Job discovery, CAS reads, provider calls, retries or new durable state."""
    unavailable = {"scope": _SCOPE, "coverage": "unavailable", "runs": None}
    if type(job) is not DailyJob or (now is not None and (type(now) is not datetime or now.tzinfo is not timezone.utc)):
        return unavailable
    try:
        rows = job.recent_history_rows()
        if rows is None:
            return unavailable
        # Sample *after* the read so a concurrent completion isn't spuriously "future".
        if now is None:
            now = datetime.now(timezone.utc)
        records, seen_requests, seen_runs = [], set(), set()
        for row in rows[:LIMIT]:
            record = _project(row, now)
            _require(row["request_id"] not in seen_requests and record["run_id"] not in seen_runs)
            seen_requests.add(row["request_id"])
            seen_runs.add(record["run_id"])
            records.append(record)
    except (sqlite3.Error, ValueError, OverflowError, OSError):
        return unavailable
    return {"scope": _SCOPE, "coverage": "truncated" if len(rows) > LIMIT else "recent", "runs": records}
