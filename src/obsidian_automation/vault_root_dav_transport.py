"""#303 V1/B2: bounded HTTPS transport: ``PROPFIND`` plus one fixed OCS GET.

Not constructed by any running service. It only becomes reachable through
``vault_root_dav_verifier`` and therefore only after every provider gate is
VERIFIED. HTTPS only, fixed origin, no proxy, no redirect following, no
retry, no compression, and the byte cap is enforced while reading. The only
other request is a GET of ``OCS_USER_PATH`` (gate A enrollment, P3-A).
"""
from __future__ import annotations

import base64
import http.client
import io
import ssl
import time
from urllib.parse import urlsplit

from .vault_root_dav_verifier import DavResponse, DavTransportError

_READ_CHUNK = 16 * 1024
OCS_USER_PATH = "/ocs/v1.php/cloud/user?format=json"


class _DeadlineRaw(io.RawIOBase):
    """Unbuffered socket reader which reapplies the remaining deadline per read."""

    def __init__(self, raw, sock, deadline):
        self._raw, self._sock, self._deadline = raw, sock, deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("response deadline")
        self._sock.settimeout(remaining)
        return self._raw.readinto(buffer)

    def close(self):
        if not self.closed:
            self._raw.close()
        super().close()


class _DeadlineSocket:
    """HTTPResponse makefile facade; leaves the real (including SSL) socket intact."""

    def __init__(self, sock, deadline):
        self._sock, self._deadline = sock, deadline

    def makefile(self, mode, buffering=None):
        raw = self._sock.makefile(mode, buffering=0)
        return io.BufferedReader(_DeadlineRaw(raw, self._sock, self._deadline))


class HttpsDavTransport:
    def __init__(self, origin: str, user: str, password: str, *,
                 context: ssl.SSLContext | None = None, connection_factory=None):
        parts = urlsplit(origin)
        if (parts.scheme != "https" or not parts.hostname or parts.path
                or parts.query or parts.fragment or parts.username or parts.password):
            raise ValueError("invalid_origin")
        if (type(user) is not str or type(password) is not str or not user
                or not password or ":" in user
                or any(ord(c) < 32 for c in user + password)):
            raise ValueError("invalid_credentials")
        self._origin = origin
        self._host = parts.hostname
        self._port = parts.port or 443
        token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        self._authorization = "Basic " + token
        self._context = context or ssl.create_default_context()
        self._factory = connection_factory or http.client.HTTPSConnection

    def __repr__(self) -> str:  # never show credentials in logs/tracebacks
        return "HttpsDavTransport(<redacted>)"

    def propfind(self, origin: str, href: str, depth: str, body: bytes, *,
                 timeout: float, max_bytes: int) -> DavResponse:
        if origin != self._origin:
            raise DavTransportError("origin_mismatch")
        if depth not in ("0", "1") or not href.startswith("/") or not href.isascii():
            raise DavTransportError("invalid_request")
        return self._exchange("PROPFIND", href, body, {
            "Depth": depth, "Content-Type": "application/xml; charset=utf-8",
        }, timeout, max_bytes)

    def ocs_current_user(self, origin: str, *, timeout: float,
                         max_bytes: int) -> DavResponse:
        """GET of the fixed OCS current-user endpoint; nothing else."""
        if origin != self._origin:
            raise DavTransportError("origin_mismatch")
        return self._exchange("GET", OCS_USER_PATH, None, {
            "OCS-APIRequest": "true", "Accept": "application/json",
        }, timeout, max_bytes)

    def _exchange(self, method: str, href: str, body: bytes | None,
                  headers: dict, timeout: float, max_bytes: int, *, complete_read: bool = False) -> DavResponse:
        # Budget all stages we can observe. DNS/connect setup can still
        # exceed a socket timeout (e.g. during OS name resolution).
        deadline = time.monotonic() + timeout

        def shrink_timeout() -> None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DavTransportError("timeout")
            if conn.sock is not None:
                conn.sock.settimeout(remaining)

        conn = self._factory(self._host, self._port, timeout=timeout,
                             context=self._context)
        response = None
        try:
            conn.request(method, href, body=body, headers={
                "Authorization": self._authorization,
                "Accept-Encoding": "identity", **headers,
            })
            shrink_timeout()
            if complete_read and isinstance(conn, http.client.HTTPConnection):
                # Bind to the socket used by HTTPResponse, not conn.sock:
                # HTTPConnection clears the latter for Connection: close.
                response_class = conn.response_class

                def timed_response(sock, *args, **kwargs):
                    return response_class(_DeadlineSocket(sock, deadline), *args, **kwargs)

                conn.response_class = timed_response
            response = conn.getresponse()
            declared = response.getheader("Content-Length")
            if complete_read:
                # Census accepts length-framed representations only. Neither
                # EOF nor a partial/continued page establishes completeness.
                if (declared is None or not declared.isascii() or not declared.isdecimal()
                        or response.getheader("Transfer-Encoding") is not None
                        or response.getheader("Content-Encoding") not in (None, "", "identity")
                        or any(response.getheader(h) is not None for h in
                               ("Content-Range", "Link", "X-Next-Page", "X-NC-Next-Page"))
                        or response.getheader("X-NC-Has-More", "false").lower() not in ("false", "0")
                        or (method == "GET" and (not headers.get("If-Match")
                                                 or response.getheader("ETag") != headers["If-Match"]))):
                    raise DavTransportError("incomplete")
            if declared is not None and (not declared.isdecimal()
                                         or int(declared) > max_bytes):
                raise DavTransportError("oversize")
            chunks, total = [], 0
            while True:
                shrink_timeout()
                # read1: at most one socket read, so the deadline is checked
                # between reads instead of after a full buffered chunk.
                part = response.read1(_READ_CHUNK)
                if not part:
                    break
                total += len(part)
                if total > max_bytes:
                    raise DavTransportError("oversize")
                chunks.append(part)
            # read1() may return EOF instead of IncompleteRead. A truncated
            # prefix is not a verified GET (even if its digest is expected).
            if declared is not None and total != int(declared):
                raise DavTransportError("incomplete")
            return DavResponse(
                status=response.status,
                content_type=response.getheader("Content-Type", ""),
                content_encoding=response.getheader("Content-Encoding", ""),
                redirected=300 <= response.status < 400,
                body=b"".join(chunks),
            )
        except DavTransportError:
            raise
        except (TimeoutError, OSError) as err:
            raise DavTransportError(
                "timeout" if isinstance(err, TimeoutError) else "connect") from None
        except (http.client.HTTPException, ValueError):
            raise DavTransportError("connect") from None
        finally:
            try:
                if response is not None:
                    response.close()
            finally:
                conn.close()
