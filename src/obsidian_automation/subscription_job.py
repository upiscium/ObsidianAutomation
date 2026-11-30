"""One Subscription Job: independent hourly and explicit, idempotent manual admission."""
from __future__ import annotations

from .note_job_schedule import utc_now
from .note_run_once import ManualNoteJob
from .periodic_note_dav import PeriodicDavTransport
from .subscription_dav import SubscriptionReadTransport, SubscriptionWriteTransport
from .subscription_fx import latest_usd_jpy
from .subscription_plans import SubscriptionMonth
from .subscription_posting import post_subscriptions
from .subscription_requests import SubscriptionRequests, posting_fields
from .subscription_schedule import SubscriptionSchedule
from .subscription_preview import SubscriptionPreviewTransport
from .subscription_sync import SubscriptionSyncResult, sync_current_subscriptions
from .vault_root_dav_verifier import CURRENT_PROVIDER_PROOF


_MONTHLY_OK = {"preserved", "created_verified", "reconciled"}
_UNVERIFIED = ("incomplete", "unconfirmed", "unconfirmed", 0, "result_unconfirmed")


def _receipt(result):
    if type(result) is not SubscriptionSyncResult:
        return _UNVERIFIED
    monthly, p = result.monthly, result.posting
    if type(monthly) is not str or monthly not in _MONTHLY_OK | {"not_attempted", "blocked", "unconfirmed", "conflict"}:
        return _UNVERIFIED
    status, posting, count, reason = posting_fields(p)
    if status == "confirmed" and not (
        monthly in _MONTHLY_OK or (monthly == "not_attempted" and posting == "reconciled" and p.put_status is None)
    ):
        return _UNVERIFIED
    return status, monthly, posting, count, reason


class SubscriptionJob(ManualNoteJob):
    """Independent redacted receipt and durable launch binding for Subscription sync."""

    _table = "subscription_runs"
    _binding_table = "subscription_schedule_binding"
    _request_store = SubscriptionRequests
    _manual_binding_table = "subscription_manual_binding"
    _schema = ("CREATE TABLE IF NOT EXISTS subscription_runs ("
               "id INTEGER PRIMARY KEY, admitted_at TEXT NOT NULL, date_jst TEXT NOT NULL, scope TEXT, "
               "status TEXT NOT NULL, monthly TEXT NOT NULL, posting TEXT NOT NULL, reason TEXT, "
               "verified_count INTEGER NOT NULL, confirmed_at TEXT, mode TEXT, monthly_action TEXT, "
               "planned_count INTEGER)")
    _interrupted = ("UPDATE subscription_runs SET status='interrupted', reason='interrupted', "
                    "monthly=CASE WHEN monthly='checking' THEN 'unconfirmed' ELSE monthly END, "
                    "posting=CASE WHEN posting='checking' THEN 'unconfirmed' ELSE posting END "
                    "WHERE status IN ('queued','running')")

    def __init__(self, store, snapshot_job, fence, *, enabled=False, managed=False, manual_enabled=False, clock=utc_now,
                 create_scope=None, qualified_scope=None, proof=CURRENT_PROVIDER_PROOF,
                 periodic_factory=PeriodicDavTransport, read_factory=SubscriptionReadTransport,
                 write_factory=SubscriptionWriteTransport, quote_source=latest_usd_jpy,
                 sync=sync_current_subscriptions, preview_factory=SubscriptionPreviewTransport):
        if type(managed) is not bool or (managed and enabled):
            raise ValueError("conflicting_subscription_modes")
        super().__init__(store, snapshot_job, fence, enabled=enabled, manual_enabled=manual_enabled, clock=clock)
        self._args = dict(create_scope=create_scope, qualified_scope=qualified_scope, proof=proof,
                          periodic_factory=periodic_factory, read_factory=read_factory,
                          write_factory=write_factory, quote_source=quote_source)
        self._sync = sync
        self._preview_factory = preview_factory
        if managed:
            self._manage(SubscriptionSchedule)

    def _prepare_runs(self, db):
        super()._prepare_runs(db)
        columns = {r[1] for r in db.execute("PRAGMA table_info(subscription_runs)")}
        missing = [name for name in ("mode", "monthly_action", "planned_count") if name not in columns]
        if missing:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            for name in missing:
                db.execute(f"ALTER TABLE subscription_runs ADD COLUMN {name} " +
                           ("INTEGER" if name == "planned_count" else "TEXT"))

    def submit_manual(self, request_id, target_month):
        return self._submit_manual(request_id, explicit_target=SubscriptionMonth(target_month).label)

    def _manual_refusal(self, reason):
        return "incomplete", "blocked", 0, reason

    def _manual_result(self, target, today):
        # Manual Core Sync uses the existing selected Monthly, never the automatic create prerequisite.
        args = {k: self._args[k] for k in ("qualified_scope", "proof", "read_factory", "write_factory", "quote_source")}
        result = post_subscriptions(self._store, self._fence, today=today, target_month=target,
                                    automatic=False, enabled=True, jst_today=self._today, **args)
        return posting_fields(result)

    def _admit(self, db, utc, today):
        return db.execute(
            "INSERT INTO subscription_runs (admitted_at,date_jst,scope,mode,status,monthly,posting,verified_count) "
            "VALUES (?,?,?,?,'queued','not_attempted','not_attempted',0)",
            (utc.isoformat(), today.isoformat(), self._binding[1] if self._binding else None,
             self.schedule.saved.mode if self.schedule else None)).lastrowid

    def _perform(self, run_id, today):
        mode = self._scheduled_mode(run_id)
        if mode == "off":
            self._status(run_id, "skipped")
            return
        if mode == "dry_run":
            result = self.schedule.preview(today)
            with self._owner._lock, self._owner.db as db:
                db.execute("UPDATE subscription_runs SET status=?,reason=?,monthly_action=?,planned_count=? WHERE id=?",
                           (*result, run_id))
            return
        with self._owner._lock, self._owner.db as db:
            db.execute("UPDATE subscription_runs SET monthly='checking',posting='checking' WHERE id=?", (run_id,))
        try:
            r = self._sync(self._store, self._fence, today=today, enabled=True, jst_today=self._today, **self._args)
            final = _receipt(r)
        except Exception:
            final = _UNVERIFIED
        observed = self._utc().isoformat() if final[0] == "confirmed" else None
        with self._owner._lock, self._owner.db as db:
            db.execute("UPDATE subscription_runs SET status=?,monthly=?,posting=?,verified_count=?,reason=?,"
                       "confirmed_at=? WHERE id=?", (*final, observed, run_id))

    def status(self):
        """Local receipts only. No I/O to the Vault or FX endpoint, no inferred current balance."""
        return self._scoped_receipts(("id", "admitted_at", "date_jst", "status", "monthly", "posting",
                                     "verified_count", "reason", "confirmed_at"))
