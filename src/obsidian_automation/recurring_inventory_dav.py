"""#596 read-only DAV census. A complete index page is not a storage snapshot."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
import re
import time
from urllib.parse import urlsplit

from . import vault_root_dav_verifier as dav
from .periodic_note_dav import PinnedNoteVault
from .recurring_task_plans import DEFINITIONS_ROOT, TASK_ROOT
from .vault_format_writer import _strong_etag
from .vault_root_activation import _origin
from .vault_root_dav_fixture import DAV, _ACCOUNT, _Blocked, _canonical_href, _expected_parent_href
from .vault_root_dav_transport import HttpsDavTransport
from .vault_root_preview import MAX_COMPONENTS, MAX_SIBLINGS, MAX_SIBLING_NAME_CHARS, _fold, _legacy_fold, _parts


TEMPLATE = "03-template/01-note/task-note-template.md"
MAX_FILE = 64 * 1024
MAX_DIRS = 128
MAX_ROWS = 8192
MAX_CALLS = 4096
MAX_BYTES = 16 * 1024 * 1024
_COUNTS = ("contained-file-count", "contained-folder-count")
_COUNT_BODY = dav.PROPFIND_BODY.replace(
    b"</d:prop>", b"<nc:contained-file-count/><nc:contained-folder-count/></d:prop>")
_DEST = re.compile(re.escape(TASK_ROOT) + r"/[0-9]{4}/[0-9]{2}/[0-9]{8}-R-rct_[A-Za-z0-9-]+\.md\Z")


def indexed_endpoint(saved):
    url = urlsplit(saved["webdav_url"])
    if (url.scheme != "https" or url.username is not None or url.password is not None or url.query or url.fragment
            or not _ACCOUNT.fullmatch(url.path) or url.path != f"/remote.php/dav/files/{saved['nextcloud_user']}/"
            or _parts(saved["vault_folder"], new_candidate=True) is None):
        raise _Blocked("inventory_scope_unverified")
    return _origin(saved["webdav_url"]), url.path, saved["vault_folder"]


class IndexedReadTransport:
    """Counted directory reads and strong-ETag GET. Subclasses admit only their fixed paths."""

    def __init__(self, saved, *, connection_factory=None):
        self._origin, self._prefix, self._root = indexed_endpoint(saved)
        self._http = HttpsDavTransport(self._origin, saved["nextcloud_user"], saved["nextcloud_password"],
                                       connection_factory=connection_factory)

    def _allowed_directory(self, path: str) -> bool:
        raise NotImplementedError

    def _file_limit(self, relative: str) -> int:
        raise NotImplementedError

    def propfind(self, origin, href, depth, body, *, timeout, max_bytes):
        path = _canonical_href(href)
        if (origin != self._origin or not path.endswith("/") or not path.startswith(self._prefix)
                or (depth, body) not in (("0", _COUNT_BODY), ("1", dav.PROPFIND_BODY))
                or not self._allowed_directory(path)):
            raise _Blocked("inventory_scope_unverified")
        return self._http._exchange("PROPFIND", href, body, {
            "Depth": depth, "Content-Type": "application/xml; charset=utf-8", "Cache-Control": "no-cache",
        }, timeout, max_bytes, complete_read=True)

    def read_markdown(self, relative, etag, *, timeout):
        if type(relative) is not str or not _strong_etag(etag) or not (limit := self._file_limit(relative)):
            raise _Blocked("inventory_scope_unverified")
        href = dav._encoded_href(self._prefix, f"{self._root}/{relative}")[:-1]
        _canonical_href(href)  # rejects non-canonical/out-of-scope components
        response = self._http._exchange("GET", href, None, {"If-Match": etag, "Cache-Control": "no-cache"},
                                        timeout, limit, complete_read=True)
        # Do not mistake an HTML login/error page with HTTP 200 for a
        # Markdown note containing no frontmatter.
        media, _, parameters = response.content_type.lower().partition(";")
        if (response.status != 200 or response.content_encoding not in ("", "identity") or response.redirected
                or media.strip() not in ("text/plain", "text/markdown", "text/x-markdown", "application/octet-stream")
                or parameters.strip() not in ("", "charset=utf-8", 'charset="utf-8"')):
            raise _Blocked("inventory_read_unverified")
        return response.body


class RecurringReadTransport(IndexedReadTransport):
    def __init__(self, saved, system_folder, *, connection_factory=None):
        super().__init__(saved, connection_factory=connection_factory)
        self._template = f"{system_folder}/{TEMPLATE}"
        self._definitions = _expected_parent_href(self._prefix, f"{self._root}/{DEFINITIONS_ROOT}")
        self._task = _expected_parent_href(self._prefix, f"{self._root}/{TASK_ROOT}")
        self._system = _expected_parent_href(self._prefix, f"{self._root}/{self._template.rpartition('/')[0]}")

    def _allowed_directory(self, path):
        return (self._definitions.startswith(path) or path.startswith(self._definitions)
                or self._system.startswith(path) or (path.startswith(self._task)
                and re.fullmatch(r"[0-9]{4}/(?:[0-9]{2}/)?", path[len(self._task):]) is not None))

    def _file_limit(self, relative):
        if (relative == self._template or _DEST.fullmatch(relative)
                or (relative.startswith(DEFINITIONS_ROOT + "/") and relative.endswith(".md"))):
            return MAX_FILE
        return 0


@dataclass
class _Listing:
    parent: dav._Row
    children: dict[str, dav._Row]


def _member_counts(element) -> tuple[int, int]:
    """Consume just the two extension properties before using the #303 row parser."""
    counts = {}
    for ps in element.findall(DAV + "propstat"):
        prop = ps.find(DAV + "prop")
        if prop is None:
            raise _Blocked("inventory_counts_unverified")
        for name in _COUNTS:
            for node in prop.findall(dav.NC + name):
                if (name in counts or ps.findtext(DAV + "status") != "HTTP/1.1 200 OK"
                        or node.attrib or len(node) or not re.fullmatch(r"0|[1-9][0-9]{0,8}", node.text or "")):
                    raise _Blocked("inventory_counts_unverified")
                counts[name] = int(node.text)
                prop.remove(node)
    if len(counts) != 2 or sum(counts.values()) > MAX_SIBLINGS:
        raise _Blocked("inventory_counts_unverified")
    return counts[_COUNTS[0]], counts[_COUNTS[1]]


