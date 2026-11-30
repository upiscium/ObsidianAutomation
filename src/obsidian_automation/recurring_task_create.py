"""#596: ensure one planned UID/occurrence; no scheduler, upload API or production issuer."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
import json
import re
import time
from zoneinfo import ZoneInfo

from . import vault_root_dav_verifier as dav
from .periodic_create_journal import PendingCreate, PendingCreates
from .periodic_note_dav import PinnedNoteVault
from .periodic_notes import PeriodicNoteError
from .recurring_create_dav import QualifiedRecurringCreateScope, RecurringCreateTransport
from .recurring_frontmatter import RecurringFrontmatterError, read_task_frontmatter
from .recurring_inventory import RecurringDiscovery, _inspect_inventory, _locate
from .recurring_inventory_dav import InventoryView, MAX_FILE, RecurringReadTransport
from .recurring_occurrences import RecurringPlanError
from .recurring_task_plans import TASK_ROOT, RecurringTarget
from .vault_root_dav_fixture import _Blocked

_BUDGET_S = 45  # one baseline, then at most year MKCOL, month MKCOL and note PUT


@dataclass(frozen=True, slots=True)
class RecurringCreateResult:
    status: str
    reason: str
    put_status: int | None = None


def _today():
    return datetime.now(ZoneInfo("Asia/Tokyo")).date()


def _scope_digest(view, slot, target):
    # Compare stable namespace/ancestry, not a process revision, a content
    # ETag, or the registry digest. Even if the definition is now disabled,
    # an old PUT must still be reconcilable against its *original* bytes.
    scope = view.scope
    key = (scope.source, scope.account.instance_id, scope.container, slot.parent[0],
           view.observed_ancestry(slot.parent[0]), target.path)
    return sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()


def _readback(store, scope, factory, proof, target, journal, intent, status):
    view = InventoryView(store, factory, proof, scope=scope)
    slot = _locate(view, view.directory(view.root, TASK_ROOT), target.path)
    if slot.level != 3 or _scope_digest(view, slot, target) != intent.scope_sha256:
        return RecurringCreateResult("unconfirmed", "pending_scope_changed", status)
    if slot.member is None:
        view.checkpoint()
        return RecurringCreateResult("unconfirmed", "not_observed", status)
    if slot.member[1].kind != "file":
        view.checkpoint()
        return RecurringCreateResult("conflict", "destination_not_a_file", status)
    content = view.read(slot.member)  # strong If-Match, complete representation, same returned ETag
    view.checkpoint()  # including root/parent identities, member ID and file ETag after GET
    if sha256(content).hexdigest() != intent.content_sha256:
        return RecurringCreateResult("conflict", "different_content", status)
    journal.verified(target, intent)
    return RecurringCreateResult("created_verified" if status == 201 else "reconciled", "matching_readback", status)


def _admit(view, slot, today, jst_today):
    # Use the tag from the view that witnessed absence, not a newer tag
    # acquired independently. Rewalk even after arming the durable intent.
    parent = view.listing(*slot.parent).parent
    if not parent.writable:
        raise _Blocked("recurring_parent_not_writable")
    view.checkpoint()
    timeout = view._charge()
    current = jst_today()
    if type(current) is not date or current != today:
        raise _Blocked("recurring_window_expired")
    return {"parent_tag": parent.etag, "timeout": timeout}


def ensure_recurring_task(store, fence, target: RecurringTarget, *, today: date, enabled=False,
                          previous: RecurringDiscovery | None = None,
                          qualified_scope: QualifiedRecurringCreateScope | None = None,
                          proof=dav.CURRENT_PROVIDER_PROOF, read_factory=RecurringReadTransport,
                          create_factory=RecurringCreateTransport, jst_today=_today) -> RecurringCreateResult:
    """One logical target, no paths or note bytes supplied by the caller.

    A previous discovery is only a change veto. While enabled, a pending
    intent takes the independent readback-only path; it is never a retry
    ticket. Off does no I/O; explicit recovery is available separately.
    """
    if enabled is not True:
        return RecurringCreateResult("blocked", "disabled")
    if type(today) is not date or today.year < 100:
        return RecurringCreateResult("blocked", "invalid_today")
    return _operate(store, fence, target, proof, read_factory, today=today, previous=previous,
                    qualified_scope=qualified_scope, create_factory=create_factory, jst_today=jst_today)


def reconcile_recurring_task(store, fence, target: RecurringTarget, *, proof=dav.CURRENT_PROVIDER_PROOF,
                             read_factory=RecurringReadTransport, expected_intent: PendingCreate | None = None
                             ) -> RecurringCreateResult:
    """Explicit recovery, also usable with new creates disabled. No writer or PUT plan."""
    return _operate(store, fence, target, proof, read_factory, expected_intent=expected_intent)


def _operate(store, fence, target, proof, read_factory, *, today=None, previous=None,
             qualified_scope=None, create_factory=None, jst_today=None, expected_intent=None):
    if type(proof) is not dav.ProviderProof or not proof.all_verified():
        return RecurringCreateResult("blocked", "inventory_provider_unverified")
    if type(target) is not RecurringTarget:
        return RecurringCreateResult("blocked", "invalid_recurring_target")
    intent = status = None
    try:
        target = RecurringTarget(target.uid, target.occurrence)
        with fence.quiesced() as busy:
            if busy is not False:
                return RecurringCreateResult("blocked", "jobs_busy")
            scope = PinnedNoteVault(store)
            journal = PendingCreates(store.state)
            intent = journal.get(target)
            if expected_intent is not None and (type(expected_intent) is not PendingCreate or intent != expected_intent):
                return RecurringCreateResult("unconfirmed", "recurring_intent_changed")
            if intent is not None:
                return _readback(store, scope, read_factory, proof, target, journal, intent, None)
            if today is None:
                return RecurringCreateResult("no_pending", "no_pending_intent")
            if (type(qualified_scope) is not QualifiedRecurringCreateScope
                    or qualified_scope != QualifiedRecurringCreateScope(scope.source, scope.container, scope.pin.chain)):
                return RecurringCreateResult("blocked", "recurring_create_unqualified")
            if previous is not None and (type(previous) is not RecurringDiscovery or previous.status != "ready"
                    or type(previous._input_digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", previous._input_digest)):
                return RecurringCreateResult("blocked", "no_ready_inventory")
            digest = previous._input_digest if previous is not None else None
            deadline = time.monotonic() + _BUDGET_S
            writer = None
            chain = ()
            last_mkdir = 0
            for attempt in range(4):
                view = InventoryView(store, read_factory, proof, scope=scope, deadline=deadline)
                task = view.directory(view.root, TASK_ROOT)
                batch = _inspect_inventory(view, task, today, digest)
                if batch.status != "ready":
                    return RecurringCreateResult(batch.status, batch.reason)
                digest = batch._input_digest
                if not any(d.path == target.path for d in batch.destinations):
                    return RecurringCreateResult("not_planned", "no_current_occurrence")
                slot = _locate(view, task, target.path)
                if slot.chain[:len(chain)] != chain:
                    raise _Blocked("destination_ancestry_changed")
                chain = slot.chain
                if slot.member is not None:  # classified by that same checked batch
                    return RecurringCreateResult("preserved", "existing_task")
                plan = next(p for p in batch.candidates if p.path == target.path)
                if len(plan.content) > MAX_FILE:
                    raise _Blocked("task_exceeds_readback_limit")
                if read_task_frontmatter(plan.content).get("type") != "task":
                    raise _Blocked("unclassifiable_recurring_output")
                if not attempt:
                    continue  # start an independent full admission pass, even without a preview
                if writer is None:
                    writer = create_factory(scope._saved, target)
                if slot.level < 3:
                    if slot.level <= last_mkdir:
                        return RecurringCreateResult("unconfirmed", "date_folder_not_observed")
                    last_mkdir = slot.level
                    guards = _admit(view, slot, today, jst_today)
                    try:
                        code = writer.create_date_folder(slot.level, **guards)
                    except dav.DavTransportError:
                        code = None
                    if code not in (None, 201, 405, 412) and not 500 <= code < 600:
                        return RecurringCreateResult("unconfirmed", "date_folder_rejected")
                    continue  # independently re-plan and verify the folder; never replay this MKCOL here
                if not slot.parent[1].writable:
                    raise _Blocked("recurring_parent_not_writable")
                if jst_today() != today:
                    raise _Blocked("recurring_window_expired")
                intent, owner = journal.arm(target, _scope_digest(view, slot, target), sha256(plan.content).hexdigest())
                if owner:
                    if journal.get(target) != intent:
                        raise _Blocked("recurring_intent_changed")
                    guards = _admit(view, slot, today, jst_today)
                    try:
                        status = writer.create_task(plan.content, **guards)
                    except dav.DavTransportError:
                        pass  # no response: read back, never send this PUT again
                    if status not in (None, 201, 412) and not 500 <= status < 600:
                        return RecurringCreateResult("unconfirmed", "put_rejected", status)
                return _readback(store, scope, read_factory, proof, target, journal, intent, status)
            return RecurringCreateResult("unconfirmed", "date_folder_unverified")
    except _Blocked as err:
        reason = err.code
    except (RecurringPlanError, RecurringFrontmatterError, PeriodicNoteError) as err:
        reason = str(err)
    except (ValueError, OSError, dav.DavTransportError):
        reason = "verification_unavailable"
    return RecurringCreateResult("unconfirmed" if intent else "blocked", reason, status)
