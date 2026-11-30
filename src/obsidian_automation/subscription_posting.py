"""#596: one conditional Subscription batch against one *existing* Monthly note."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
import time
from zoneinfo import ZoneInfo

from . import vault_root_dav_verifier as dav
from .periodic_note_dav import MONTHLY, PinnedNoteVault, file_scope_digest
from .periodic_notes import PeriodicNoteError
from .recurring_frontmatter import RecurringFrontmatterError, read_subscription_frontmatter
from .recurring_inventory_dav import InventoryView, MAX_FILE
from .subscription_dav import QualifiedSubscriptionScope, SubscriptionReadTransport, SubscriptionWriteTransport
from .subscription_evidence import classify_entries, planned_entries
from .subscription_journal import PendingPostings
from .subscription_plans import MAX_MONTHLY_BYTES, REGISTRY_ROOT, SubscriptionMonth, plan_subscription_postings
from .subscription_rules import SubscriptionPlanError
from .vault_root_dav_fixture import _Blocked


@dataclass(frozen=True, slots=True)
class SubscriptionPostingResult:
    status: str
    reason: str
    verified_count: int = 0  # observed entries, not necessarily attributable to this invocation
    put_status: int | None = None


def _today():
    return datetime.now(ZoneInfo("Asia/Tokyo")).date()


class _BillingView(InventoryView):
    reserved = (REGISTRY_ROOT, MONTHLY)
    collision_reason = "subscription_scope_collision"

    def __init__(self, store, factory, proof, *, scope, target, deadline=None):
        self.target = target
        super().__init__(store, factory, proof, scope=scope, deadline=deadline)

    def _transport(self, factory):
        return factory(self.scope._saved, self.target)

    def _read_limit(self, relative):
        return MAX_MONTHLY_BYTES if relative == self.target.path else MAX_FILE

    def registry(self):
        return self.definitions(self.directory(self.root, REGISTRY_ROOT),
                                note_type="subscription", parser=read_subscription_frontmatter)

    def monthly(self, expected_scope=None):
        relative, _, leaf = self.target.path.rpartition("/")
        parent = self.directory(self.root, relative)
        member = self.member(parent, leaf)
        if member is None or member[1].kind != "file":
            raise _Blocked("monthly_not_a_regular_file")
        row = member[1]
        scope_digest = file_scope_digest(self.scope, self.observed_ancestry(parent[0]), self.target.path, row)
        if expected_scope is not None and scope_digest != expected_scope:
            raise _Blocked("monthly_identity_changed")
        return scope_digest, self.listing(*parent).parent.etag, row, self.read(member)


def _readback(store, scope, read_factory, proof, month, journal, intent, status):
    # Never fetch registry/FX or regenerate an intent's bytes. Observe the
    # same existing file (including share ancestry) with its *current* ETag.
    view = _BillingView(store, read_factory, proof, target=month, scope=scope)
    _, _, _, body = view.monthly(intent.scope_sha256)
    digest = sha256(body).hexdigest()
    exact = digest == intent.content_sha256
    entries = "matching" if exact else classify_entries(body, month, intent.entries)
    view.checkpoint()  # pins, collection rows and Monthly ID/version still match after the GET
    if entries == "matching":
        journal.finish(month, intent)
        posted = exact and status in (200, 204)
        return SubscriptionPostingResult("posted_verified" if posted else "reconciled",
                                         "matching_readback" if exact else "matching_expense_lines",
                                         len(intent.entries), status)
    if entries == "absent" and status == 412:
        # This invocation saw a definitive precondition refusal AND no
        # intended key in a stable, valid Monthly. Only a NEW run may replan.
        # A lost response/restart does NOT qualify for this branch.
        journal.finish(month, intent)
        return SubscriptionPostingResult("precondition_failed", "fresh_plan_required", put_status=status)
    if entries == "conflict":
        return SubscriptionPostingResult("conflict", "partial_or_different_postings", put_status=status)
    reason = "original_body_observed" if digest == intent.before_sha256 else "postings_not_observed"
    return SubscriptionPostingResult("unconfirmed", reason, put_status=status)


def post_subscriptions(store, fence, *, today: date, target_month=None, automatic=True, enabled=False,
                       qualified_scope: QualifiedSubscriptionScope | None = None, proof=dav.CURRENT_PROVIDER_PROOF,
                       read_factory=SubscriptionReadTransport, write_factory=SubscriptionWriteTransport,
                       quote_source=None, jst_today=_today) -> SubscriptionPostingResult:
    """Internal job boundary. No path, definitions, plan or desired bytes from the caller.

    quote_source, if configured, is trusted server code returning the fixed USD/JPY
    response for this JST date. It is never called during pending reconciliation.
    """
    if enabled is not True:
        return SubscriptionPostingResult("blocked", "disabled")
    try:
        month = SubscriptionMonth.select(today=today, target_month=target_month, automatic=automatic)
    except SubscriptionPlanError as err:
        return SubscriptionPostingResult("blocked", str(err))
    return _operate(store, fence, month, proof, read_factory, today=today, automatic=automatic,
                    qualified_scope=qualified_scope, write_factory=write_factory,
                    quote_source=quote_source, jst_today=jst_today)


def reconcile_subscription_posting(store, fence, month: SubscriptionMonth, *, proof=dav.CURRENT_PROVIDER_PROOF,
                                   read_factory=SubscriptionReadTransport) -> SubscriptionPostingResult:
    """Read-only at the DAV edge, even if new postings are disabled."""
    return _operate(store, fence, month, proof, read_factory)


def _operate(store, fence, month, proof, read_factory, *, today=None, automatic=None,
             qualified_scope=None, write_factory=None, quote_source=None, jst_today=None, prepare_monthly=None):
    if type(proof) is not dav.ProviderProof or not proof.all_verified():
        return SubscriptionPostingResult("blocked", "inventory_provider_unverified")
    if type(month) is not SubscriptionMonth:
        return SubscriptionPostingResult("blocked", "invalid_target_month")
    intent = status = None
    try:
        month = SubscriptionMonth(month.label)
        with fence.quiesced() as busy:
            if busy is not False:
                return SubscriptionPostingResult("blocked", "jobs_busy")
            scope = PinnedNoteVault(store)
            journal = PendingPostings(store.state)
            intent = journal.get(month)
            if intent is not None:
                return _readback(store, scope, read_factory, proof, month, journal, intent, None)
            if today is None:
                return SubscriptionPostingResult("no_pending", "no_pending_intent")
            if (type(qualified_scope) is not QualifiedSubscriptionScope
                    or qualified_scope != QualifiedSubscriptionScope(scope.source, scope.container, scope.pin.chain)):
                return SubscriptionPostingResult("blocked", "subscription_update_unqualified")
            current = jst_today()
            if type(current) is not date or current != today:
                raise _Blocked("subscription_window_expired")
            # A scheduled run may require a Monthly create. Never even run
            # that prerequisite on a pending append, or without append authority.
            note_scope = None
            if prepare_monthly is not None:
                _BillingView.require_scope(scope)
                note_scope = prepare_monthly()
                scope.current()
            deadline = time.monotonic() + 45
            registry_digest = quote = None
            # A baseline, fresh admission, and at most one extra admission
            # after a needed FX quote. Monthly text is NOT carried across passes.
            for attempt in range(3):
                view = _BillingView(store, read_factory, proof, target=month, scope=scope, deadline=deadline)
                definitions = view.registry()
                observed = view.input_digest(today)  # inputs only, before observing the ledger
                if registry_digest is not None and registry_digest != observed:
                    raise _Blocked("subscription_registry_changed")
                registry_digest = observed
                if definitions or note_scope is not None:
                    note_scope, parent_tag, row, body = view.monthly(note_scope)
                else:
                    body = b""  # only a complete, existing empty registry can take this shortcut
                view.checkpoint()
                try:
                    plan = plan_subscription_postings(definitions, today=today, monthly_content=body,
                                                      automatic=automatic, target_month=month.label, quote=quote)
                except SubscriptionPlanError as err:
                    if str(err) != "missing_fx_quote":
                        raise
                    if attempt == 0:
                        continue
                    if quote_source is None or quote is not None:
                        raise
                    try:
                        raw = quote_source(today)
                        if type(raw) is not dict:
                            raise ValueError
                        # Copy only primitive wire fields. The planner checks date,
                        # pair, numeric range and provenance before rendering.
                        quote = {k: raw[k] for k in ("base", "quote", "date", "rate")}
                    except Exception:
                        raise _Blocked("fx_quote_unavailable") from None
                    continue  # re-read the registry and Monthly after leaving for FX
                if not plan.keys:
                    return SubscriptionPostingResult("unchanged", "no_unposted_entries")
                if attempt:
                    break
            else:
                raise _Blocked("subscription_admission_incomplete")
            if plan.path != month.path or not row.updatable:
                raise _Blocked("monthly_not_updatable")
            entries = planned_entries(plan, month)
            writer = write_factory(scope._saved, month)
            view.checkpoint()
            if jst_today() != today:
                raise _Blocked("subscription_window_expired")
            intent, owner = journal.arm(month, note_scope, sha256(body).hexdigest(),
                                        sha256(plan.content).hexdigest(), entries)
            if owner:
                # A stale preflight cannot win a PUT. The parent tag comes
                # from this exact indexed view, not a later unrelated request.
                if journal.get(month) != intent:
                    raise _Blocked("subscription_intent_changed")
                try:
                    view.checkpoint()
                    timeout = view._charge()
                    current = jst_today()
                    if type(current) is not date or current != today:
                        raise _Blocked("subscription_window_expired")
                except (_Blocked, PeriodicNoteError, OSError, ValueError, dav.DavTransportError):
                    # Known not dispatched (unlike a process crash or a transport failure).
                    journal.finish(month, intent)
                    intent = None
                    raise
                try:
                    status = writer.put_monthly(plan.content, etag=row.etag, parent_tag=parent_tag, timeout=timeout)
                except dav.DavTransportError:
                    pass
            return _readback(store, scope, read_factory, proof, month, journal, intent, status)
    except _Blocked as err:
        reason = err.code
    except (SubscriptionPlanError, RecurringFrontmatterError, PeriodicNoteError) as err:
        reason = str(err)
    except (ValueError, OSError, dav.DavTransportError):
        reason = "subscription_verification_unavailable"
    return SubscriptionPostingResult("unconfirmed" if intent else "blocked", reason, put_status=status)
