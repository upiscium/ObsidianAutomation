"""Read-only recurring occurrence preview; never creates or recovers intents."""
from __future__ import annotations

from .note_job_schedule import _binding_of, _source, utc_now
from .periodic_note_dav import PinnedNoteVault
from .periodic_notes import PeriodicNoteError, periodic_targets
from .preview_pending import observe_recurring_pending
from .recurring_inventory import discover_recurring_tasks
from .recurring_inventory_dav import InventoryView, RecurringReadTransport
from .recurring_occurrences import RecurringPlanError
from .vault_root_dav_fixture import _Blocked
from .vault_root_dav_verifier import CURRENT_PROVIDER_PROOF, DavTransportError, ProviderProof

BLOCKED_REASONS = frozenset((
    "pending_recurring_intent", "jobs_busy", "date_changed", "source_unavailable",
    "preview_intent_state_unavailable", "inventory_unverified", "preview_inputs_changed",
    "duplicate_recurring_uid", "destination_conflict", "inventory_provider_unverified",
    "preview_unavailable", "task_template_revision_mismatch", "recurring_parent_not_writable",
))


class RecurringPreview:
    """Startup-bound, write-free plan summary."""

    def __init__(self, store, fence, *, clock=utc_now, proof=CURRENT_PROVIDER_PROOF,
                 read_factory=RecurringReadTransport):
        self._store, self._fence, self._clock = store, fence, clock
        self._proof, self._factory = proof, read_factory
        self._binding = _source(store)

    @staticmethod
    def accepts_scope(vault):
        try:
            InventoryView.require_scope(vault)
            return True
        except _Blocked:
            return False

    def observe(self):
        today = periodic_targets(self._clock())[0].day  # same aware JST civil-day contract as the scheduler
        if today.year < 100:
            raise ValueError("invalid_recurring_clock")
        result = {"date_jst": today.isoformat(), "status": "preview_blocked",
                  "reason": "preview_unavailable", "candidates": None, "existing": None}
        try:
            with self._fence.try_quiesced() as busy:
                if busy is not False:
                    return {**result, "reason": "jobs_busy"}
                if self._binding is None:
                    return {**result, "reason": "source_unavailable"}
                scope = PinnedNoteVault(self._store)
                if _binding_of(scope) != self._binding:
                    return {**result, "reason": "source_unavailable"}
                if type(self._proof) is not ProviderProof or not self._proof.all_verified():
                    return {**result, "reason": "inventory_provider_unverified"}
                before = observe_recurring_pending(self._store.state)
                if before.recurring_pending:
                    return {**result, "reason": "pending_recurring_intent"}
                discovery = discover_recurring_tasks(self._store, self._fence, today=today,
                                                     proof=self._proof, transport_factory=self._factory,
                                                     require_writable=True)
                after = observe_recurring_pending(self._store.state)
                if after != before:
                    return {**result, "reason": "preview_inputs_changed"}
                if _source(self._store) != self._binding:
                    return {**result, "reason": "source_unavailable"}
                if periodic_targets(self._clock())[0].day != today:
                    return {**result, "reason": "date_changed"}
                if discovery.status != "ready":
                    reason = discovery.reason if discovery.reason in BLOCKED_REASONS else "inventory_unverified"
                    return {**result, "reason": reason}
                existing = sum(d.state == "existing_task" for d in discovery.destinations)
                candidates = len(discovery.candidates)
                if candidates + existing != len(discovery.destinations) or candidates + existing > 2048:
                    return {**result, "reason": "inventory_unverified"}
                return {**result, "status": "preview_ready", "reason": "current_occurrences_planned",
                        "candidates": candidates, "existing": existing}
        except _Blocked:
            reason = "inventory_unverified"
        except PeriodicNoteError as err:
            reason = ("preview_intent_state_unavailable" if str(err) == "preview_intent_state_unavailable"
                      else "source_unavailable" if str(err) == "active_vault_unverified" else "preview_unavailable")
        except (ValueError, OSError, DavTransportError, RecurringPlanError):
            reason = "preview_unavailable"
        return {**result, "reason": reason if reason in BLOCKED_REASONS else "preview_unavailable"}
