"""Private, fixed-shape observations for the current Daily/Monthly pair in #596."""
from __future__ import annotations

import re

from .note_requests import NoteRequests, RequestsUnavailable, require_civil_day, text_column
from .periodic_note_create import ObservedPeriodicFile, PeriodicCreateResult
from .vault_format_writer import _strong_etag
from .vault_root_preview import _identifier

CONFIRMED_ROLES = frozenset(("preserved", "created_verified", "reconciled"))
_OTHER = {"blocked", "conflict", "unconfirmed"}
_ATTEMPTED = CONFIRMED_ROLES | _OTHER
_BEFORE_ROLE = {"date_changed", "source_unavailable", "jobs_busy"}
_ROLE_REASONS = {"role_not_confirmed", "provider_create_unqualified", "monthly_posting_pending",
                 "template_revision_mismatch", "different_content", "not_observed", "pending_scope_changed",
                 "readback_changed", "put_rejected", "provider_unverified"}
_UNKNOWN = ("unconfirmed", "role_not_confirmed")
_DIGEST = re.compile("[a-f0-9]{64}")


def _digest(value):
    return type(value) is str and _DIGEST.fullmatch(value) is not None


def role_fields(result):
    """A 201 alone, or a label without the writer's matching observation, isn't a confirmed create."""
    if type(result) is not PeriodicCreateResult or type(result.status) is not str or type(result.reason) is not str:
        return _UNKNOWN
    status, reason, code = result.status, result.reason, result.put_status
    if status in _OTHER:
        if reason == "periodic_template_revision_mismatch":
            reason = "template_revision_mismatch"
        return status, reason if reason in _ROLE_REASONS else "role_not_confirmed"
    seen = result.observed
    if (status not in CONFIRMED_ROLES or type(seen) is not ObservedPeriodicFile or not _identifier(seen.resource_id)
            or not _digest(seen.scope_sha256) or not _digest(seen.file_scope_sha256)):
        return _UNKNOWN
    if status == "preserved":
        return (status, reason) if (reason == "existing_note" and code is None and result.verified_sha256 is None) else _UNKNOWN
    if reason != "matching_readback" or not _digest(result.verified_sha256) or _strong_etag(seen.etag) is None:
        return _UNKNOWN
    if status == "created_verified" and type(code) is int and code == 201:
        return status, reason
    if status == "reconciled" and (code is None or (type(code) is int and (code == 412 or 500 <= code < 600))):
        return status, reason
    return _UNKNOWN


def valid_pair_terminal(fields):
    status, reason, daily, monthly = fields
    if status == "confirmed":
        return reason == "current_pair_checked" and daily in CONFIRMED_ROLES and monthly in CONFIRMED_ROLES
    if status != "incomplete":
        return False
    if reason in _BEFORE_ROLE:
        return (monthly == "not_attempted" and daily in _ATTEMPTED | {"not_attempted"}
                and (reason != "jobs_busy" or daily == "not_attempted"))
    return (reason in _ROLE_REASONS and daily in _ATTEMPTED and monthly in _ATTEMPTED
            and bool(_OTHER.intersection((daily, monthly))))


class PeriodicRequests(NoteRequests):
    table = "periodic_note_requests"
    target_column = "date_jst"
    fields = ("status", "reason", "daily", "monthly")
    schema = """CREATE TABLE IF NOT EXISTS periodic_note_requests (
        request_id TEXT PRIMARY KEY NOT NULL, scope TEXT NOT NULL, date_jst TEXT NOT NULL,
        status TEXT NOT NULL, reason TEXT NOT NULL, daily TEXT, monthly TEXT)"""
    # Keep SQL NULL distinct from an invalid (including oversized) stored role.
    select_columns = ",".join((text_column("scope", 64), text_column("date_jst", 10), text_column("status", 16),
                               text_column("reason", 64), *(
                                   f"CASE WHEN {role} IS NULL THEN NULL ELSE COALESCE({text_column(role, 24)},'!') END"
                                   for role in ("daily", "monthly"))))
    queued = ("queued", "accepted", None, None)
    running = ("running", "checking", None, None)
    interrupted = ("interrupted", "interrupted", None, None)

    def _project(self, request_id, target, fields):
        require_civil_day(target)
        status, reason, daily, monthly = fields
        if fields not in (self.queued, self.running, self.interrupted) and not valid_pair_terminal(fields):
            raise RequestsUnavailable()
        return dict(request_id=request_id, date_jst=target, status=status, reason=reason, daily=daily, monthly=monthly)
