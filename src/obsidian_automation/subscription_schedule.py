"""Redacted, bounded schedule-history projection for subscription jobs."""
from __future__ import annotations

from .note_requests import count_column, text_column
from .note_schedule_settings import ManagedNoteSchedule, receipt_times
from .periodic_note_dav import QualifiedCreateScope
from .subscription_dav import QualifiedSubscriptionScope
from .subscription_preview import BLOCKED_REASONS, SubscriptionPreview
from .subscription_requests import valid_posting_terminal
from .vault_root_dav_verifier import ProviderProof

_COLUMNS = ("mode", "date_jst", "admitted_at", "confirmed_at", "status", "reason", "monthly",
            "posting", "verified_count", "monthly_action", "planned_count")
_SELECT = tuple(
    (f"CASE WHEN {k} IS NULL THEN NULL ELSE COALESCE({text_column(k,64)},'!') END"
     if k in ("mode", "date_jst", "admitted_at", "confirmed_at", "status", "reason", "monthly", "posting",
              "monthly_action") else count_column(k))
    for k in _COLUMNS
)
_PHASES = {"queued", "running", "interrupted", "skipped", "deferred_busy", "date_changed",
           "source_unavailable"}
_MONTHLY = {"preserved", "created_verified", "reconciled", "not_attempted", "blocked", "unconfirmed", "conflict"}
_ACTIONS = {"preserve", "create_if_absent"}


def _project(row, *, verified=False):
    if not row or receipt_times(row) is None or row["mode"] not in (None, "on", "dry_run"):
        return None
    mode = row["mode"] or "legacy"
    status, reason, monthly, posting = (row[k] for k in ("status", "reason", "monthly", "posting"))
    count, action, planned = (row[k] for k in ("verified_count", "monthly_action", "planned_count"))
    finished = row["confirmed_at"]
    if type(count) is not int or count < 0:
        return None
    if status in _PHASES:
        if verified or finished is not None:
            return None
        reason = monthly = posting = action = planned = None
        count = None
    elif status == "preview_ready":
        if (mode != "dry_run" or reason != "current_month_planned" or action not in _ACTIONS or
                type(planned) is not int or not 0 <= planned <= 512 or
                monthly != "not_attempted" or posting != "not_attempted" or count != 0 or finished is not None or verified):
            return None
        monthly = posting = None
        count = None
    elif status == "preview_blocked":
        if (mode != "dry_run" or reason not in BLOCKED_REASONS or action is not None or planned is not None or
                monthly != "not_attempted" or posting != "not_attempted" or count != 0 or finished is not None or verified):
            return None
        monthly = posting = None
        count = None
    else:
        if mode == "dry_run" or monthly not in _MONTHLY or not valid_posting_terminal((status, posting, count, reason)):
            return None
        pair_ok = monthly in {"preserved", "created_verified", "reconciled"} or (monthly == "not_attempted" and posting == "reconciled")
        if ((status == "confirmed") != (finished is not None) or (status == "confirmed" and not pair_ok)
                or (verified and finished is None)):
            return None
        if action is not None or planned is not None:
            return None
    day = row["date_jst"]
    return dict(mode=mode, date_jst=day, target_month=day[:7], admitted_at=row["admitted_at"],
                confirmed_at=finished, status=status, reason=reason, monthly=monthly, posting=posting,
                verified_count=count, monthly_action=action, planned_count=planned)


class SubscriptionSchedule(ManagedNoteSchedule):
    feature = "subscription"

    def eligibility(self, vault):
        if not SubscriptionPreview.accepts_scope(vault):
            return None
        proof, create, qualified = self.job._args["proof"], self.job._args["create_scope"], self.job._args["qualified_scope"]
        read_ok = type(proof) is ProviderProof and proof.all_verified()
        exact = (type(create) is QualifiedCreateScope and
                 create == QualifiedCreateScope(vault.source, vault.container, vault.pin.chain))
        scoped = (type(qualified) is QualifiedSubscriptionScope and
                  qualified == QualifiedSubscriptionScope(vault.source, vault.container, vault.pin.chain))
        return read_ok, read_ok and exact and scoped

    def history(self, scope):
        if scope is None:
            return None, None
        rows = self.job._select_history(_COLUMNS, scope, select_columns=_SELECT)
        return _project(rows.get("last_run")), _project(rows.get("last_confirmed"), verified=True)

    def preview(self, today):
        job = self.job
        preview = SubscriptionPreview(job._store, job._fence, clock=job._clock, proof=job._args["proof"],
                                      read_factory=job._preview_factory, quote_source=job._args["quote_source"])
        if preview._binding is None or preview._binding != job._binding:
            return "preview_blocked", "source_unavailable", None, None
        result = preview.observe()
        if result["date_jst"] != today.isoformat():
            return "preview_blocked", "date_changed", None, None
        return tuple(result[k] for k in ("status", "reason", "monthly_action", "planned_count"))
