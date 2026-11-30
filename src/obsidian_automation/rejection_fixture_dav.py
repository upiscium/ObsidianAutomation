"""Narrow synthetic loopback DAV client for rejected-selection recovery."""
from __future__ import annotations

import http.client
import re
import socket
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from .artifact_lifecycle import ArtifactLifecycleError
from .human_projection import MAX_MARKDOWN_BYTES
from .rejection_check_dav import DAVCheckError, is_strong_tag, read_representation, representation_length
from .validation_rejection_cleanup import _target


_INSTANCE = re.compile(r"[0-9a-f]{64}\Z")


def _require_isolated_fixture() -> None:
    # Loopback alone is not a promise that the service is synthetic. This
    # client will not even open a socket on a regular host or a networked
    # container. The instance handshake below qualifies the *connected* peer.
    try:
        mappings = [tuple(map(int, row.split())) for row in Path("/proc/self/uid_map").read_text().splitlines()]
        ok = (any(inside == 0 and outside > 0 for inside, outside, _ in mappings)
              and [name for _, name in socket.if_nameindex()] == ["lo"])
    except (ValueError, OSError):
        ok = False
    if not ok:
        raise DAVCheckError("isolated_fixture_required")


@dataclass(frozen=True)
class FixtureEndpoint:
    port: int
    instance: str

    def __post_init__(self) -> None:
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise DAVCheckError("dav_unavailable")
        if not isinstance(self.instance, str) or _INSTANCE.fullmatch(self.instance) is None:
            raise DAVCheckError("target_unqualified")


class RejectionFixtureDAV:
    def __init__(self, endpoint: FixtureEndpoint):
        if not isinstance(endpoint, FixtureEndpoint):
            raise DAVCheckError("dav_unavailable")
        self.endpoint = endpoint

    def _path(self, generation_id: str, stage: str) -> str:
        try:
            target = _target(generation_id, stage)
        except (ArtifactLifecycleError, TypeError):
            raise DAVCheckError("target_unqualified") from None
        return f"/__oa309_fixture_v1__/{self.endpoint.instance}/dav/{target}"

    @contextmanager
    def _connection(self):
        _require_isolated_fixture()
        conn = http.client.HTTPConnection("127.0.0.1", self.endpoint.port, timeout=2)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _response(self, conn, method, path, headers):
        response = None
        try:
            conn.request(method, path, headers={"X-OA309-Fixture": self.endpoint.instance, **headers})
            response = conn.getresponse()
            scopes = response.headers.get_all("X-OA309-Fixture", [])
            if response.headers.defects or scopes != [self.endpoint.instance]:
                raise DAVCheckError("representation_unconfirmed")
            yield response
        except (OSError, http.client.HTTPException):
            raise DAVCheckError("dav_unavailable") from None
        finally:
            if response is not None:
                response.close()

    def _get(self, conn, path):
        with self._response(conn, "GET", path, {"Accept-Encoding": "identity"}) as response:
            if response.status == 404:
                if representation_length(response) != 0 or response.headers.get_all("ETag"):
                    raise DAVCheckError("representation_unconfirmed")
                return None, False
            if response.status != 200:
                raise DAVCheckError("dav_unavailable")
            return read_representation(response), not response.will_close

    def get(self, *, generation_id: str, stage: str) -> tuple[bytes, str] | None:
        path = self._path(generation_id, stage)
        with self._connection() as conn:
            value, _ = self._get(conn, path)
            return value

    @contextmanager
    def checked_target(
        self, *, generation_id: str, stage: str, etag: str, original: bytes,
    ) -> Iterator[Callable[[], int]]:
        """Qualify the instance, bytes and tag, then issue at most one CAS on that very socket."""
        if not is_strong_tag(etag):
            raise DAVCheckError("etag_unqualified")
        path = self._path(generation_id, stage)
        if type(original) is not bytes or not 0 < len(original) <= MAX_MARKDOWN_BYTES:
            raise DAVCheckError("original_unqualified")
        with self._connection() as conn:
            remote, keep_alive = self._get(conn, path)
            if remote is None:
                raise DAVCheckError("unexpected_absence")
            if remote[0] != original:
                raise DAVCheckError("content_changed")
            if remote[1] != etag:
                raise DAVCheckError("etag_changed")
            peer = conn.sock
            if not keep_alive or peer is None:
                raise DAVCheckError("fixture_connection_not_pinned")
            conn.auto_open = 0  # never reconnect a DELETE to a reassigned loopback port
            allowed = True
            def send():
                nonlocal allowed
                if not allowed or conn.sock is not peer:
                    raise DAVCheckError("fixture_connection_not_pinned")
                allowed = False
                return self._conditional_delete(conn, path, etag)
            try:
                yield send
            finally:
                allowed = False

    def _conditional_delete(self, conn, path: str, etag: str) -> int:
        with self._response(conn, "DELETE", path, {"If-Match": etag}) as response:
            if response.status == 200:
                if representation_length(response) != 0 or response.read(1):
                    raise DAVCheckError("representation_unconfirmed")
            elif response.status == 204:
                if any(
                    response.headers.get_all(name)
                    for name in ("Content-Length", "Transfer-Encoding", "Content-Range", "Content-Encoding")
                ):
                    raise DAVCheckError("representation_unconfirmed")
            if not 200 <= response.status <= 599:
                raise DAVCheckError("dav_unavailable")
            # The executor journals the exact status. In particular, a 412
            # is a terminal refusal, not an ambiguous transport exception.
            return response.status
