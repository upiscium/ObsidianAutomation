"""Private #596 DAV boundary. No server, CLI, scheduler or generic upload route."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import os
import time
from typing import Callable
from urllib.parse import quote, urlsplit

from . import vault_bindings as bindings
from . import vault_root_activation as activation
from . import vault_root_dav_verifier as verifier
from .periodic_notes import PeriodicNoteError, PeriodicTarget
from .vault_format_writer import _strong_etag
from .vault_root_dav_fixture import _Blocked, _canonical_href, _expected_parent_href
from .vault_root_dav_transport import HttpsDavTransport
from .vault_root_enrollment import load_enrollment
from .vault_root_preview import RootSelection, _fold, _legacy_fold, _parts


MONTHLY = "01-MonthlyNote"  # dedicated scope; not a seventh #584 role
MAX_NOTE = 64 * 1024


class PeriodicDavTransport(HttpsDavTransport):
    """Used only by this opt-in creator; the existing root picker remains read-only."""

    def __init__(self, saved, target: PeriodicTarget, folders, *, connection_factory=None):
        super().__init__(activation._origin(saved["webdav_url"]), saved["nextcloud_user"],
                         saved["nextcloud_password"], connection_factory=connection_factory)
        prefix = urlsplit(saved["webdav_url"]).path
        root = saved["vault_folder"]
        role = verifier._encoded_href(prefix, f"{root}/{folders[target.role]}")
        system = verifier._encoded_href(prefix, f"{root}/{folders['system']}")
        self._note = role + target.note_path
        self._template = system + target.template_path
        dates = target.note_path.split("/")[:-1]
        self._date_folders = {role + "/".join(dates[:n]) for n in range(1, len(dates) + 1)}

    def read_file(self, href: str, etag: str) -> bytes:
        if href not in (self._note, self._template) or _strong_etag(etag) is None:
            raise PeriodicNoteError("file_etag_unverified")
        response = self._exchange("GET", href, None, {
            "If-Match": etag, "Cache-Control": "no-cache",
        }, verifier.PER_CALL_TIMEOUT_S, MAX_NOTE, complete_read=True)
        if (response.status != 200 or response.redirected
                or response.content_encoding not in ("", "identity")):
            raise PeriodicNoteError("file_read_unverified")
        return response.body

    def _create_headers(self, member: str, parent_etag: str) -> dict[str, str]:
        if _strong_etag(parent_etag) is None:
            raise PeriodicNoteError("parent_etag_unverified")
        # RFC 4918 §10.4: a *single* tagged condition for the containing
        # collection, in addition to HTTP's create-only condition on the member.
        # This is only safe on a separately qualified provider (see below).
        parent_href = member.rpartition("/")[0] + "/"
        return {"If": f"<{self._origin}{parent_href}> ([{parent_etag}])",
                "If-None-Match": "*", "Cache-Control": "no-cache"}

    def create_note(self, content: bytes, parent_etag: str) -> int:
        return self._exchange("PUT", self._note, content, {
            **self._create_headers(self._note, parent_etag), "Content-Type": "text/markdown; charset=utf-8",
        }, verifier.PER_CALL_TIMEOUT_S, MAX_NOTE).status

    def create_date_folder(self, href: str, parent_etag: str) -> int:
        if href not in self._date_folders:
            raise PeriodicNoteError("date_folder_out_of_scope")
        return self._exchange("MKCOL", href, None, self._create_headers(href, parent_etag),
                              verifier.PER_CALL_TIMEOUT_S, MAX_NOTE).status


@dataclass(frozen=True)
class QualifiedCreateScope:
    """Server-internal provider qualification, not an operator/browser boolean.

    Requires an independently qualified namespace: the server enforces the
    target and tagged parent preconditions atomically and a parent replacement
    invalidates the witnessed ETag. Cross-ancestor moves/rebindings must be
    excluded or must invalidate the tag too. #303's read proofs do NOT establish
    this. No production qualification or supplier is installed by this slice.
    """
    source_sha256: str
    container_id: str
    root_chain: tuple[str, ...]


@dataclass(frozen=True)
class _Directory:
    path: str                    # relative to the enrolled DAV account
    ancestry: tuple[tuple[str, str], ...]  # (oc:id, share class) down from the account root

    @property
    def chain(self):
        return tuple(rid for rid, _ in self.ancestry)


def file_scope_digest(scope, ancestry, relative_path, row) -> str:
    """Stable file binding, deliberately independent of ETag and human-edited text.

    Keep the existing Subscription journal wire format across restart.
    """
    key = (scope.source, scope.account.instance_id, scope.container, ancestry,
           scope.pin.path, relative_path, row.resource_id, row.share)
    return sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()


class PinnedNoteVault:
    """Local #303/#584 source snapshot shared by the note jobs; no remote operations."""

    def __init__(self, store):
        self.store = store
        self.revision = store.nextcloud_revision()
        saved = store.load_nextcloud()
        enrolled = load_enrollment(store)
        self.binding = activation._read_binding(store.state)
        self.pin = activation._pin(self.binding.get("current")) if self.binding else None
        if (not self.revision or not saved or not enrolled or not self.pin or not self.pin.chain
                or self.binding.get("outcome") not in ("activated", "rolled_back")
                or self.pin.path != saved["vault_folder"] or self.pin.instance_id != enrolled.instance_id
                or self.binding.get("source_sha256") != enrolled.source_sha256
                or enrolled.source_sha256 != activation._source_digest(saved)
                or _parts(self.pin.path, new_candidate=True) is None):
            raise PeriodicNoteError("active_vault_unverified")
        if (len(self.pin.chain) != len(self.pin.path.split("/"))
                or len(set(self.pin.chain)) != len(self.pin.chain)
                or enrolled.root_resource_id in self.pin.chain or enrolled.user_id != saved["nextcloud_user"]):
            raise PeriodicNoteError("active_vault_unverified")
        self.source = enrolled.source_sha256
        self.enrollment = enrolled
        self.container = enrolled.root_resource_id
        self.account = verifier.TrustedDavAccount(activation._origin(saved["webdav_url"]),
                                                 urlsplit(saved["webdav_url"]).path, enrolled.instance_id)
        self.mapping = bindings.load_bindings(store.state)
        if self.mapping.root_pin is not None and self.mapping.root_pin != self.pin.chain:
            raise PeriodicNoteError("mapping_root_mismatch")
        self._saved = saved
        self.current()

    def current(self) -> None:
        if (self.store.nextcloud_revision() != self.revision
                or os.path.lexists(self.store.state / bindings.PENDING_FILE)
                or activation._read_binding(self.store.state) != self.binding
                or bindings.load_bindings(self.store.state) != self.mapping
                or load_enrollment(self.store) != self.enrollment):
            raise PeriodicNoteError("periodic_source_changed")


