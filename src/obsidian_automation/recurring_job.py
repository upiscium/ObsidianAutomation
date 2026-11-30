"""Bounded, opt-in recurring task reconciliation on Snapshot's scheduler."""
from __future__ import annotations

from .note_job_schedule import utc_now
from .note_run_once import ManualNoteJob
from .recurring_batch import run_recurring_batch
from .recurring_create_dav import RecurringCreateTransport
from .recurring_inventory_dav import RecurringReadTransport
from .recurring_requests import UNVERIFIED, RecurringRequests, batch_fields as _receipt
from .recurring_schedule import RecurringSchedule
from .vault_root_dav_verifier import CURRENT_PROVIDER_PROOF


class RecurringJob(ManualNoteJob):
    """Independent fixed-schema, scope-bound receipts for recurring runs."""

    _table = "recurring_runs"
    _binding_table = "recurring_schedule_binding"
    _request_store = RecurringRequests
    _manual_binding_table = "recurring_manual_binding"
    _schema = ("CREATE TABLE IF NOT EXISTS recurring_runs ("
               "id INTEGER PRIMARY KEY, admitted_at TEXT NOT NULL, date_jst TEXT NOT NULL, scope TEXT, "
               "status TEXT NOT NULL, reason TEXT, planned INTEGER, preserved INTEGER NOT NULL, "
               "created INTEGER NOT NULL, reconciled INTEGER NOT NULL, confirmed_at TEXT, "
               "mode TEXT, candidates INTEGER, existing INTEGER)")
    _interrupted = ("UPDATE recurring_runs SET status='interrupted', reason='interrupted' "
                    "WHERE status IN ('queued','running')")

    def __init__(self, store, snapshot_job, fence, *, enabled=False, managed=False, manual_enabled=False, clock=utc_now,
                 qualified_scope=None, proof=CURRENT_PROVIDER_PROOF,
                 read_factory=RecurringReadTransport, create_factory=RecurringCreateTransport,
                 run_batch=run_recurring_batch):
        if type(enabled) is not bool or type(managed) is not bool or enabled and managed:
            raise ValueError("invalid_recurring_mode")
        super().__init__(store, snapshot_job, fence, enabled=enabled, manual_enabled=manual_enabled, clock=clock)
        self._args = dict(qualified_scope=qualified_scope, proof=proof,
                          read_factory=read_factory, create_factory=create_factory)
        self._run_batch = run_batch
        if managed:
            self._manage(RecurringSchedule)

    def _prepare_runs(self, db):
        super()._prepare_runs(db)
        columns = {row[1] for row in db.execute("PRAGMA table_info(recurring_runs)")}
        for name, kind in (("mode", "TEXT"), ("candidates", "INTEGER"), ("existing", "INTEGER")):
            if name not in columns:
                if not db.in_transaction:
                    db.execute("BEGIN IMMEDIATE")
                db.execute(f"ALTER TABLE recurring_runs ADD COLUMN {name} {kind}")

    def submit_manual(self, request_id):
        """No caller-selected path, occurrence or date. A replay uses the original JST day."""
        return self._submit_manual(request_id)

    def _manual_refusal(self, reason):
        return "blocked", reason, None, 0, 0, 0

    def _manual_result(self, target, today):
        return self._batch_receipt(today)

    def _admit(self, db, utc, today):
        return db.execute(
            "INSERT INTO recurring_runs (admitted_at,date_jst,scope,status,preserved,created,reconciled,mode) "
            "VALUES (?,?,?,'queued',0,0,0,?)",
            (utc.isoformat(), today.isoformat(), self._binding[1] if self._binding else None,
             self.schedule.saved.mode if self.schedule and self.schedule.saved else None)).lastrowid

    def _batch_receipt(self, today):
        try:
            return _receipt(self._run_batch(self._store, self._fence, today=today, enabled=True,
                                            jst_today=self._today, **self._args))
        except Exception:
            return UNVERIFIED

    def _perform(self, run_id, today):
        mode = self._scheduled_mode(run_id)
        if mode == "off":
            self._status(run_id, "skipped")
            return
        if mode == "dry_run":
            final = self.schedule.preview(today)
            with self._owner._lock, self._owner.db as db:
                db.execute("UPDATE recurring_runs SET status=?,reason=?,candidates=?,existing=? WHERE id=?",
                           (*final, run_id))
            return
        final = self._batch_receipt(today)
        confirmed = self._utc().isoformat() if final[0] in ("complete", "recovery_only") else None
        with self._owner._lock, self._owner.db as db:
            db.execute("UPDATE recurring_runs SET status=?,reason=?,planned=?,preserved=?,created=?,"
                       "reconciled=?,confirmed_at=? WHERE id=?",
                       (*final, confirmed, run_id))

    def status(self):
        """Expose redacted local receipts only; never read the Vault or disclose task identity."""
        return self._scoped_receipts(("id", "admitted_at", "date_jst", "status", "reason", "planned",
                                     "preserved", "created", "reconciled", "confirmed_at"))
