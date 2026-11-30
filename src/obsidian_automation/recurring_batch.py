"""One bounded automatic Recurring pass. Never execute cached paths or note bytes."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import time

from .periodic_note_dav import PinnedNoteVault
from .recurring_create_dav import QualifiedRecurringCreateScope, RecurringCreateTransport
from .recurring_inventory import discover_recurring_tasks
from .recurring_inventory_dav import RecurringReadTransport
from .recurring_pending import recover_pending_recurring
from .recurring_task_create import _today, ensure_recurring_task
from .recurring_task_plans import RecurringTarget
from .vault_root_dav_verifier import CURRENT_PROVIDER_PROOF, ProviderProof

MAX_DISPATCH = 8  # occurrences, not directories, requests or definitions
_START_BUDGET_S = 45


@dataclass(frozen=True, slots=True)
class RecurringBatchResult:
    status: str
    reason: str
    planned: int | None = None  # no current inventory is claimed for readback-only recovery
    preserved: int = 0
    created: int = 0
    reconciled: int = 0


def run_recurring_batch(store, fence, *, today: date, enabled=False, qualified_scope=None,
                        proof=CURRENT_PROVIDER_PROOF, read_factory=RecurringReadTransport,
                        create_factory=RecurringCreateTransport, jst_today=_today) -> RecurringBatchResult:
    if enabled is not True:
        return RecurringBatchResult("blocked", "disabled")
    if type(proof) is not ProviderProof or not proof.all_verified():
        return RecurringBatchResult("blocked", "inventory_provider_unverified")
    if type(today) is not date or today.year < 100:
        return RecurringBatchResult("blocked", "invalid_today")
    planned = None
    preserved = created = reconciled = 0

    def result(status, reason):
        return RecurringBatchResult(status, reason, planned, preserved, created, reconciled)

    try:
        with fence.quiesced() as busy:
            if busy is not False:
                return result("blocked", "jobs_busy")
            scope = PinnedNoteVault(store)
            if jst_today() != today:
                return result("blocked", "recurring_window_expired")
            recovery, reason, reconciled = recover_pending_recurring(
                store, fence, today=today, proof=proof, read_factory=read_factory)
            if recovery != "none":
                return result(recovery, reason)  # never start new creates in a recovery pass
            if (type(qualified_scope) is not QualifiedRecurringCreateScope or qualified_scope !=
                    QualifiedRecurringCreateScope(scope.source, scope.container, scope.pin.chain)):
                return result("blocked", "recurring_create_unqualified")
            scope.current()
            deadline = time.monotonic() + _START_BUDGET_S
            discovery = discover_recurring_tasks(store, fence, today=today, proof=proof, transport_factory=read_factory)
            if discovery.status != "ready":
                return result(discovery.status, discovery.reason)
            planned = len(discovery.destinations)
            preserved = sum(d.state == "existing_task" for d in discovery.destinations)
            for index, candidate in enumerate(discovery.candidates):
                if jst_today() != today:
                    return result("blocked", "recurring_window_expired")
                if index >= MAX_DISPATCH or time.monotonic() >= deadline:
                    return result("limited", "current_work_remaining")
                scope.current()
                # Pass only a validated logical target and a change veto. The
                # writer reopens inputs and destinations before EVERY mutation.
                item = ensure_recurring_task(
                    store, fence, RecurringTarget(candidate.uid, candidate.occurrence),
                    today=today, enabled=True, previous=discovery, qualified_scope=qualified_scope,
                    proof=proof, read_factory=read_factory, create_factory=create_factory, jst_today=jst_today)
                if item.status == "created_verified":
                    created += 1
                elif item.status == "reconciled":
                    reconciled += 1
                elif item.status == "preserved":
                    preserved += 1
                else:
                    state = item.status if item.status in ("conflict", "unconfirmed") else "blocked"
                    return result(state, item.reason)  # earlier verified Tasks are not rolled back
            return result("complete", "current_occurrences_checked")
    except Exception:
        # May follow remote effects or a partially completed batch; never
        # turn a lost receipt into either success or a new create.
        return result("unconfirmed", "recurring_batch_unavailable")
