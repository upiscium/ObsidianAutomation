"""Source-bound saved settings for explicitly mounted note Jobs. No DAV or writer here."""
from __future__ import annotations

from datetime import datetime, timezone
from hmac import compare_digest
import sqlite3

from .note_job_schedule import _JST, _binding_of
from .note_mode_settings import ModeStore, SettingsConflict, SettingsUnavailable
from .periodic_note_dav import PinnedNoteVault
from .phase_schedule import PhaseSchedule, next_due_at
from .vault_bindings_editor import change_pending


def _utc_label(value):
    if type(value) is str and len(value) <= 32:
        try:
            dt = datetime.fromisoformat(value)
            if dt.tzinfo == timezone.utc and dt.isoformat() == value:
                return dt
        except ValueError:
            pass
    return None


def receipt_times(row):
    """Reject a malformed JST day/admission or a confirmation that predates it."""
    if not row:
        return None
    admitted, day = _utc_label(row["admitted_at"]), row["date_jst"]
    try:
        valid_day = admitted is not None and day == admitted.astimezone(_JST).date().isoformat()
    except OverflowError:
        valid_day = False
    if not valid_day:
        return None
    at = _utc_label(row["confirmed_at"])
    if row["confirmed_at"] is not None and (at is None or at < admitted):
        return None
    return admitted, at


class ManagedNoteSchedule:
    """One registered tick hook/worker; dormant unless explicitly selected on startup."""

    feature: str

    def eligibility(self, vault):
        raise NotImplementedError

    def history(self, scope):
        raise NotImplementedError

    def __init__(self, job):
        self.job = job
        self.saved = self.rows = None
        try:
            self.rows = ModeStore(job._owner, feature=self.feature)
            self.saved = self.rows.read()
        except (SettingsUnavailable, sqlite3.Error):
            return  # do not reset corrupt settings or start another feature's worker
        self._install(self.saved, self._source(), due=None)

    def _source(self):
        try:
            vault = PinnedNoteVault(self.job._store)
            eligibility = self.eligibility(vault)
            if change_pending(vault.store.state) or eligibility is None:
                return None, False, False
            return (_binding_of(vault), *eligibility)
        except (OSError, ValueError):
            return None, False, False

    def _install(self, row, source, due):
        binding, can_read, can_write = source
        self.saved = row
        job = self.job
        job._binding = binding if binding and row.mode != "off" and row.scope == binding[1] else None
        job._enabled = bool(job._binding and (can_read if row.mode == "dry_run" else can_write))
        job._cadence = PhaseSchedule(True, "Asia/Tokyo", row.anchor_local_time, row.interval_seconds)
        # Startup and a mode transition reconcile the *current* pair on the
        # next scheduler wake. Report that eligibility time; saving is not a tick.
        job._next_due = (due or job._utc()) if job._enabled else None

    def _checked_row(self):
        if self.rows is None or self.saved is None or self.rows.read() != self.saved:
            raise SettingsUnavailable()  # no applying/overwriting unrecognized out-of-band state
        return self.saved

    def _state(self, source):
        binding, can_read, can_write = source
        if binding is None:
            return "unavailable", False, False
        if self.saved.mode != "off" and (self.saved.scope != binding[1] or self.job._binding != binding):
            return "rearm_required", False, False
        return "available", can_read, can_write

    def permits_tick(self):
        # Same check at admission and before choosing which path to run. A disabled
        # or source-diverged schedule never executes from an earlier saved form.
        try:
            row = self._checked_row()
            _, can_read, can_write = self._state(self._source())
            return (row.mode == "dry_run" and can_read) or (row.mode == "on" and can_write)
        except (SettingsUnavailable, sqlite3.Error):
            return False

    def _view(self, source):
        row = self._checked_row()
        binding = source[0]
        state, can_read, can_write = self._state(source)
        effective = (row.mode if self.job._enabled and
                     ((row.mode == "dry_run" and can_read) or (row.mode == "on" and can_write)) else "off")
        attempted, verified = self.history(binding[1]) if binding and state == "available" else (None, None)
        view = dict(version=1, feature=self.feature, timezone="Asia/Tokyo", revision=self.rows.revision(row, binding),
                    mode=row.mode, effective_mode=effective, source_state=state, can_dry_run=can_read,
                    can_enable_on=can_write, anchor_local_time=row.anchor_local_time,
                    interval_seconds=row.interval_seconds,
                    next_due_at=self.job._next_due.isoformat() if effective != "off" and self.job._next_due else None,
                    last_attempted=attempted, last_verified=verified)
        if self._source() != source:
            raise SettingsUnavailable()
        return view

    def read(self):
        with self.job._fence.try_quiesced() as busy:
            if busy is not False:
                raise SettingsConflict("jobs_busy")
            if self.job._closed:
                raise SettingsUnavailable()
            return self._view(self._source())

    def save(self, payload):
        with self.job._fence.try_quiesced() as busy:
            if busy is not False or (self.job._worker is not None and self.job._worker.is_alive()):
                raise SettingsConflict("jobs_busy")  # don't say Off while a sent write is still in flight
            if self.job._closed:
                raise SettingsUnavailable()
            row, source = self._checked_row(), self._source()
            if not compare_digest(self.rows.revision(row, source[0]), payload["revision"]):
                raise SettingsConflict("stale_settings")
            mode, anchor, interval = payload["mode"], payload["anchor_local_time"], payload["interval_seconds"]
            state, can_read, can_write = self._state(source)
            if mode != "off":
                if state != "available":
                    raise SettingsConflict("rearm_required" if state == "rearm_required" else "source_unavailable")
                if (mode == "on" and not can_write) or (mode == "dry_run" and not can_read):
                    raise SettingsConflict("provider_unqualified")
            due = None
            if mode != "off" and row.mode == mode and (row.anchor_local_time, row.interval_seconds) != (anchor, interval):
                # Editing cadence is not a new Run Once.
                due = next_due_at(PhaseSchedule(True, "Asia/Tokyo", anchor, interval), self.job._utc())
            if self._source() != source:
                raise SettingsConflict("stale_settings")
            new = self.rows.save(row, mode=mode, scope=source[0][1] if mode != "off" else None,
                                 anchor_local_time=anchor, interval_seconds=interval)
            if new != row:
                self._install(new, source, due)
            return self._view(source)
