"""Fixed, redacted receipts for Recurring Task batches and durable manual requests."""
from __future__ import annotations

from .note_requests import NoteRequests, RequestsUnavailable, count_column, require_civil_day, text_column
from .recurring_batch import MAX_DISPATCH, RecurringBatchResult

_STATUSES = {"complete", "recovery_only", "limited", "blocked", "conflict", "unconfirmed"}
_REASONS = {
    "current_occurrences_checked", "disabled", "inventory_provider_unverified", "invalid_today",
    "jobs_busy", "recurring_window_expired", "recurring_create_unqualified",
    "current_work_remaining", "recurring_batch_unavailable", "incomplete_inventory",
    "inventory_changed", "pending_target_missing_or_ambiguous", "pending_intents_reconciled",
    "occurrence_outside_recovery_window", "recurring_intent_limit", "recurring_inputs_changed",
    "duplicate_recurring_uid", "destination_conflict", "different_content", "recurring_intent_changed",
    "pending_scope_changed", "required_inventory_directory_missing", "task_template_revision_mismatch",
}
UNVERIFIED = ("unconfirmed", "recurring_result_unverified", None, 0, 0, 0)


def valid_batch_terminal(fields):
    status, reason, planned, preserved, created, reconciled = fields
    if type(status) is not str or status not in _STATUSES or type(reason) is not str:
        return False
    if any(type(n) is not int or not 0 <= n <= 2048 for n in (preserved, created, reconciled)):
        return False
    if created + reconciled > MAX_DISPATCH:
        return False
    if planned is None:
        if preserved or created:
            return False
    elif type(planned) is not int or not preserved + created + reconciled <= planned <= 2048:
        return False
    if status == "complete" or reason == "current_occurrences_checked":
        return (status == "complete" and reason == "current_occurrences_checked"
                and planned == preserved + created + reconciled)
    if status == "recovery_only" or reason == "pending_intents_reconciled":
        return (status == "recovery_only" and reason == "pending_intents_reconciled"
                and planned is None and reconciled > 0)
    if reason in ("source_unavailable", "date_changed"):
        return status == "blocked" and planned is None and not reconciled
    if reason == "recurring_result_unverified":
        return fields == UNVERIFIED
    return reason in _REASONS or reason == "recurring_batch_not_confirmed"


def batch_fields(result):
    """Same writer-evidence contract for a scheduled run and a manual request."""
    if type(result) is not RecurringBatchResult or type(result.reason) is not str:
        return UNVERIFIED
    reason = result.reason if result.reason in _REASONS else "recurring_batch_not_confirmed"
    fields = (result.status, reason, result.planned, result.preserved, result.created, result.reconciled)
    return fields if valid_batch_terminal(fields) else UNVERIFIED


class RecurringRequests(NoteRequests):
    table = "recurring_requests"
    target_column = "date_jst"
    fields = ("status", "reason", "planned", "preserved", "created", "reconciled")
    schema = """CREATE TABLE IF NOT EXISTS recurring_requests (
        request_id TEXT PRIMARY KEY NOT NULL, scope TEXT NOT NULL, date_jst TEXT NOT NULL,
        status TEXT NOT NULL, reason TEXT NOT NULL, planned INTEGER, preserved INTEGER,
        created INTEGER, reconciled INTEGER)"""
    select_columns = ",".join((
        text_column("scope", 64), text_column("date_jst", 10), text_column("status", 16),
        text_column("reason", 64), *(count_column(n) for n in fields[2:])))
    queued = ("queued", "accepted", None, None, None, None)
    running = ("running", "checking", None, None, None, None)
    interrupted = ("interrupted", "interrupted", None, None, None, None)

    def _project(self, request_id, target, fields):
        require_civil_day(target)
        if fields not in (self.queued, self.running, self.interrupted) and not valid_batch_terminal(fields):
            raise RequestsUnavailable()
        return dict(request_id=request_id, date_jst=target, **dict(zip(self.fields, fields, strict=True)))
