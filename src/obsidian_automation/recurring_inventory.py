"""Internal read-only #596 discovery and destination observation. Not a Job/Writer."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Literal

from . import vault_root_dav_verifier as dav
from .periodic_notes import PeriodicNoteError
from .recurring_frontmatter import RecurringFrontmatterError, read_task_frontmatter
from .recurring_inventory_dav import InventoryView, RecurringReadTransport, TEMPLATE
from .recurring_occurrences import RecurringPlanError
from .recurring_task_plans import TASK_ROOT, PlannedRecurringTask, plan_recurring_tasks
from .vault_root_dav_fixture import _Blocked


@dataclass(frozen=True, slots=True)
class DestinationObservation:
    path: str  # logical, not a user-supplied or reusable DAV target
    state: Literal["absent", "existing_task", "conflict"]


@dataclass(frozen=True, slots=True)
class RecurringDiscovery:
    status: Literal["ready", "conflict", "blocked"]
    reason: str
    definition_count: int | None = None
    destinations: tuple[DestinationObservation, ...] = ()
    candidates: tuple[PlannedRecurringTask, ...] = field(default=(), repr=False)
    _input_digest: str | None = field(default=None, repr=False)


def _definitions(view, task):
    return view.definitions(view.directory(task, "Recurring"), note_type="recurring-task", parser=read_task_frontmatter)


def _template(view):
    mapping = view.scope.mapping
    system = view.directory(view.root, mapping.roles["system"])
    if mapping.role_ids and system[1].resource_id != mapping.role_ids["system"]:
        raise _Blocked("system_identity_changed")
    relative, _, name = TEMPLATE.rpartition("/")
    parent = view.directory(system, relative)
    member = view.member(parent, name)
    if member is None:
        return b""  # existing planner refuses this if any template bytes are needed
    return view.read(member)


@dataclass(frozen=True, slots=True)
class _DestinationSlot:
    parent: tuple[str, dav._Row]
    chain: tuple[str, ...]  # Task root through the last observed parent, inclusive
    level: int              # first missing/non-directory component, or the leaf (3)
    member: tuple[str, dav._Row] | None


def _locate(view, task, path):
    root, year, month, name = path.split("/")
    if root != TASK_ROOT:
        raise _Blocked("task_scope_unverified")
    parent = task
    chain = (task[1].resource_id,)
    for level, part in enumerate((year, month), 1):
        member = view.member(parent, part)
        if member is None or member[1].kind != "directory":
            return _DestinationSlot(parent, chain, level, member)
        parent = member
        chain += (member[1].resource_id,)
    return _DestinationSlot(parent, chain, 3, view.member(parent, name))


def _destination(view, task, plan, *, require_writable=False):
    slot = _locate(view, task, plan.path)
    if slot.member is None:
        if require_writable and not slot.parent[1].writable:
            raise _Blocked("recurring_parent_not_writable")
        return "absent"
    if slot.level != 3 or slot.member[1].kind != "file":
        return "conflict"
    data = view.read(slot.member)  # HTTP/access/framing errors are unknown, not absence
    try:
        return "existing_task" if read_task_frontmatter(data).get("type") == "task" else "conflict"
    except RecurringFrontmatterError:
        return "conflict"  # complete bytes, but cannot confirm a canonical Task


def _inspect_inventory(view, task, today, expected_digest=None, *, require_writable=False):
    """One complete pass, under the caller's existing fence; never mutates the Vault."""
    definitions = _definitions(view, task)
    template = _template(view) if any(d.get("enabled") is True for d in definitions.values()) else b""
    view.checkpoint()  # complete inventory *before* calling the existing batch planner
    digest = view.input_digest(today)
    if expected_digest is not None and digest != expected_digest:
        return RecurringDiscovery("blocked", "recurring_inputs_changed")
    plans = plan_recurring_tasks(definitions, today=today, task_template=template)
    observed = tuple(DestinationObservation(p.path, _destination(view, task, p, require_writable=require_writable)) for p in plans)
    view.checkpoint()  # include destination observations, never release a partially checked batch
    if any(d.state == "conflict" for d in observed):
        return RecurringDiscovery("conflict", "destination_conflict", len(definitions), observed)
    missing = tuple(p for p, d in zip(plans, observed, strict=True) if d.state == "absent")
    return RecurringDiscovery("ready", "indexed_inventory_checked", len(definitions), observed, missing, digest)


def discover_recurring_tasks(store, fence, *, today: date, proof=dav.CURRENT_PROVIDER_PROOF,
                              transport_factory=RecurringReadTransport,
                              previous: RecurringDiscovery | None = None, require_writable=False) -> RecurringDiscovery:
    """Classify a fresh, bounded *indexed* view. No partial or authorized create plan.

    To recheck, pass an earlier ready result. Its digest can veto a changed
    source, but none of its paths, bytes or claims of absence are reused.
    """
    if type(today) is not date or today.year < 100:
        return RecurringDiscovery("blocked", "invalid_today")
    if previous is not None and (type(previous) is not RecurringDiscovery
                                 or previous.status != "ready" or not previous._input_digest):
        return RecurringDiscovery("blocked", "no_ready_inventory")
    try:
        with fence.quiesced() as busy:
            if busy is not False:
                return RecurringDiscovery("blocked", "jobs_busy")
            view = InventoryView(store, transport_factory, proof)
            task = view.directory(view.root, TASK_ROOT)
            return _inspect_inventory(view, task, today, previous._input_digest if previous else None,
                                      require_writable=require_writable)
    except _Blocked as err:
        return RecurringDiscovery("blocked", err.code)
    except (RecurringFrontmatterError, RecurringPlanError, PeriodicNoteError) as err:
        return RecurringDiscovery("blocked", str(err))
    except (ValueError, OSError, dav.DavTransportError):
        return RecurringDiscovery("blocked", "inventory_unavailable")
