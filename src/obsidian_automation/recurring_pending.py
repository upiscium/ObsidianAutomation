"""Bounded readback-only recovery of durable recurring create intents."""
from __future__ import annotations

from datetime import date
from hashlib import sha256
import re
import time

from . import vault_root_dav_verifier as dav
from .periodic_create_journal import PendingCreates
from .periodic_note_dav import PinnedNoteVault
from .periodic_notes import PeriodicNoteError
from .recurring_inventory_dav import InventoryView
from .recurring_task_create import reconcile_recurring_task
from .recurring_task_plans import TASK_ROOT, RecurringTarget
from .vault_root_dav_fixture import _Blocked

_DEST = re.compile(r"([0-9]{8})-R-(rct_[A-Za-z0-9-]+)\.md\Z")
_LIMIT = 8


def recover_pending_recurring(store, fence, *, today: date, proof, read_factory):
    """Reconcile no more than eight pre-existing recurring intents; never creates."""
    if type(today) is not date or today.year < 100:
        return "blocked", "invalid_today", 0
    if type(proof) is not dav.ProviderProof or not proof.all_verified():
        return "blocked", "inventory_provider_unverified", 0
    reconciled = 0
    try:
        with fence.quiesced() as busy:
            if busy is not False:
                return "blocked", "jobs_busy", 0
            scope = PinnedNoteVault(store)
            journal = PendingCreates(store.state)
            rows = journal.recurring(_LIMIT + 1)
            if not rows:
                return "none", "no_recurring_intents", 0
            deadline = time.monotonic() + 45
            for digest, occurrence, intent in rows[:_LIMIT]:
                if not -1 <= (occurrence - today).days <= 90:
                    return "limited", "occurrence_outside_recovery_window", reconciled
                if time.monotonic() >= deadline:
                    return "limited", "recurring_intent_limit", reconciled
                view = InventoryView(store, read_factory, proof, scope=scope, deadline=deadline)
                root = view.directory(view.root, TASK_ROOT)
                folder = view.directory(root, f"{occurrence.year:04d}/{occurrence.month:02d}")
                candidates = []
                for name, row in view.listing(*folder).children.items():
                    match = _DEST.fullmatch(name)
                    if match and match.group(1) == occurrence.isoformat().replace("-", "") and row.kind == "file":
                        if sha256(match.group(2).lower().encode("ascii")).hexdigest() == digest:
                            view.local_child(folder, name, row)
                            candidates.append(match.group(2))
                view.checkpoint()
                if len(candidates) != 1:
                    return "unconfirmed", "pending_target_missing_or_ambiguous", reconciled
                target = RecurringTarget(candidates[0], occurrence)
                result = reconcile_recurring_task(store, fence, target, proof=proof, read_factory=read_factory,
                                                  expected_intent=intent)
                if result.status != "reconciled":
                    return result.status, result.reason, reconciled
                reconciled += 1
            if len(rows) > _LIMIT or journal.recurring(1):
                return "limited", "recurring_intent_limit", reconciled
            return "recovery_only", "pending_intents_reconciled", reconciled
    except _Blocked as err:
        return "unconfirmed", err.code, reconciled
    except PeriodicNoteError as err:
        return "unconfirmed", str(err), reconciled
    except (ValueError, OSError, dav.DavTransportError):
        return "unconfirmed", "recurring_recovery_unavailable", reconciled
