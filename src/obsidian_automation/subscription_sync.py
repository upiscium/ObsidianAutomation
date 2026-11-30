"""Current-month Subscription Job: ensure one Monthly, then append to that same file."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .periodic_note_create import ensure_periodic_note
from .periodic_note_dav import PeriodicDavTransport, QualifiedCreateScope
from .periodic_notes import PeriodicTarget
from .subscription_dav import QualifiedSubscriptionScope, SubscriptionReadTransport, SubscriptionWriteTransport
from .subscription_plans import SubscriptionMonth
from .subscription_posting import SubscriptionPostingResult, _operate, _today
from .subscription_rules import SubscriptionPlanError
from .vault_root_dav_fixture import _Blocked
from .vault_root_dav_verifier import CURRENT_PROVIDER_PROOF


@dataclass(frozen=True, slots=True)
class SubscriptionSyncResult:
    monthly: str
    posting: SubscriptionPostingResult


def sync_current_subscriptions(store, fence, *, today: date, enabled=False, jst_today=_today,
                               create_scope: QualifiedCreateScope | None = None,
                               qualified_scope: QualifiedSubscriptionScope | None = None,
                               proof=CURRENT_PROVIDER_PROOF, periodic_factory=PeriodicDavTransport,
                               read_factory=SubscriptionReadTransport, write_factory=SubscriptionWriteTransport,
                               quote_source=None) -> SubscriptionSyncResult:
    """Automatic only. No remote inputs, previous months or manual Sync/create fallback.

    The two effects have separate qualifications, intents, and outcomes.
    _operate holds the Job fence through the prerequisite and the final
    posting readback. A pending posting takes its read-only branch *first*,
    even if the note went missing and create authority is still available.
    """
    monthly = "not_attempted"
    if enabled is not True:
        return SubscriptionSyncResult(monthly, SubscriptionPostingResult("blocked", "disabled"))
    try:
        month = SubscriptionMonth.select(today=today)
    except SubscriptionPlanError as err:
        return SubscriptionSyncResult(monthly, SubscriptionPostingResult("blocked", str(err)))
    target = PeriodicTarget("monthly", today.replace(day=1))

    def ensure():
        nonlocal monthly
        monthly = "unconfirmed"  # a subsequent failure does not prove no create
        result = ensure_periodic_note(store, fence, target, enabled=True, qualified_scope=create_scope,
                                      transport_factory=periodic_factory, proof=proof,
                                      window_open=lambda: jst_today() == today)
        monthly = result.status
        if monthly not in ("preserved", "created_verified", "reconciled") or result.observed is None:
            raise _Blocked("monthly_prerequisite_conflict" if monthly == "conflict" else "monthly_prerequisite_unconfirmed")
        return result.observed.file_scope_sha256

    posting = _operate(store, fence, month, proof, read_factory, today=today, automatic=True,
                       qualified_scope=qualified_scope, write_factory=write_factory,
                       quote_source=quote_source, jst_today=jst_today, prepare_monthly=ensure)
    return SubscriptionSyncResult(monthly, posting)
