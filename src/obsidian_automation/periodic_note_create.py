"""Create one Daily/Monthly note from the reviewed template, or reconcile a prior attempt."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
from typing import Callable

from .periodic_create_journal import PendingCreates
from .periodic_note_dav import PeriodicDavTransport, PeriodicVault, QualifiedCreateScope, file_scope_digest
from .periodic_notes import PeriodicNoteError, PeriodicTarget, plan_periodic_note
from .subscription_journal import PendingPostings
from .subscription_plans import SubscriptionMonth
from .vault_bindings import BindingsError
from .vault_root_dav_verifier import CURRENT_PROVIDER_PROOF, DavTransportError


@dataclass(frozen=True)
class ObservedPeriodicFile:
    """In-process identity for a dependent Job, never part of a public receipt."""
    scope_sha256: str
    resource_id: str
    etag: str
    file_scope_sha256: str  # same file/ancestry/share as the dependent writer's independent walk


@dataclass(frozen=True)
class PeriodicCreateResult:
    # preserved: the initial observation found a regular note; no write initiated.
    # reconciled: verified bytes, *not* proof of who created them.
    status: str
    reason: str
    put_status: int | None = None
    verified_sha256: str | None = None
    observed: ObservedPeriodicFile | None = field(default=None, repr=False)


def _observed(vault, parent, row):
    relative = f"{vault.folders[vault.target.role]}/{vault.target.note_path}"
    return ObservedPeriodicFile(vault.scope_digest(parent), row.resource_id, row.etag,
                               file_scope_digest(vault, parent.ancestry, relative, row))


def _readback(vault, journal, intent, put_status=None):
    parent, row, _ = vault.destination()
    if parent is None or vault.scope_digest(parent) != intent.scope_sha256:
        return PeriodicCreateResult("unconfirmed", "pending_scope_changed", put_status)
    if row is None:
        return PeriodicCreateResult("unconfirmed", "not_observed", put_status)
    leaf = vault.target.note_path.rsplit("/", 1)[1]
    content = vault.dav.read_file(vault.href(parent, leaf), row.etag)
    if sha256(content).hexdigest() != intent.content_sha256:
        return PeriodicCreateResult("conflict", "different_content", put_status)
    # Same object and ETag after the verified GET, still in the same scope.
    again, after, _ = vault.destination()
    if again != parent or after is None or (after.resource_id, after.etag) != (row.resource_id, row.etag):
        return PeriodicCreateResult("unconfirmed", "readback_changed", put_status)
    journal.verified(vault.target, intent)
    verified = "created_verified" if put_status == 201 else "reconciled"
    return PeriodicCreateResult(verified, "matching_readback", put_status, intent.content_sha256,
                                _observed(vault, again, after))


def ensure_periodic_note(store, fence, target: PeriodicTarget, *, enabled: bool = False,
                         qualified_scope: QualifiedCreateScope | None = None,
                         transport_factory=PeriodicDavTransport, proof=CURRENT_PROVIDER_PROOF,
                         window_open: Callable[[], bool] | None = None) -> PeriodicCreateResult:
    """Internal Job entry, not a public Writer or a CLI accepting paths/credentials.

    Caller provides the same local Job fence used by Vault root/mapping and
    connection changes. Only a real, enrolled, currently pinned scope admits
    effects; no browser plan, bytes, URL, or `verified=True` argument.
    """
    if enabled is not True:
        return PeriodicCreateResult("blocked", "disabled")
    if (type(target) is not PeriodicTarget or type(target.role) is not str
            or target.role not in ("daily", "monthly") or type(target.day) is not date
            or (target.role == "monthly" and target.day.day != 1)):
        return PeriodicCreateResult("blocked", "invalid_target")
    pending = None
    status = None
    try:
        with fence.quiesced() as busy:
            if busy is not False:
                return PeriodicCreateResult("blocked", "jobs_busy")
            journal = PendingCreates(store.state)
            pending = journal.get(target)
            vault = PeriodicVault(store, target, factory=transport_factory, proof=proof,
                                  qualified_scope=qualified_scope, window_open=window_open)
            if pending is not None:
                return _readback(vault, journal, pending)
            parent, row, _ = vault.destination()
            if (target.role == "monthly" and row is None
                    and PendingPostings(store.state).get(SubscriptionMonth(target.title)) is not None):
                # The independent Periodic schedule must not replace a
                # missing Monthly while an append on the original is unknown.
                return PeriodicCreateResult("blocked", "monthly_posting_pending")
            plan = plan_periodic_note(target, observed_kind="file" if row is not None else "absent",
                                      read_system_template=vault.read_template)
            if plan.action == "preserve":
                return PeriodicCreateResult("preserved", "existing_note", observed=_observed(vault, parent, row))
            vault.require_create_scope()
            parent, row, _ = vault.destination(make_dates=True)
            if parent is None or plan.content is None:
                raise PeriodicNoteError("creation_scope_unavailable")
            if row is not None:
                # The note arrived while we fetched the template/prepared the
                # folders. Do not manufacture an intent to inspect its bytes.
                pending = journal.get(target)
                if pending is None:
                    return PeriodicCreateResult("preserved", "existing_note", observed=_observed(vault, parent, row))
                return _readback(vault, journal, pending)
            pending, owner = journal.arm(target, vault.scope_digest(parent), sha256(plan.content).hexdigest())
            if not owner:
                return _readback(vault, journal, pending)
            # An intent, including an intent left by a crash, is NOT permission
            # to retry a PUT. Only this first claimant ever sends it.
            again, row, tag = vault.destination()
            if again != parent or row is not None or journal.get(target) != pending:
                return _readback(vault, journal, pending)
            try:
                status = vault.create_note(parent, plan.content, tag)
            except DavTransportError:
                pass  # response loss, timeout etc.: state unknown, read only
            if status not in (None, 201, 412) and not (500 <= status < 600):
                return PeriodicCreateResult("unconfirmed", "put_rejected", status)
            return _readback(vault, journal, pending, status)
    except (PeriodicNoteError, BindingsError, DavTransportError, OSError, ValueError) as err:
        # Only diagnostics generated by our scope/plan/journal are UI-safe.
        reason = str(err) if type(err) is PeriodicNoteError else "verification_unavailable"
        return PeriodicCreateResult("unconfirmed" if pending else "blocked", reason, status)
