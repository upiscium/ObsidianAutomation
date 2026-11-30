"""Redacted, bounded schedule-history projection for recurring jobs."""
from __future__ import annotations

from .note_requests import count_column, text_column
from .note_schedule_settings import ManagedNoteSchedule, receipt_times
from .recurring_create_dav import QualifiedRecurringCreateScope
from .recurring_preview import BLOCKED_REASONS, RecurringPreview
from .recurring_requests import valid_batch_terminal
from .vault_root_dav_verifier import ProviderProof

_COLUMNS = ("mode", "admitted_at", "date_jst", "status", "reason", "planned", "preserved",
            "created", "reconciled", "confirmed_at", "candidates", "existing")
_SELECT = tuple(f"CASE WHEN {k} IS NULL THEN NULL ELSE COALESCE({text_column(k,64)},'!') END"
                if k in ("mode", "admitted_at", "date_jst", "status", "reason", "confirmed_at")
                else count_column(k) for k in _COLUMNS)
_PHASES = {"queued", "running", "interrupted", "skipped", "deferred_busy", "date_changed",
           "source_unavailable"}


def _project(row, *, verified=False):
    if receipt_times(row) is None or row["mode"] not in (None, "dry_run", "on"):
        return None
    mode, admitted, confirmed = row["mode"], row["admitted_at"], row["confirmed_at"]
    day = row["date_jst"]
    status, reason = row["status"], row["reason"]
    planned, preserved, created, reconciled, candidates, existing = (
        row[k] for k in ("planned", "preserved", "created", "reconciled", "candidates", "existing"))
    if (confirmed is not None) != (status in ("complete", "recovery_only")) or (verified and confirmed is None):
        return None
    if status in _PHASES:
        reason = planned = preserved = created = reconciled = candidates = existing = None
    elif status == "preview_ready":
        if mode != "dry_run" or reason != "current_occurrences_planned":
            return None
        if any(type(n) is not int or n < 0 for n in (candidates, existing)) or candidates + existing > 2048:
            return None
        if (planned,preserved,created,reconciled) != (None,0,0,0):
            return None
        preserved = created = reconciled = None  # legacy NOT NULL columns are not preview evidence
    elif status == "preview_blocked":
        if (mode != "dry_run" or reason not in BLOCKED_REASONS or
                (planned,preserved,created,reconciled,candidates,existing) != (None,0,0,0,None,None)):
            return None
        preserved = created = reconciled = None
    else:
        fields = (status, reason, planned, preserved, created, reconciled)
        if mode == "dry_run" or not valid_batch_terminal(fields) or candidates is not None or existing is not None:
            return None
    return dict(mode=mode or "legacy", date_jst=day, admitted_at=admitted, confirmed_at=confirmed,
                status=status, reason=reason, planned=planned, preserved=preserved, created=created,
                reconciled=reconciled, candidates=candidates, existing=existing)


class RecurringSchedule(ManagedNoteSchedule):
    """Recurring feature policy and local-history adapter."""

    feature = "recurring"

    def eligibility(self, vault):
        if not RecurringPreview.accepts_scope(vault):
            return None
        proof, scope = self.job._args["proof"], self.job._args["qualified_scope"]
        can_read = type(proof) is ProviderProof and proof.all_verified()
        return can_read, (can_read and type(scope) is QualifiedRecurringCreateScope and
                          scope == QualifiedRecurringCreateScope(vault.source, vault.container, vault.pin.chain))

    def history(self, scope):
        if scope is None:
            return None, None
        rows = self.job._select_history(_COLUMNS, scope, select_columns=_SELECT)
        return _project(rows.get("last_run")), _project(rows.get("last_confirmed"), verified=True)

    def preview(self, today):
        job = self.job
        preview = RecurringPreview(job._store, job._fence, clock=job._clock, proof=job._args["proof"],
                                   read_factory=job._args["read_factory"])
        if preview._binding is None or preview._binding != job._binding:
            return "preview_blocked", "source_unavailable", None, None
        observed = preview.observe()
        if observed["date_jst"] != today.isoformat():
            return "preview_blocked", "date_changed", None, None
        return tuple(observed[k] for k in ("status","reason","candidates","existing"))
