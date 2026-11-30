"""#596 hourly JST reconciliation on the Snapshot application's existing scheduler."""
from __future__ import annotations

from datetime import datetime
from typing import Callable

from .note_job_schedule import utc_now
from .note_run_once import ManualNoteJob
from .periodic_note_create import ensure_periodic_note
from .periodic_note_dav import PeriodicDavTransport, QualifiedCreateScope
from .periodic_notes import PeriodicTarget
from .periodic_preview import PeriodicPreviewTransport
from .periodic_requests import CONFIRMED_ROLES, PeriodicRequests, role_fields
from .periodic_schedule import PeriodicSchedule
from .snapshot_job import SnapshotJob
from .snapshot_setup import SetupStore
from .vault_root_dav_verifier import CURRENT_PROVIDER_PROOF


_INTERRUPTED = (
    "UPDATE periodic_note_runs SET status='interrupted',"
    "daily=CASE WHEN daily='checking' THEN 'unconfirmed' ELSE daily END,"
    "monthly=CASE WHEN monthly='checking' THEN 'unconfirmed' ELSE monthly END "
    "WHERE status IN ('queued','running')"
)


class PeriodicNotesJob(ManualNoteJob):
    """One hook/worker per Snapshot owner. No extra timer, credentials or note database.

    Each explicitly enabled process does one current-scope pass on startup.
    Later ticks coalesce to the current JST hour; stale slots/runs are not
    replayed. The shared create journal, not these Job receipts, owns PUT intent.
    """

    _table = "periodic_note_runs"
    _binding_table = "periodic_note_schedule_binding"
    _manual_binding_table = "periodic_note_manual_binding"
    _request_store = PeriodicRequests
    _schema = ("CREATE TABLE IF NOT EXISTS periodic_note_runs ("
               "id INTEGER PRIMARY KEY, admitted_at TEXT NOT NULL, date_jst TEXT NOT NULL, "
               "status TEXT NOT NULL, daily TEXT NOT NULL, monthly TEXT NOT NULL, "
               "scope TEXT, reason TEXT, confirmed_at TEXT, mode TEXT)")
    _interrupted = _INTERRUPTED

    def __init__(self, store: SetupStore, snapshot_job: SnapshotJob, fence, *, enabled: bool = False,
                 managed=False, manual_enabled=False,
                 clock: Callable[[], datetime] = utc_now, qualified_scope: QualifiedCreateScope | None = None,
                 transport_factory=PeriodicDavTransport, proof=CURRENT_PROVIDER_PROOF,
                 preview_factory=PeriodicPreviewTransport):
        if type(managed) is not bool or (managed and enabled):
            raise ValueError("conflicting_periodic_modes")
        super().__init__(store, snapshot_job, fence, enabled=enabled, manual_enabled=manual_enabled, clock=clock)
        self._qualified, self._factory = qualified_scope, transport_factory
        self._proof, self._preview_factory = proof, preview_factory
        if managed:
            self._manage(PeriodicSchedule)

    def _prepare_runs(self, db):
        super()._prepare_runs(db)
        # Older runs carry no source evidence. Nullable additive columns let both
        # versions retain them without attributing them to today's launch binding.
        columns = {r[1] for r in db.execute("PRAGMA table_info(periodic_note_runs)")}
        missing = [name for name in ("scope", "reason", "confirmed_at", "mode") if name not in columns]
        if missing:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            for name in missing:
                db.execute(f"ALTER TABLE periodic_note_runs ADD COLUMN {name} TEXT")

    def _admit(self, db, utc, today):
        return db.execute(
            "INSERT INTO periodic_note_runs (admitted_at,date_jst,scope,mode,status,daily,monthly) "
            "VALUES (?,?,?,?,'queued','not_attempted','not_attempted')",
            (utc.isoformat(), today.isoformat(), self._binding[1] if self._binding else None,
             self.schedule.saved.mode if self.schedule else None)).lastrowid

    def _record(self, run_id, column, value):
        # Only fixed identifiers; never persist a provider message, URL or note.
        if column not in ("status", "daily", "monthly"):
            raise ValueError("invalid_periodic_column")
        with self._owner._lock, self._owner.db as db:
            db.execute(f"UPDATE periodic_note_runs SET {column}=? WHERE id=?", (value, run_id))

    def submit_manual(self, request_id):
        return self._submit_manual(request_id)

    def _manual_refusal(self, reason):
        return "incomplete", reason, "not_attempted", "not_attempted"

    def _manual_result(self, target, today):
        return self._check_pair(today, self._same_manual_source)

    def _check_pair(self, today, same_source, record=None):
        outcomes = {"daily": "not_attempted", "monthly": "not_attempted"}
        failure = None

        def window_open():
            return self._today() == today

        for target in (PeriodicTarget("daily", today), PeriodicTarget("monthly", today.replace(day=1))):
            if not same_source():
                return "incomplete", "source_unavailable", outcomes["daily"], outcomes["monthly"]
            if not window_open():
                return "incomplete", "date_changed", outcomes["daily"], outcomes["monthly"]
            if record:
                record(target.role, "checking")
            try:
                result = ensure_periodic_note(
                    self._store, self._fence, target, enabled=True,
                    qualified_scope=self._qualified, transport_factory=self._factory, proof=self._proof,
                    window_open=window_open)
                outcome, reason = role_fields(result)
            except Exception:
                outcome, reason = "unconfirmed", "role_not_confirmed"
            if record:
                record(target.role, outcome)
            outcomes[target.role] = outcome
            if outcome not in CONFIRMED_ROLES and failure is None:
                failure = reason
        return ("incomplete" if failure else "confirmed", failure or "current_pair_checked",
                outcomes["daily"], outcomes["monthly"])

    def _perform(self, run_id, today):
        # Called under the same fence as save(). Never upgrade a dry-run (or an
        # unknown admission) to a real check because a setting has since changed.
        mode = self._scheduled_mode(run_id)
        if mode == "off":
            self._status(run_id, "skipped")
            return
        if mode == "dry_run":
            result = self.schedule.preview(today)
            with self._owner._lock, self._owner.db as db:
                db.execute("UPDATE periodic_note_runs SET status=?,reason=?,daily=?,monthly=? WHERE id=?",
                           (*result, run_id))
            return
        same_source = self.schedule.permits_tick if mode == "on" else self._same_source
        state, reason, _, _ = self._check_pair(today, same_source, lambda k, v: self._record(run_id, k, v))
        status = reason if reason in ("source_unavailable", "date_changed") else state
        confirmed_at = self._utc().isoformat() if status == "confirmed" else None
        with self._owner._lock, self._owner.db as db:
            db.execute("UPDATE periodic_note_runs SET status=?,reason=?,confirmed_at=? WHERE id=?",
                       (status, reason, confirmed_at, run_id))

    def status(self) -> dict:
        """Local-only redacted receipt. Reading it never triggers reconciliation."""
        return self._scoped_receipts(("id", "admitted_at", "date_jst", "status", "daily", "monthly", "reason", "confirmed_at"))
