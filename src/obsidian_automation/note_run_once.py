"""Manual UI admission on the same worker slot as the concrete feature's hourly job."""
from __future__ import annotations

import threading

from .note_job_schedule import HourlyNoteJob, _source
from .note_requests import NoteRequests, RequestConflict, RequestsUnavailable, valid_request_id


class ManualNoteJob(HourlyNoteJob):
    _request_store: type[NoteRequests]
    _manual_binding_table: str

    def __init__(self, store, snapshot_job, fence, *, enabled, manual_enabled, clock):
        if type(manual_enabled) is not bool:
            raise ValueError("invalid_manual_mode")
        super().__init__(store, snapshot_job, fence, enabled=enabled, clock=clock)
        self.schedule = None
        self._manual_enabled = manual_enabled
        self._admission_lock = threading.Lock()
        self._requests = self._request_store(snapshot_job, enabled=manual_enabled)
        self._manual_binding = None
        table = self._manual_binding_table
        with snapshot_job._lock, snapshot_job.db as db:
            if manual_enabled:
                try:
                    binding = _source(store)
                except (ValueError, OSError):
                    binding = None
                digest = binding[1] if binding else None
                db.execute(f"CREATE TABLE IF NOT EXISTS {table} (id INTEGER PRIMARY KEY CHECK(id=1), scope TEXT)")
                db.execute(f"INSERT OR IGNORE INTO {table} VALUES (1,?)", (digest,))
                if db.execute(f"SELECT scope FROM {table} WHERE id=1").fetchone() == (digest,):
                    self._manual_binding = binding
            elif db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                db.execute(f"DELETE FROM {table} WHERE id=1")

    def _manage(self, controller_type):
        # Managed and legacy have independent configuration. Both schedule and
        # manual admissions use this job's single worker and the same fence.
        with self._owner._lock, self._owner.db as db:
            self._prepare_runs(db)
            db.execute(self._interrupted)
        self.schedule = controller_type(self)

    def _can_admit(self):
        return self.schedule is None or self.schedule.permits_tick()

    def _scheduled_mode(self, run_id):
        if self.schedule is None:
            return "legacy"
        if not self.schedule.permits_tick():
            return "off"
        # Fixed table constant and bounded value. Never upgrade a dry-run or
        # a corrupted/changed admission to a real write at worker dispatch.
        mode = self.schedule.saved.mode
        if mode in ("on", "dry_run") and self._owner.db.execute(
            f"SELECT 1 FROM {self._table} WHERE id=? AND mode=?", (run_id, mode)
        ).fetchone():
            return mode
        return "off"

    @property
    def manual_enabled(self):
        return self._manual_enabled and not self._closed

    def _same_manual_source(self):
        return self.manual_enabled and self._manual_binding is not None and _source(self._store) == self._manual_binding

    def _manual_scope(self):
        if not self._same_manual_source():
            raise RequestsUnavailable()
        return self._manual_binding[1]

    def lookup_manual(self, request_id):
        """Local historical receipt; never acquire the remote-operation fence or trigger recovery."""
        if not valid_request_id(request_id):
            raise ValueError("invalid_request")
        scope = self._manual_scope()
        receipt = self._requests.lookup(request_id, scope)
        self._manual_scope()
        return receipt

    def _submit_manual(self, request_id, *, explicit_target=None):
        if not valid_request_id(request_id):
            raise ValueError("invalid_request")
        with self._admission_lock:
            scope = self._manual_scope()
            # Compare only the scope and *client* input, never today's date against
            # yesterday's receipt. Neither clock rollover nor a busy worker can replay an effect.
            receipt = self._requests.lookup(request_id, scope, expected=explicit_target, admission=True)
            if receipt is not None:
                self._manual_scope()
                return "replayed", receipt
            if not self._owner._lock.acquire(blocking=False):
                raise RequestConflict("jobs_busy")
            try:
                self._manual_scope()
                if self._worker is not None and self._worker.is_alive():
                    raise RequestConflict("jobs_busy")
                today = self._today()
                target = explicit_target if explicit_target is not None else today.isoformat()
                receipt, new = self._requests.claim(request_id, scope, target, expected=explicit_target)
                if not new:
                    return "replayed", receipt
                try:
                    self._worker = threading.Thread(target=self._run_manual, args=(request_id, scope, target, today),
                                                    name=self._requests.table, daemon=False)
                    self._worker.start()
                except Exception:
                    self._worker = None
                    self._requests.interrupt(request_id, scope, target, "queued")
                    raise RequestsUnavailable() from None
                return "accepted", receipt
            finally:
                self._owner._lock.release()

    def _run_manual(self, request_id, scope, target, today):
        previous = "queued"
        try:
            self._requests.start(request_id, scope, target)
            previous = "running"
            with self._fence.quiesced() as busy:
                if busy is not False:
                    final = self._manual_refusal("jobs_busy")
                elif not self._same_manual_source():
                    final = self._manual_refusal("source_unavailable")
                elif self._today() != today:
                    final = self._manual_refusal("date_changed")
                else:
                    final = self._manual_result(target, today)
                self._requests.transition(request_id, scope, target, "running", final)
        except Exception:
            try:
                self._requests.interrupt(request_id, scope, target, previous)
            except Exception:
                pass  # storage may be unavailable; startup interrupts unfinished rows, never replays

    def _manual_refusal(self, reason):
        raise NotImplementedError

    def _manual_result(self, target, today):
        raise NotImplementedError
