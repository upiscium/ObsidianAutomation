"""Narrow create-only DAV transport for planned recurring tasks."""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from .recurring_inventory_dav import MAX_FILE
from .recurring_task_plans import RecurringTarget
from .vault_format_writer import _strong_etag
from .vault_root_activation import _origin
from .vault_root_dav_fixture import _ACCOUNT, _canonical_href
from .vault_root_dav_verifier import PER_CALL_TIMEOUT_S, _encoded_href
from .vault_root_dav_transport import HttpsDavTransport
from .vault_root_preview import _parts


@dataclass(frozen=True, slots=True)
class QualifiedRecurringCreateScope:
    """Separate from Daily/Monthly create authority. No production issuer.

    The server atomically enforces target absence and a single parent tag.
    That opaque parent validator must ALSO witness a non-reused index epoch
    for every relevant edit (inputs, membership, moves, aliases, bindings).
    An ordinary Nextcloud folder ETag does not guarantee this. Multiple
    Resource-Tags in an RFC 4918 If header are alternatives, not an AND.
    """
    source_sha256: str
    container_id: str
    root_chain: tuple[str, ...]


class RecurringCreateTransport:
    """Only fixed target PUTs and year/month MKCOLs; never follows redirects."""

    def __init__(self, saved, target, *, connection_factory=None):
        if type(target) is not RecurringTarget:
            raise ValueError("unsafe_recurring_target")
        relative = RecurringTarget(target.uid, target.occurrence).path
        self._origin = _origin(saved["webdav_url"])
        prefix = urlsplit(saved["webdav_url"]).path
        root = saved["vault_folder"]
        if (_parts(root, new_candidate=True) is None or not _ACCOUNT.fullmatch(prefix)
                or prefix != f"/remote.php/dav/files/{saved['nextcloud_user']}/"):
            raise ValueError("unsafe_recurring_scope")
        self._http = HttpsDavTransport(self._origin, saved["nextcloud_user"], saved["nextcloud_password"],
                                       connection_factory=connection_factory)
        self._file = _encoded_href(prefix, f"{root}/{relative}")[:-1]
        _canonical_href(self._file)
        month = self._file.rpartition("/")[0]
        self._folders = {1: month.rpartition("/")[0], 2: month}

    def _headers(self, member: str, parent_tag: str) -> dict[str, str]:
        if (type(parent_tag) is not str or _strong_etag(parent_tag) is None
                or any(c in parent_tag for c in "[]<>")):
            raise ValueError("unsafe_recurring_etag")
        parent = member.rpartition("/")[0] + "/"
        return {
            "If-None-Match": "*",
            "If": f"<{self._origin}{parent}> ([{parent_tag}])",
            "Cache-Control": "no-cache",
        }

    @staticmethod
    def _timeout(value):
        if type(value) not in (float, int) or not 0 < value <= PER_CALL_TIMEOUT_S:
            raise ValueError("recurring_timeout_limit")
        return value

    def create_task(self, content: bytes, *, parent_tag: str, timeout: float) -> int:
        if type(content) is not bytes or not 0 < len(content) <= MAX_FILE:
            raise ValueError("recurring_content_limit")
        return self._http._exchange("PUT", self._file, content, {
            **self._headers(self._file, parent_tag),
            "Content-Type": "text/markdown; charset=utf-8",
        }, self._timeout(timeout), MAX_FILE).status

    def create_date_folder(self, level: int, *, parent_tag: str, timeout: float) -> int:
        if type(level) is not int or level not in self._folders:
            raise ValueError("recurring_folder_level")
        member = self._folders[level]
        return self._http._exchange("MKCOL", member, None,
                                    self._headers(member, parent_tag), self._timeout(timeout), MAX_FILE).status
