"""Observe one JST Daily/Monthly plan. No job submission, writable journal or DAV mutation."""
from __future__ import annotations

from datetime import date

from .note_job_schedule import _binding_of, _source, utc_now
from .periodic_note_dav import MONTHLY, PinnedNoteVault
from .periodic_notes import PeriodicNoteError, PeriodicTarget, periodic_targets, plan_periodic_note
from .preview_pending import observe_periodic_pending
from .recurring_inventory_dav import IndexedReadTransport, InventoryView, MAX_FILE, indexed_endpoint
from .vault_root_dav_fixture import _Blocked, _expected_parent_href
from .vault_root_dav_verifier import CURRENT_PROVIDER_PROOF, DavTransportError, ProviderProof

BLOCKED_REASONS = frozenset(("jobs_busy", "source_unavailable", "date_changed", "inventory_provider_unverified",
                             "pending_create_intent", "monthly_posting_pending", "preview_intent_state_unavailable",
                             "preview_inputs_changed", "destination_conflict", "role_unavailable", "template_unavailable",
                             "template_revision_mismatch", "inventory_unverified", "preview_unavailable"))


class PeriodicPreviewTransport(IndexedReadTransport):
    """Counted PROPFIND on ancestors of three date/template folders; GET only the two templates."""

    def __init__(self, saved, daily_folder: str, system_folder: str, today: date, *, connection_factory=None):
        super().__init__(saved, connection_factory=connection_factory)
        _, prefix, root = indexed_endpoint(saved)
        daily, monthly = _targets(today)
        self._templates = {system_folder + "/" + t.template_path for t in (daily, monthly)}
        dirs = [daily_folder + "/" + daily.note_path.rpartition("/")[0],
                MONTHLY + "/" + monthly.note_path.rpartition("/")[0],
                system_folder + "/" + daily.template_path.rpartition("/")[0]]
        self._leaves = tuple(_expected_parent_href(prefix, root + "/" + p) for p in dirs)

    def _allowed_directory(self, path):
        return any(leaf.startswith(path) for leaf in self._leaves)

    def _file_limit(self, relative):
        return MAX_FILE if relative in self._templates else 0


def _targets(today):
    return PeriodicTarget("daily", today), PeriodicTarget("monthly", today.replace(day=1))


class _View(InventoryView):
    reserved = (MONTHLY,)
    collision_reason = "periodic_scope_collision"

    def __init__(self, store, factory, proof, today, scope):
        self.today = today
        super().__init__(store, factory, proof, scope=scope)

    def _transport(self, factory):
        roles = self.scope.mapping.roles
        return factory(self.scope._saved, roles["daily"], roles["system"], self.today)

    def role(self, role):
        mapping = self.scope.mapping
        folder = self.directory(self.root, MONTHLY if role == "monthly" else mapping.roles[role])
        if role != "monthly" and mapping.role_ids and folder[1].resource_id != mapping.role_ids[role]:
            raise _Blocked("role_unavailable")
        return folder

    def plan(self, target, *, posting_pending):
        folder = self.role(target.role)
        *dirs, leaf = target.note_path.split("/")
        member = None
        for name in dirs:
            child = self.member(folder, name)
            if child is None:
                break  # exact absence in the counted nearest existing ancestor
            if child[1].kind != "directory":
                raise _Blocked("destination_conflict")
            folder = child
        else:
            member = self.member(folder, leaf)
        if member is not None and member[1].kind != "file":
            raise _Blocked("destination_conflict")
        if member is None and target.role == "monthly" and posting_pending:
            raise _Blocked("monthly_posting_pending")
        if member is None and not folder[1].writable:
            raise _Blocked("role_unavailable")  # also required by the real create path; never grant permission here

        def read_template(path):
            if path != target.template_path:
                raise _Blocked("template_unavailable")
            relative, _, name = path.rpartition("/")
            template = self.member(self.directory(self.role("system"), relative), name)
            if template is None or template[1].kind != "file":
                raise _Blocked("template_unavailable")
            return self.read(template)

        proposal = plan_periodic_note(target, observed_kind="file" if member else "absent",
                                      read_system_template=read_template).preview()
        # Never expose bytes, identities, URLs or paths (even for an existing human-edited note).
        return {k: proposal[k] for k in ("action", "template_sha256", "content_sha256")}


class PeriodicPreview:
    """A preview-only capability bound at fresh-app startup; never a worker or a saved schedule mode."""

    def __init__(self, store, fence, *, clock=utc_now, proof=CURRENT_PROVIDER_PROOF,
                  read_factory=PeriodicPreviewTransport):
        self._store, self._fence, self._clock = store, fence, clock
        self._proof, self._factory = proof, read_factory
        self._binding = _source(store)

    @staticmethod
    def accepts_scope(scope):
        """Check just the local account and Monthly/role boundaries, without building a transport."""
        try:
            _View.require_scope(scope)
            return True
        except _Blocked:
            return False

    def observe(self):
        pair = periodic_targets(self._clock())
        today = pair[0].day
        if today.year < 100:
            raise ValueError("invalid_periodic_clock")
        result = dict(version=1, kind="periodic_dry_run", date_jst=today.isoformat(), status="preview_blocked",
                      reason="preview_unavailable", can_execute=False, daily=None, monthly=None)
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
                before = observe_periodic_pending(self._store.state, today)
                if before.create_pending:
                    return {**result, "reason": "pending_create_intent"}  # never read back or retire it
                view = _View(self._store, self._factory, self._proof, today, scope)
                plans = {t.role: view.plan(t, posting_pending=before.posting_pending) for t in pair}
                view.checkpoint()  # presence, absence, selected file IDs/ETags, role identity and full listings
                if observe_periodic_pending(self._store.state, today) != before:
                    return {**result, "reason": "preview_inputs_changed"}
                if _source(self._store) != self._binding:
                    return {**result, "reason": "source_unavailable"}
                if periodic_targets(self._clock()) != pair:
                    return {**result, "reason": "date_changed"}
                return {**result, "status": "preview_ready", "reason": "pair_planned", **plans}
        except _Blocked as err:
            reason = err.code if err.code in {"destination_conflict", "role_unavailable", "monthly_posting_pending",
                                               "template_unavailable"} else "inventory_unverified"
        except PeriodicNoteError as err:
            reason = {"periodic_template_revision_mismatch":"template_revision_mismatch",
                      "preview_intent_state_unavailable":"preview_intent_state_unavailable",
                      "active_vault_unverified":"source_unavailable",
                      "periodic_source_changed":"source_unavailable"}.get(str(err), "preview_unavailable")
        except (ValueError, OSError, DavTransportError):
            reason = "preview_unavailable"
        return {**result, "reason": reason}