class PeriodicVault(PinnedNoteVault):
    """One fenced invocation on one saved account, root, mapping and transport."""

    def __init__(self, store, target: PeriodicTarget, *, factory=PeriodicDavTransport,
                 proof=verifier.CURRENT_PROVIDER_PROOF, qualified_scope: QualifiedCreateScope | None = None,
                 window_open: Callable[[], bool] | None = None):
        if type(proof) is not verifier.ProviderProof or not proof.admits(restricted_coherence=True):
            raise PeriodicNoteError("provider_unverified")
        super().__init__(store)
        self.target, self.proof = target, proof
        self._qualified_scope = qualified_scope
        self._window_open = window_open
        if any(_fold(folder.split("/")[0]) == _fold(MONTHLY) for folder in self.mapping.roles.values()):
            raise PeriodicNoteError("monthly_scope_collision")
        self.folders = {"daily": self.mapping.roles["daily"], "system": self.mapping.roles["system"],
                        "monthly": MONTHLY}
        date_parent = target.note_path.rpartition("/")[0]
        if _parts(f"{self.pin.path}/{self.folders[target.role]}/{date_parent}", new_candidate=True) is None:
            raise PeriodicNoteError("periodic_path_unsupported")
        self.observed: dict[str, tuple[tuple[str, str], ...]] = {}
        self.dav = factory(self._saved, target, self.folders)

    def require_create_scope(self) -> None:
        qualified = self._qualified_scope
        if (type(qualified) is not QualifiedCreateScope or qualified != QualifiedCreateScope(
                self.source, self.container, self.pin.chain)):
            raise PeriodicNoteError("provider_create_unqualified")

    def directory(self, role: str, suffix: str = "") -> _Directory:
        """V1 walk rejects aliases, nested shares and ambiguous directory identities."""
        folder = self.folders[role]
        path = "/".join(filter(None, (self.pin.path, folder, suffix)))
        self.current()
        selection = RootSelection(path, self.pin.path, self.pin.chain[-1], self.revision,
                                  self.revision, self.account.instance_id, self.container)
        _, ancestry = verifier.verify_root_ancestry(
            selection, self.account, self.dav, source_revision=self.store.nextcloud_revision,
            proof=self.proof, restricted_coherence=True, no_share_root_below=len(self.pin.chain),
        )
        if not ancestry:
            raise PeriodicNoteError("folder_identity_unverified")
        parent = _Directory(path, ancestry)
        chain = parent.chain
        end = len(self.pin.chain) + len(folder.split("/"))
        if (chain[:len(self.pin.chain)] != self.pin.chain or len(chain) < end
                or (role != "monthly" and self.mapping.role_ids is not None
                    and chain[end - 1] != self.mapping.role_ids[role])
                or (role == "monthly" and self.mapping.role_ids is not None
                    and set(chain[len(self.pin.chain):]).intersection(self.mapping.role_ids.values()))):
            raise PeriodicNoteError("folder_identity_unverified")
        # A re-walk must retain *all* the pins from this operation, including
        # default role folders and newly discovered civil year/month directories.
        for other, known in self.observed.items():
            if (path == other or path.startswith(other + "/")) and ancestry[:len(known)] != known:
                raise PeriodicNoteError("folder_identity_changed")
        self.observed[path] = ancestry
        return parent

    def child(self, directory: _Directory, name: str):
        """An exact regular child or proven absence in a bounded, same-parent listing."""
        self.current()
        try:
            rows, _ = verifier._Walk(self.account, self.dav, time.monotonic).propfind(directory.path, "1")
            prefix = _expected_parent_href(self.account.account_prefix, directory.path)
            selves = [row for row in rows if _canonical_href(row.href) == prefix]
            if (len(selves) != 1 or (selves[0].resource_id, selves[0].share) != directory.ancestry[-1]
                    or not selves[0].collection or selves[0].share not in ("local", "in_share")):
                raise PeriodicNoteError("parent_identity_unverified")
            ids = {self.container, *directory.chain}
            folded, legacy = set(), set()
            found = None
            for row in rows:
                if row is selves[0]:
                    continue
                href = _canonical_href(row.href)
                leaf = href[len(prefix):].removesuffix("/")
                if (not href.startswith(prefix) or not 1 <= len(leaf) <= 255 or "/" in leaf
                        or leaf in (".", "..") or href.endswith("/") != row.collection
                        or row.resource_id in ids or _fold(leaf) in folded or _legacy_fold(leaf) in legacy):
                    raise PeriodicNoteError("ambiguous_child_listing")
                ids.add(row.resource_id)
                folded.add(_fold(leaf))
                legacy.add(_legacy_fold(leaf))
                if leaf == name:
                    if row.share != selves[0].share or row.kind not in ("directory", "file"):
                        raise PeriodicNoteError("unsafe_periodic_child")
                    found = row
                elif _fold(leaf) == _fold(name) or _legacy_fold(leaf) == _legacy_fold(name):
                    raise PeriodicNoteError("ambiguous_child_name")
            if found is None and not selves[0].writable:
                raise PeriodicNoteError("periodic_parent_not_writable")
            self.current()
            return found, selves[0].etag
        except _Blocked:
            raise PeriodicNoteError("child_listing_unverified") from None

    def href(self, directory: _Directory, name: str) -> str:
        return verifier._encoded_href(self.account.account_prefix, directory.path) + quote(name, safe="")

    def _admit_create(self, parent: _Directory, suffix: str) -> None:
        self.require_create_scope()
        # Re-walk *after* acquiring the ETag in child(). A subtree can keep
        # its leaf ID while being rebound between the earlier walk and that
        # listing. Retain the original tag for the server-side effect guard.
        if self.directory(self.target.role, suffix) != parent:
            raise PeriodicNoteError("folder_identity_changed")
        self.current()
        # A long walk can cross the scheduled JST day. This guard can only
        # refuse an otherwise qualified create; never truncate its readback.
        if self._window_open is not None and self._window_open() is not True:
            raise PeriodicNoteError("periodic_window_expired")

    def create_note(self, parent: _Directory, content: bytes, tag: str) -> int:
        self._admit_create(parent, self.target.note_path.rpartition("/")[0])
        return self.dav.create_note(content, tag)

    def destination(self, *, make_dates: bool = False):
        role = self.target.role
        parent = self.directory(role)
        *dates, filename = self.target.note_path.split("/")
        for index, component in enumerate(dates):
            child, tag = self.child(parent, component)
            if child is None:
                if not make_dates:
                    return None, None, None
                # No user-provided path or MKCOL of a role/Vault root. MKCOL
                # cannot replace an existing member; never infer a folder from
                # the status alone, including when the response is lost.
                self._admit_create(parent, "/".join(dates[:index]))
                try:
                    status = self.dav.create_date_folder(self.href(parent, component), tag)
                except verifier.DavTransportError:
                    status = None
                if status not in (None, 201, 405, 412):
                    raise PeriodicNoteError("date_folder_unverified")
                child, _ = self.child(parent, component)
            if child is None or child.kind != "directory":
                raise PeriodicNoteError("date_folder_unverified")
            parent = self.directory(role, "/".join(dates[:index + 1]))
            if parent.chain[-1] != child.resource_id:
                raise PeriodicNoteError("folder_identity_changed")
        row, tag = self.child(parent, filename)
        if row is not None and row.kind != "file":
            raise PeriodicNoteError("note_not_a_file")
        return parent, row, tag

    def read_template(self, path: str) -> bytes:
        if path != self.target.template_path:
            raise PeriodicNoteError("unexpected_periodic_template")
        subdir, leaf = path.rsplit("/", 1)
        parent = self.directory("system", subdir)
        row, _ = self.child(parent, leaf)
        if row is None or row.kind != "file":
            raise PeriodicNoteError("periodic_template_unavailable")
        return self.dav.read_file(self.href(parent, leaf), row.etag)

    def scope_digest(self, parent: _Directory) -> str:
        # Unlike the per-process picker revision, these identities survive a
        # service restart and cannot redirect a pending readback to a new Vault.
        key = (self.source, self.container, self.account.instance_id, parent.path,
               parent.ancestry, self.target.role, self.target.note_path)
        return sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()
