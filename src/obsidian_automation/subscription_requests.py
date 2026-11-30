"""Local admission/observations for manual Subscription Sync. No DAV or FX calls."""
from __future__ import annotations

from .note_requests import (
    NoteRequests, RequestConflict, RequestsUnavailable, count_column, parse_request_body, text_column, valid_request_id,
)
from .subscription_plans import SubscriptionMonth
from .subscription_posting import SubscriptionPostingResult

_FAILURES = {"blocked", "conflict", "precondition_failed", "unconfirmed"}
_REASONS = {
    "inventory_provider_unverified", "subscription_update_unqualified", "inventory_scope_unverified",
    "monthly_prerequisite_conflict", "monthly_prerequisite_unconfirmed", "monthly_not_updatable",
    "monthly_identity_changed", "subscription_registry_changed", "incomplete_inventory", "inventory_changed",
    "subscription_window_expired", "fx_quote_unavailable", "missing_fx_quote", "fresh_plan_required",
    "partial_or_different_postings", "original_body_observed", "postings_not_observed",
    "invalid_fx_rate", "future_fx_quote", "stale_fx_quote", "duplicate_subscription_id",
    "empty_manual_batch", "monthly_not_a_regular_file", "required_inventory_directory_missing",
    "monthly_target_mismatch", "invalid_monthly_type", "ambiguous_subscription_key",
    "batch_not_confirmed", "result_unconfirmed", "source_unavailable", "date_changed", "jobs_busy", "job_closed",
}
UNVERIFIED = ("incomplete", "unconfirmed", 0, "result_unconfirmed")


def parse_request(raw: bytes):
    data = parse_request_body(raw, {"request_id", "target_month"})
    return data["request_id"], SubscriptionMonth(data["target_month"]).label


def valid_posting_terminal(fields):
    state, posting, n, reason = fields
    if type(n) is not int or type(posting) is not str or type(reason) is not str:
        return False
    if state == "incomplete":
        if posting == "precondition_failed":
            return n == 0 and reason == "fresh_plan_required"
        if posting == "conflict":
            return n == 0 and reason == "partial_or_different_postings"
        if posting == "blocked" and reason in {
            "original_body_observed", "postings_not_observed", "result_unconfirmed",
            "fresh_plan_required", "partial_or_different_postings",
        }:
            return False
        return n == 0 and posting in _FAILURES and reason in _REASONS
    if state != "confirmed":
        return False
    if posting == "unchanged":
        return n == 0 and reason == "no_unposted_entries"
    return 1 <= n <= 512 and (
        (posting == "posted_verified" and reason == "matching_readback")
        or (posting == "reconciled" and reason in ("matching_readback", "matching_expense_lines")))


def posting_fields(p):
    """Only publish evidence returned by the writer; a request receipt itself proves no effect."""
    if type(p) is not SubscriptionPostingResult or type(p.status) is not str or type(p.reason) is not str:
        return UNVERIFIED
    if p.status in _FAILURES:
        if ((p.status == "precondition_failed" and (type(p.put_status) is not int or p.put_status != 412))
                or (p.status == "blocked" and p.put_status is not None)):
            return UNVERIFIED
        fields = ("incomplete", p.status, p.verified_count, p.reason if p.reason in _REASONS else "batch_not_confirmed")
    else:
        if ((p.status == "posted_verified" and (type(p.put_status) is not int or p.put_status not in (200, 204)))
                or (p.status == "unchanged" and p.put_status is not None)):
            return UNVERIFIED
        fields = ("confirmed", p.status, p.verified_count, p.reason)
    return fields if valid_posting_terminal(fields) else UNVERIFIED


class SubscriptionRequests(NoteRequests):
    # Keep the original shape and keys; extracting the lifecycle requires no migration.
    table = "subscription_requests"
    target_column = "target_month"
    fields = ("status", "posting", "verified_count", "reason")
    schema = """CREATE TABLE IF NOT EXISTS subscription_requests (
        request_id TEXT PRIMARY KEY NOT NULL, scope TEXT NOT NULL, target_month TEXT NOT NULL,
        status TEXT NOT NULL, posting TEXT NOT NULL, verified_count INTEGER NOT NULL, reason TEXT NOT NULL)"""
    select_columns = ",".join((text_column("scope", 64), text_column("target_month", 7), text_column("status", 16),
                               text_column("posting", 32), count_column("verified_count"), text_column("reason", 64)))
    queued = ("queued", "not_attempted", 0, "accepted")
    running = ("running", "checking", 0, "checking")
    interrupted = ("interrupted", "unconfirmed", 0, "interrupted")

    def _project(self, request_id, month, fields):
        if type(fields[2]) is not int or (
            fields not in (self.queued, self.running, self.interrupted) and not valid_posting_terminal(fields)
        ):
            raise RequestsUnavailable()
        return dict(request_id=request_id, target_month=SubscriptionMonth(month).label,
                    status=fields[0], posting=fields[1], verified_count=fields[2], reason=fields[3])