class InventoryView:
    """One fenced, bounded account-index read set; no create authority."""

    reserved = (TASK_ROOT,)
    collision_reason = "task_scope_collision"

    def _transport(self, factory):
        return factory(self.scope._saved, self.scope.mapping.roles["system"])

    def _read_limit(self, relative):
        return MAX_FILE

    @staticmethod
    def _overlaps(a, b):
        return a == b or a.startswith(b + "/") or b.startswith(a + "/")

    @classmethod
    def require_scope(cls, scope):
        if (not dav._account_ok(scope.account) or any(cls._overlaps(_fold(folder), _fold(root))
                for root in cls.reserved for folder in scope.mapping.roles.values())):
            raise _Blocked("inventory_scope_unverified")

    def __init__(self, store, factory, proof, clock=time.monotonic, *, scope=None, deadline=None):
        if type(proof) is not dav.ProviderProof or not proof.all_verified():
            raise _Blocked("inventory_provider_unverified")
        if scope is not None and (type(scope) is not PinnedNoteVault or scope.store is not store):
            raise _Blocked("inventory_scope_unverified")
        self.scope = scope = PinnedNoteVault(store) if scope is None else scope
        self.require_scope(scope)
        self.transport = self._transport(factory)
        self.walk = dav._Walk(scope.account, self.transport, clock)
        if deadline is not None:
            self.walk.deadline = min(self.walk.deadline, deadline)
        self.cache: dict[str, _Listing] = {}
        self.ids = {scope.container: ""}
        # Selected paths only, not every sibling outside the registry.
        # A second invocation can compare its *inputs* without invalidating
        # them just because a client created one of the proposed destinations.
        self._selected = {}
        self._reads = {}
        self.calls = self.total_bytes = self.rows = 0
        # Verify each component of the activated chain (including its share
        # classification). No nested share may be entered below the Vault.
        account_list = self.listing("", None)
        path, row = "", account_list.parent
        for name, rid in zip(scope.pin.path.split("/"), scope.pin.chain, strict=True):
            child = self.listing(path, row).children.get(name)
            if (child is None or child.kind != "directory" or child.resource_id != rid
                    or not dav._step_allowed(row.share in ("in_share", "share_root"), child)):
                raise _Blocked("inventory_root_unverified")
            path, row = self.child_path(path, name), child
            self._selected[path] = (row.resource_id, row.share)
        self.root = path, row

    @staticmethod
    def child_path(path, name):
        return f"{path}/{name}" if path else name

    def _charge(self):
        self.scope.current()
        self.calls += 1
        left = self.walk.deadline - self.walk.clock()
        if self.calls > MAX_CALLS or left <= 0:
            raise _Blocked("inventory_limit")
        return min(dav.PER_CALL_TIMEOUT_S, left)

    def _bytes(self, size):
        self.total_bytes += size
        if self.total_bytes > MAX_BYTES:
            raise _Blocked("inventory_limit")

    def _counted_self(self, path):
        self._charge()
        rows, size = self.walk.raw_propfind(path, "0", _COUNT_BODY)
        self._bytes(size)
        if len(rows) != 1:
            raise _Blocked("inventory_parent_unverified")
        counts = _member_counts(rows[0])
        parent = dav._parse_row(rows[0], self.scope.account.instance_id)
        if (_canonical_href(parent.href) != _expected_parent_href(self.scope.account.account_prefix, path)
                or parent.kind != "directory" or parent.is_alias or _strong_etag(parent.etag) is None):
            raise _Blocked("inventory_parent_unverified")
        return parent, counts

    def _load(self, path, expected):
        parent, (files, folders) = self._counted_self(path)
        if ((expected is not None and parent != expected) or (not path and
                (parent.resource_id != self.scope.container or parent.share != "local"))):
            raise _Blocked("inventory_parent_changed")
        self._charge()
        rows, size = self.walk.propfind(path, "1")
        self._bytes(size)
        if (rows.count(parent) != 1 or len(rows) != files + folders + 1
                or sum(row.collection for row in rows) != folders + 1):
            raise _Blocked("incomplete_inventory")
        prefix = _canonical_href(parent.href)
        children, folds, legacy = {}, set(), set()
        for row in rows:
            if row == parent:
                continue
            href = _canonical_href(row.href)
            name = href[len(prefix):].removesuffix("/")
            if (not href.startswith(prefix) or not 1 <= len(name) <= MAX_SIBLING_NAME_CHARS
                    or "/" in name or name in (".", "..") or href.endswith("/") != row.collection
                    or row.kind not in ("file", "directory") or _fold(name) in folds or _legacy_fold(name) in legacy):
                raise _Blocked("ambiguous_inventory")
            child_path = self.child_path(path, name)
            if self.ids.setdefault(row.resource_id, child_path) != child_path:
                raise _Blocked("inventory_identity_alias")
            folds.add(_fold(name))
            legacy.add(_legacy_fold(name))
            children[name] = row
        return _Listing(parent, children)

    def listing(self, path, expected):
        if path not in self.cache:
            if len(self.cache) >= MAX_DIRS or (path and path.count("/") + 1 > MAX_COMPONENTS):
                raise _Blocked("inventory_limit")
            listing = self._load(path, expected)
            self.rows += len(listing.children)
            if self.rows > MAX_ROWS:
                raise _Blocked("inventory_limit")
            self.cache[path] = listing
        listing = self.cache[path]
        if expected is not None and listing.parent != expected:
            raise _Blocked("inventory_parent_changed")
        return listing

    def member(self, folder, name):
        path, parent = folder
        children = self.listing(path, parent).children
        row = children.get(name)
        if row is None:
            if any(_fold(n) == _fold(name) or _legacy_fold(n) == _legacy_fold(name) for n in children):
                raise _Blocked("ambiguous_inventory")
            return None
        return self.local_child(folder, name, row)

    def local_child(self, folder, name, row):
        path, parent = folder
        expected_share = "local" if parent.share == "local" else "in_share"
        folded = _fold(name)
        if (row.share != expected_share or folded.startswith(".") or folded != folded.strip()
                or any(c in folded for c in "%/\\?#")):
            raise _Blocked("unsafe_inventory_member")
        child = self.child_path(path, name)
        relative = child.removeprefix(self.scope.pin.path + "/")
        if (self.scope.mapping.role_ids and any(self._overlaps(relative, root) for root in self.reserved)
                and row.resource_id in self.scope.mapping.role_ids.values()):
            raise _Blocked(self.collision_reason)
        self._selected[child] = (row.resource_id, row.share)
        return child, row

    def directory(self, start, relative):
        folder = start
        for component in relative.split("/"):
            folder = self.member(folder, component)
            if folder is None or folder[1].kind != "directory":
                raise _Blocked("required_inventory_directory_missing")
        return folder

    def read(self, member):
        path, row = member
        if row.kind != "file" or _strong_etag(row.etag) is None:
            raise _Blocked("inventory_file_unverified")
        relative = path.removeprefix(self.scope.pin.path + "/")
        data = self.transport.read_markdown(relative, row.etag, timeout=self._charge())
        if type(data) is not bytes or len(data) > self._read_limit(relative):
            raise _Blocked("inventory_limit")
        self._bytes(len(data))
        self._reads[path] = row.etag, sha256(data).hexdigest()
        return data

    def definitions(self, registry, *, note_type, parser, maximum=512):
        """Collect only from the caller's admitted registry; never skip an unreadable Markdown file."""
        pending, result = [registry], {}
        while pending:
            folder = pending.pop()
            for name, row in self.listing(*folder).children.items():
                child = self.local_child(folder, name, row)
                if row.kind == "directory":
                    pending.append(child)
                elif _fold(name).endswith(".md"):
                    if not name.endswith(".md"):
                        raise _Blocked("ambiguous_markdown_extension")
                    metadata = parser(self.read(child))
                    if metadata.get("type") == note_type:
                        result[child[0].removeprefix(self.scope.pin.path + "/")] = metadata
                        if len(result) > maximum:
                            raise _Blocked("inventory_limit")
        return result

    def input_digest(self, today: date) -> str:
        """After the registry checkpoint, BEFORE inspecting date destinations.

        A local equality witness, never an HTTP precondition or write permit.
        Directory tags are change signals *within* a walk. Do not bind the
        next walk to an account epoch invalidated by unrelated Task creation.
        """
        s = self.scope
        facts = (today.isoformat(), s.revision, s.source, s.account.instance_id, s.container,
                 s.pin.path, s.pin.chain, dict(s.mapping.roles), dict(s.mapping.role_ids or {}),
                 self._selected, self._reads)
        return sha256(json.dumps(facts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def observed_ancestry(self, path: str) -> tuple:
        """Directory identity AND storage/share boundary in the already walked path."""
        chain = []
        while path:
            row = self.cache[path].parent  # each directory was listed to locate the child
            chain.append((row.resource_id, row.share))
            path = path.rpartition("/")[0]
        return tuple(reversed(chain))

    def checkpoint(self):
        # A server assertion of L/C is required in addition to these checks:
        # matching ETags alone cannot prove consistency on arbitrary WebDAV.
        for path, listing in self.cache.items():
            if self._load(path, listing.parent) != listing:
                raise _Blocked("inventory_changed")
        if self._counted_self("")[0] != self.cache[""].parent:
            raise _Blocked("inventory_changed")
        self.scope.current()
        if self.walk.clock() >= self.walk.deadline:
            raise _Blocked("inventory_limit")
