"""Bounded, write-free observation of synthetic loopback DAV representations."""
from __future__ import annotations

import http.client
import re
from dataclasses import dataclass

from .artifact_lifecycle import ArtifactLifecycleError
from .human_projection import MAX_MARKDOWN_BYTES
from .validation_rejection_cleanup import _target


class DAVCheckError(Exception):
    """Safe fixed-code failure from a synthetic DAV check."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


_ETAG = re.compile(r'"[\x21\x23-\x7e]*"\Z')
_LENGTH = re.compile(r"(?:0|[1-9][0-9]{0,5})\Z")


def is_strong_tag(value: object) -> bool:
    return isinstance(value, str) and 2 <= len(value) <= 256 and _ETAG.fullmatch(value) is not None


def representation_length(response: http.client.HTTPResponse) -> int:
    headers = response.headers
    cl = headers.get_all("Content-Length", [])
    if headers.defects or len(cl) != 1 or not _LENGTH.fullmatch(cl[0]) or int(cl[0]) > MAX_MARKDOWN_BYTES:
        raise DAVCheckError("representation_unconfirmed")
    if headers.get_all("Transfer-Encoding") or headers.get_all("Content-Range"):
        raise DAVCheckError("representation_unconfirmed")
    coding = headers.get_all("Content-Encoding", [])
    if len(coding) > 1 or (coding and coding[0].lower() != "identity"):
        raise DAVCheckError("representation_unconfirmed")
    return int(cl[0])


def read_representation(response: http.client.HTTPResponse, if_match: str | None = None) -> tuple[bytes, str]:
    length = representation_length(response)
    tags = response.headers.get_all("ETag", [])
    if len(tags) != 1 or not is_strong_tag(tags[0]):
        raise DAVCheckError("etag_unqualified")
    if if_match is not None and tags[0] != if_match:
        raise DAVCheckError("etag_changed")
    try:
        body = response.read(length + 1)
    except http.client.IncompleteRead:
        raise DAVCheckError("representation_unconfirmed") from None
    if len(body) != length:
        raise DAVCheckError("representation_unconfirmed")
    return body, tags[0]


@dataclass(frozen=True)
class LoopbackRecheckDAV:
    port: int

    def __post_init__(self) -> None:
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise DAVCheckError("dav_unavailable")

    def get(
        self, *, generation_id: str, stage: str, if_match: str | None = None,
    ) -> tuple[bytes, str]:
        if if_match is not None and not is_strong_tag(if_match):
            raise DAVCheckError("etag_unqualified")
        try:
            path = "/dav/" + _target(generation_id, stage)
        except (ArtifactLifecycleError, TypeError):
            raise DAVCheckError("target_unqualified") from None
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        response = None
        try:
            conn.request("GET", path, headers={"Accept-Encoding": "identity",
                                               **({"If-Match": if_match} if if_match is not None else {})})
            response = conn.getresponse()
            if response.status == 412:
                raise DAVCheckError("etag_changed")
            if response.status == 404:
                raise DAVCheckError("target_missing")
            if response.status != 200:
                raise DAVCheckError("dav_unavailable")
            return read_representation(response, if_match)
        except DAVCheckError:
            raise
        except http.client.IncompleteRead:
            raise DAVCheckError("representation_unconfirmed") from None
        except (OSError, http.client.HTTPException):
            raise DAVCheckError("dav_unavailable") from None
        finally:
            if response is not None:
                response.close()
            conn.close()
