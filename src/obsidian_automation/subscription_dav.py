"""Narrow DAV edges for subscription registry reads and Monthly-note updates."""
from __future__ import annotations

from dataclasses import dataclass

from .recurring_inventory_dav import IndexedReadTransport, MAX_FILE, indexed_endpoint
from .subscription_plans import MAX_MONTHLY_BYTES, REGISTRY_ROOT, SubscriptionMonth
from .vault_format_writer import _strong_etag
from .vault_root_dav_fixture import _canonical_href, _expected_parent_href
from .vault_root_dav_verifier import PER_CALL_TIMEOUT_S, _encoded_href
from .vault_root_dav_transport import HttpsDavTransport
from .vault_root_preview import _fold


def _safe_component(part):
    name = _fold(part)
    return (bool(name) and not name.startswith(".") and name == name.strip()
            and not any(c in name for c in "/%\\?#"))


class SubscriptionReadTransport(IndexedReadTransport):
    def __init__(self, saved, target, *, connection_factory=None):
        if type(target) is not SubscriptionMonth:
            raise ValueError("unsafe_subscription_target")
        super().__init__(saved, connection_factory=connection_factory)
        self._target = SubscriptionMonth(target.label).path
        self._registry = _expected_parent_href(self._prefix, f"{self._root}/{REGISTRY_ROOT}")
        self._parent = _expected_parent_href(self._prefix, f"{self._root}/{self._target.rpartition('/')[0]}")

    def _allowed_directory(self, path: str) -> bool:
        # Already decoded and checked by _canonical_href. Never unquote twice.
        if not path.startswith(self._prefix) or not path.endswith("/"):
            return False
        if self._registry.startswith(path) or self._parent.startswith(path):
            return True
        return path.startswith(self._registry) and all(_safe_component(p) for p in path[len(self._registry):-1].split("/"))

    def _file_limit(self, relative: str) -> int:
        if type(relative) is not str or not relative or relative.startswith("."):
            return 0
        if relative == self._target:
            return MAX_MONTHLY_BYTES
        if (relative.startswith(REGISTRY_ROOT + "/") and relative.endswith(".md")
                and all(_safe_component(p) for p in relative.split("/"))):
            return MAX_FILE
        return 0


@dataclass(frozen=True, slots=True)
class QualifiedSubscriptionScope:
    """Server-internal qualification; not issued for ordinary DAV.

    The server atomically checks the existing file's strong tag and a single
    parent validator which changes on every relevant registry/namespace edit
    and ABA. A successful update must retain the identity of the Monthly.
    """
    source_sha256: str
    container_id: str
    root_chain: tuple[str, ...]


class SubscriptionWriteTransport:
    """Only a conditional PUT to the selected, existing Monthly note."""
    def __init__(self, saved, target, *, connection_factory=None):
        if type(target) is not SubscriptionMonth:
            raise ValueError("unsafe_subscription_target")
        self._origin, prefix, root = indexed_endpoint(saved)
        self._http = HttpsDavTransport(self._origin, saved["nextcloud_user"], saved["nextcloud_password"],
                                       connection_factory=connection_factory)
        self._file = _encoded_href(prefix, f"{root}/{SubscriptionMonth(target.label).path}")[:-1]
        _canonical_href(self._file)  # validate; the wire URL must remain encoded
        self._parent = self._file.rpartition("/")[0] + "/"

    def put_monthly(self, content: bytes, *, etag: str, parent_tag: str, timeout: float) -> int:
        if (type(content) is not bytes or not 0 < len(content) <= MAX_MONTHLY_BYTES
                or type(etag) is not str or _strong_etag(etag) is None
                or type(parent_tag) is not str or _strong_etag(parent_tag) is None
                or any(c in etag + parent_tag for c in "[]<>")
                or type(timeout) not in (int, float) or not 0 < timeout <= PER_CALL_TIMEOUT_S):
            raise ValueError("unsafe_subscription_update")
        response = self._http._exchange("PUT", self._file, content, {
            "If-Match": etag,
            "If": f"<{self._origin}{self._parent}> ([{parent_tag}])",
            "Cache-Control": "no-cache",
            "Content-Type": "text/markdown; charset=utf-8",
        }, timeout, MAX_FILE)
        return response.status
