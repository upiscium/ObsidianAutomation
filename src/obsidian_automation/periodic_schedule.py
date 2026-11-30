"""Periodic eligibility, trial and pair receipt. No authority shared with other note jobs."""
from .note_requests import text_column
from .note_schedule_settings import ManagedNoteSchedule, receipt_times
from .periodic_note_dav import QualifiedCreateScope
from .periodic_preview import BLOCKED_REASONS, PeriodicPreview
from .periodic_requests import valid_pair_terminal
from .vault_root_dav_verifier import ProviderProof

_COLUMNS = ("mode", "admitted_at", "date_jst", "status", "reason", "daily", "monthly", "confirmed_at")
_SELECT = tuple(f"CASE WHEN {k} IS NULL THEN NULL ELSE COALESCE({text_column(k,64)},'!') END" for k in _COLUMNS)
_PHASES = ("queued", "running", "interrupted", "skipped", "deferred_busy", "date_changed", "source_unavailable")


def _receipt(row, *, verified=False):
    if receipt_times(row) is None or row["mode"] not in (None, "on", "dry_run"):
        return None
    mode, status, reason, daily, monthly, finished = (row[k] for k in ("mode","status","reason","daily","monthly","confirmed_at"))
    if status == "confirmed":
        if mode == "dry_run" or finished is None or not valid_pair_terminal((status,reason,daily,monthly)):
            return None
    elif verified or finished is not None:
        return None
    elif status in _PHASES:
        if not (status in ("date_changed","source_unavailable") and reason == status and mode != "dry_run"
                and valid_pair_terminal(("incomplete",reason,daily,monthly))):
            reason = daily = monthly = None  # interrupted is not zero effects
    elif status == "preview_ready":
        if mode != "dry_run" or reason != "pair_planned" or any(v not in ("preserve","create_if_absent") for v in (daily,monthly)):
            return None
    elif status == "preview_blocked":
        if mode != "dry_run" or reason not in BLOCKED_REASONS or (daily,monthly) != ("not_attempted","not_attempted"):
            return None
        daily = monthly = None
    elif mode == "dry_run" or not valid_pair_terminal((status,reason,daily,monthly)):
        return None
    return dict(mode=mode or "legacy", date_jst=row["date_jst"], admitted_at=row["admitted_at"], confirmed_at=finished,
                status=status, reason=reason, daily=daily, monthly=monthly)


class PeriodicSchedule(ManagedNoteSchedule):
    feature = "periodic"

    def eligibility(self, vault):
        if not PeriodicPreview.accepts_scope(vault):
            return None
        read_ok = type(self.job._proof) is ProviderProof and self.job._proof.all_verified()
        q = self.job._qualified
        return read_ok, (read_ok and type(q) is QualifiedCreateScope and
                         q == QualifiedCreateScope(vault.source, vault.container, vault.pin.chain))

    def history(self, scope):
        history = self.job._select_history(_COLUMNS, scope, select_columns=_SELECT)
        return _receipt(history.get("last_run")), _receipt(history.get("last_confirmed"), verified=True)

    def preview(self, today):
        preview = PeriodicPreview(self.job._store, self.job._fence, clock=self.job._clock, proof=self.job._proof,
                                  read_factory=self.job._preview_factory)
        if preview._binding is None or preview._binding != self.job._binding:
            return "preview_blocked", "source_unavailable", "not_attempted", "not_attempted"
        result = preview.observe()
        if result["date_jst"] != today.isoformat():
            return "preview_blocked", "date_changed", "not_attempted", "not_attempted"
        if result["status"] == "preview_ready":
            return "preview_ready", "pair_planned", result["daily"]["action"], result["monthly"]["action"]
        return "preview_blocked", result["reason"], "not_attempted", "not_attempted"
