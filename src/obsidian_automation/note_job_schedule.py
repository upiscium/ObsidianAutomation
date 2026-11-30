"""Shared startup/hourly lifecycle for #596's in-app note jobs, not a submission API."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import threading
from zoneinfo import ZoneInfo

from .periodic_note_dav import PinnedNoteVault
from .phase_schedule import PhaseSchedule, next_due_at
from .vault_bindings_editor import change_pending

_HOURLY = PhaseSchedule(True, "Asia/Tokyo", "00:00", 3600)
_JST = ZoneInfo("Asia/Tokyo")


def utc_now():
    return datetime.now(timezone.utc)


def _source(store):
    """Local launch binding, not permission to write. Never persist the password or process-keyed revision."""
    try:
        # Apply the writer's *local* consistency checks, not just its hash inputs.
        # A restart recomputes the process revision and must not bless a stale
        # pin if the saved folder or activation's account no longer matches.
        vault = PinnedNoteVault(store)  # no transport, proof grant or DAV read
    except (ValueError, OSError):
        return None
    if change_pending(store.state):
        return None
    return _binding_of(vault)


def _binding_of(vault: PinnedNoteVault):
    """Key this very validated source snapshot, not a second independently loaded one."""
    enrollment, pin, mapping = vault.enrollment, vault.pin, vault.mapping
    # Do not change stable digest encoding for existing legitimate admissions.
    scope = (enrollment.source_sha256, enrollment.instance_id, enrollment.root_resource_id,
             pin.path, pin.chain, mapping.root_pin, dict(mapping.roles), dict(mapping.role_ids or {}))
    return vault.revision, sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()


class HourlyNoteJob:
    """One fixed receipt schema per feature, all under Snapshot's existing app lock and DB.

    Concrete jobs own their admissions, result schemas and writers. Only code constants
    name tables. A later tick/restart selects a current date, never an earlier queued effect.
    """
    _table: str
    _binding_table: str
    _schema: str
    _interrupted: str

    def __init__(self, store, snapshot_job, fence, *, enabled, clock):
        if type(enabled) is not bool or snapshot_job.state != store.state:
            raise ValueError("invalid_note_job")
        self._store, self._owner, self._fence = store, snapshot_job, fence
        self._enabled, self._clock = enabled, clock
        self._cadence = _HOURLY
        self._binding = self._next_due = self._worker = None
        self._last_admission_id = None  # current process only, never a substitute for a source binding
        self._closed = False
        table = self._binding_table
        with snapshot_job._lock, snapshot_job.db as db:
            if not enabled:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    db.execute(f"DELETE FROM {table} WHERE id=1")
                    db.execute(self._interrupted)
                return
            self._prepare_runs(db)
            db.execute(self._interrupted)
            db.execute(f"CREATE TABLE IF NOT EXISTS {table} (id INTEGER PRIMARY KEY CHECK(id=1), scope TEXT)")
            try:
                self._binding = _source(store)
            except (ValueError, OSError):
                self._binding = None
            digest = self._binding[1] if self._binding else None
            db.execute(f"INSERT OR IGNORE INTO {table} VALUES (1,?)", (digest,))
            if db.execute(f"SELECT scope FROM {table} WHERE id=1").fetchone() != (digest,):
                self._binding = None

    def _utc(self):
        now = self._clock()
        if type(now) is not datetime or now.utcoffset() is None:
            raise ValueError("invalid_note_clock")
        return now.astimezone(timezone.utc)

    def _prepare_runs(self, db):
        db.execute(self._schema)

    def _today(self):
        return self._utc().astimezone(_JST).date()

    def _same_source(self):
        return self._binding is not None and _source(self._store) == self._binding

    def tick(self):
        with self._owner._lock:
            if not self._enabled or self._closed or (self._worker and self._worker.is_alive()):
                return False
            utc = self._utc()
            if self._next_due is not None and utc < self._next_due:
                return False
            if not self._can_admit():
                return False
            today = utc.astimezone(_JST).date()
            with self._owner.db as db:
                run_id = self._admit(db, utc, today)
            self._last_admission_id = run_id
            self._next_due = next_due_at(self._cadence, utc)
            self._worker = threading.Thread(target=self._run, args=(run_id, today), name=self._table, daemon=False)
            try:
                self._worker.start()
            except Exception:
                self._worker = None
                self._interrupt(run_id)
                raise
            return True

    def _interrupt(self, run_id):
        with self._owner._lock, self._owner.db as db:
            db.execute(self._interrupted + " AND id=?", (run_id,))

    def _status(self, run_id, value):
        with self._owner._lock, self._owner.db as db:
            db.execute(f"UPDATE {self._table} SET status=? WHERE id=?", (value, run_id))

    def _run(self, run_id, today):
        try:
            # In normal Dashboard lock order. The Snapshot lock is reentrant.
            with self._fence.quiesced() as busy:
                if self._closed:
                    self._status(run_id, "skipped")
                elif busy is not False:
                    with self._owner._lock:
                        self._next_due = min(self._next_due, self._utc() + timedelta(minutes=5))
                    self._status(run_id, "deferred_busy")  # local admission only, no DAV retry
                elif not self._same_source():
                    self._status(run_id, "source_unavailable")
                elif self._today() != today:
                    self._status(run_id, "date_changed")
                else:
                    self._status(run_id, "running")
                    self._perform(run_id, today)
        except Exception:
            self._interrupt(run_id)

    def _admit(self, db, utc, today):
        raise NotImplementedError

    def _can_admit(self):
        return True  # concrete persisted settings may impose additional vetoes

    def _perform(self, run_id, today):
        raise NotImplementedError

    def _schedule_status(self):
        return {"enabled": self._enabled and not self._closed,
                "next_due": self._next_due.isoformat() if self._next_due and not self._closed else None}

    def _select_history(self, columns, scope, *, select_columns=None):
        """Caller holds the owner lock and checks the live binding around these reads. Fixed SQL only."""
        if scope is None:
            return {}
        select = f"SELECT {','.join(select_columns or columns)} FROM {self._table} WHERE scope=?"
        history = {}
        for key, condition in (("last_run", ""), ("last_confirmed", " AND confirmed_at IS NOT NULL")):
            row = self._owner.db.execute(select + condition + " ORDER BY id DESC LIMIT 1", (scope,)).fetchone()
            if row is not None:
                history[key] = dict(zip(columns, row, strict=True))
        return history

    def _scoped_receipts(self, columns):
        """Historical observations for the *still current* source, not a live Vault check."""
        with self._owner._lock:
            view = {**self._schedule_status(), "last_run": None, "last_confirmed": None}
            if not view["enabled"]:
                return view
            try:
                if self._same_source():
                    history = self._select_history(columns, self._binding[1])
                    if self._same_source():  # no publication on a connection/root/mapping change during the read
                        return {**view, **history}
            except (ValueError, OSError):
                pass  # missing/malformed local source records don't qualify any receipt
            # Never treat the NULL legacy/unbound bucket as one Vault. If this very
            # process actually refused its latest admission, publish just that fact,
            # not a date, previous role outcome, count or older Vault's confirmation.
            if self._last_admission_id is not None and self._owner.db.execute(
                f"SELECT 1 FROM {self._table} WHERE id=? AND status='source_unavailable'", (self._last_admission_id,)
            ).fetchone():
                view["last_run"] = {"status": "source_unavailable"}
            return view

    def close(self):
        with self._owner._lock:
            self._closed = True
            worker = self._worker
        if worker is not None:
            worker.join()  # before Snapshot closes the shared DB

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
