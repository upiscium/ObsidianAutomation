"""Read-only current-month Subscription trial. No Monthly creation, append or intent recovery."""
from __future__ import annotations

from .note_job_schedule import _binding_of, _source, utc_now
from .periodic_note_dav import MONTHLY, PinnedNoteVault
from .periodic_notes import PeriodicNoteError, PeriodicTarget, periodic_targets, plan_periodic_note
from .preview_pending import observe_subscription_pending
from .recurring_frontmatter import RecurringFrontmatterError
from .recurring_inventory_dav import MAX_FILE
from .subscription_dav import SubscriptionReadTransport
from .subscription_evidence import planned_entries
from .subscription_plans import SubscriptionMonth, plan_subscription_postings
from .subscription_posting import _BillingView
from .subscription_rules import SubscriptionPlanError
from .vault_root_dav_fixture import _Blocked, _expected_parent_href
from .vault_root_dav_verifier import CURRENT_PROVIDER_PROOF, DavTransportError, ProviderProof

BLOCKED_REASONS = frozenset((
    "jobs_busy","source_unavailable","date_changed","inventory_provider_unverified","pending_monthly_create_intent",
    "pending_subscription_intent","preview_intent_state_unavailable","preview_inputs_changed","inventory_unverified",
    "template_revision_mismatch","monthly_not_updatable","fx_quote_unavailable","missing_fx_quote","invalid_fx_rate",
    "future_fx_quote","stale_fx_quote","duplicate_subscription_id","ambiguous_subscription_key","monthly_target_mismatch",
    "invalid_monthly_type","ambiguous_expense_heading","preview_unavailable",
))


class SubscriptionPreviewTransport(SubscriptionReadTransport):
    """The existing billing read edge plus exactly the reviewed System Monthly template."""

    def __init__(self, saved, month, system_folder, *, connection_factory=None):
        super().__init__(saved, month, connection_factory=connection_factory)
        self._template = system_folder + "/03-template/01-note/monthly-note-template.md"
        parent = self._template.rpartition("/")[0]
        self._system = _expected_parent_href(self._prefix, f"{self._root}/{parent}")

    def _allowed_directory(self, path):
        return super()._allowed_directory(path) or self._system.startswith(path)

    def _file_limit(self, relative):
        return MAX_FILE if relative == self._template else super()._file_limit(relative)


class _Trial(_BillingView):
    def _transport(self, factory):
        return factory(self.scope._saved, self.target, self.scope.mapping.roles["system"])

    def ledger(self, target):
        root = self.directory(self.root, MONTHLY)  # never propose creating a Vault or a role root
        year, _, name = target.note_path.partition("/")
        parent = self.member(root, year)
        if parent and parent[1].kind != "directory":
            raise _Blocked("monthly_not_updatable")
        member = self.member(parent, name) if parent else None
        if member:
            if member[1].kind != "file":
                raise _Blocked("monthly_not_updatable")
            return "preserve", self.read(member), member[1].updatable
        if not (parent or root)[1].writable:
            raise _Blocked("monthly_not_updatable")

        def template(path):
            mapping = self.scope.mapping
            system = self.directory(self.root, mapping.roles["system"])
            if mapping.role_ids and system[1].resource_id != mapping.role_ids["system"]:
                raise _Blocked("inventory_unverified")
            folder, _, name = path.rpartition("/")
            file = self.member(self.directory(system, folder), name)
            if file is None or file[1].kind != "file":
                raise _Blocked("template_revision_mismatch")
            return self.read(file)

        # Use reviewed rendered bytes, NEVER an empty stand-in for a missing ledger.
        proposal = plan_periodic_note(target, observed_kind="absent", read_system_template=template)
        return proposal.action, proposal.content, True


class SubscriptionPreview:
    def __init__(self, store, fence, *, clock=utc_now, proof=CURRENT_PROVIDER_PROOF,
                 read_factory=SubscriptionPreviewTransport, quote_source=None):
        self._store, self._fence, self._clock = store, fence, clock
        self._proof, self._read, self._quote = proof, read_factory, quote_source
        self._binding = _source(store)

    @staticmethod
    def accepts_scope(vault):
        try:
            _BillingView.require_scope(vault)
            return True
        except _Blocked:
            return False

    def observe(self):
        today = periodic_targets(self._clock())[0].day
        month = SubscriptionMonth.select(today=today)
        result = dict(date_jst=today.isoformat(),status="preview_blocked",reason="preview_unavailable",
                      monthly_action=None,planned_count=None)
        try:
            with self._fence.try_quiesced() as busy:
                if busy is not False:
                    raise _Blocked("jobs_busy")
                scope = PinnedNoteVault(self._store)
                if self._binding is None or _binding_of(scope) != self._binding:
                    raise _Blocked("source_unavailable")
                if type(self._proof) is not ProviderProof or not self._proof.all_verified():
                    raise _Blocked("inventory_provider_unverified")
                before = observe_subscription_pending(self._store.state, today)
                if before.posting_pending or before.create_pending:
                    raise _Blocked("pending_subscription_intent" if before.posting_pending else "pending_monthly_create_intent")
                view = _Trial(self._store, self._read, self._proof, scope=scope, target=month)
                definitions = view.registry()
                action, body, updatable = view.ledger(PeriodicTarget("monthly", today.replace(day=1)))
                def current():
                    if _source(self._store) != self._binding:
                        raise _Blocked("source_unavailable")
                    if periodic_targets(self._clock())[0].day != today:
                        raise _Blocked("date_changed")
                    if observe_subscription_pending(self._store.state, today) != before:
                        raise _Blocked("preview_inputs_changed")
                def check():
                    current()
                    view.checkpoint()
                    current()  # the checkpoint itself can span a rollover or change of binding

                def plan(quote=None):
                    return plan_subscription_postings(definitions, today=today, monthly_content=body,
                                                      target_month=month.label, automatic=True, quote=quote)
                check()
                try:
                    proposal = plan()
                except SubscriptionPlanError as err:
                    if str(err) != "missing_fx_quote" or self._quote is None:
                        raise
                    try:
                        raw = self._quote(today)  # fixed trusted USD/JPY source; no paths or ledger data
                        quote = {k:raw[k] for k in ("base","quote","date","rate")} if type(raw) is dict else None
                        if quote is None:
                            raise ValueError
                    except Exception:
                        raise _Blocked("fx_quote_unavailable") from None
                    check()  # never release a proposal based on stale pre-FX evidence
                    proposal = plan(quote)
                if proposal.keys:
                    if not updatable:
                        raise _Blocked("monthly_not_updatable")
                    planned_entries(proposal, month)
                check()
                return {**result,"status":"preview_ready","reason":"current_month_planned",
                        "monthly_action":action,"planned_count":len(proposal.keys)}
        except _Blocked as err:
            reason = "preview_inputs_changed" if err.code in ("inventory_changed","inventory_parent_changed") else (
                err.code if err.code in BLOCKED_REASONS else "inventory_unverified")
        except (RecurringFrontmatterError, SubscriptionPlanError, PeriodicNoteError) as err:
            reason = {"periodic_template_revision_mismatch":"template_revision_mismatch",
                      "active_vault_unverified":"source_unavailable","periodic_source_changed":"source_unavailable"}.get(str(err),str(err))
            if reason not in BLOCKED_REASONS:
                reason = "inventory_unverified"
        except (ValueError, OSError, DavTransportError):
            reason = "preview_unavailable"
        return {**result,"reason":reason}
