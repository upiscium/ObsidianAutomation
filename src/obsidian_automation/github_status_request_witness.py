"""Passive metadata from *this invocation* of the existing Project Status Writer."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
import hashlib
import re
import uuid

from .core_promotion_transport import PromotionTransportNetworkError, _real_http_request
from .github_pipeline_evidence import parse_producer_receipt
from .github_project_status_mutation import ProjectStatusMutationConflict, ProjectStatusMutationRejected
from .github_status_request_file import record_request_event, read_bound_result
from .github_status_request_history import RequestEvent
from .webdav_create import build_target_url

DEFAULT_TRANSPORT = partial(_real_http_request, observe_framing=True)
_AMBIGUOUS = frozenset((None, 500, 502, 503, 504))  # None: a thrown PUT transport error
_STRONG_ETAG = re.compile(r'"[\x21\x23-\x7e\x80-\xff]*"')


def request_key(*, base_url: str, project_path: str, username: str, proposal_sha256: str) -> str:
    """Bind the frozen request to its actual URL and account, not its password."""
    if not username or not re.fullmatch("[0-9a-f]{64}", proposal_sha256):
        raise ValueError("invalid_request_binding")
    digest = hashlib.sha256(b"github-project-status-request-witness\x00v1\x00")
    for value in (build_target_url(base_url, project_path), username, proposal_sha256):
        if len(value) > 4096:
            raise ValueError("invalid_request_binding")
        encoded = value.encode("utf-8")
        if len(encoded) > 4096:
            raise ValueError("invalid_request_binding")
        digest.update(len(encoded).to_bytes(4, "big") + encoded)
    return digest.hexdigest()


@dataclass(frozen=True)
class _Call:
    method: str
    status: int | None
    digest: str
    tag: str | None
    complete: bool


class PassiveWitness:
    """Keep at most three operations' metadata. Never retain credentials or note bodies."""

    def __init__(self, *, target_url: str):
        self.target_url = target_url
        self.calls: list[_Call] = []
        self.invalid = False

    def _observe(self, req, response):
        try:
            method = req["method"]
            if self.invalid or len(self.calls) >= 3 or req["target_url"] != self.target_url or method not in ("GET","PUT"):
                self.invalid = True
                return
            data = response.body if method == "GET" else req["body"]
            tag = response.etag if method == "GET" else req["headers"].get("If-Match")
            self.calls.append(_Call(method, response.status if response is not None else None,
                                    hashlib.sha256(data).hexdigest(), tag,
                                    response is not None and response.complete is True))
        except Exception:
            self.invalid = True  # instrumentation must not change the writer's return/exception

    def __call__(self, **req):
        try:
            response = DEFAULT_TRANSPORT(**req)
        except PromotionTransportNetworkError:
            self._observe(req, None)
            raise
        self._observe(req, response)
        return response

    def _conditional(self):
        if self.invalid or len(self.calls) < 2:
            return False
        read, put = self.calls[:2]
        return (read.method == "GET" and read.status == 200 and read.complete
                and put.method == "PUT" and isinstance(read.tag, str) and _STRONG_ETAG.fullmatch(read.tag) is not None
                and put.tag == read.tag)

    def proves_update(self, before: str, after: str, outcome: str) -> bool:
        if len(self.calls) != 3 or not self._conditional():
            return False
        read, put, final = self.calls
        ack = put.status is not None and 200 <= put.status < 300
        return (read.digest == before and put.digest == after and before != after
                and final.method == "GET" and final.complete and final.status == 200 and final.digest == after
                and ((outcome == "applied" and ack) or (outcome == "recovered" and put.status in _AMBIGUOUS)))

    def proves_no_change(self, expected_after_sha256: str) -> bool:
        return (not self.invalid and len(self.calls) == 1 and self.calls[0].method == "GET"
                and self.calls[0].status == 200 and self.calls[0].complete
                and self.calls[0].digest == expected_after_sha256)

    def classify_exception(self, exc):
        if isinstance(exc, (ProjectStatusMutationConflict, ProjectStatusMutationRejected)):
            if len(self.calls) == 2 and self._conditional() and self.calls[-1].status == exc.http_status:
                if exc.reason_code == "etag_cas_conflict" and exc.http_status == 412:
                    return "cas_conflict"
                if exc.reason_code == "authority_rejection" and exc.http_status in (401, 403):
                    return "authority_rejected"
            return "rejected"  # no claim about which HTTP response
        return "failed"  # invocation failed; effect/retry eligibility unknown


class Attempt(PassiveWitness):
    """Best-effort producer observation; cannot admit a request or perform any retry."""

    @classmethod
    def begin(cls, proposal, raw, *, base_url, username):
        try:
            if raw != proposal.canonical_bytes or hashlib.sha256(raw).hexdigest() != proposal.sha256:
                return None
            obj = cls(target_url=build_target_url(base_url, proposal.project_path))
            key = request_key(base_url=base_url, project_path=proposal.project_path,
                              username=username, proposal_sha256=proposal.sha256)
            start = datetime.now(timezone.utc)
            obj.start = RequestEvent(key, uuid.uuid4().hex, start, start, "started")
            record_request_event(obj.start)
            return obj
        except Exception:
            return None

    def _finish(self, kind, at):
        record_request_event(RequestEvent(self.start.key, self.start.attempt, self.start.started_at, at, kind))

    def failed(self, exc):
        try:
            self._finish(self.classify_exception(exc), datetime.now(timezone.utc))
        except Exception:
            pass

    def finished(self, proposal, result, data):
        kind = "unverified"
        try:
            now = datetime.now(timezone.utc)
            # Only an exact persisted producer result from THIS call qualifies;
            # a pre-existing result with a matching name or request hash is not enough.
            receipt = parse_producer_receipt(data, kind="status", now=now)
            if (self.start.started_at <= receipt.completed_at <= now
                    and data == result.to_json_bytes() == read_bound_result(proposal.sha256)
                    and receipt.proposal_sha256 == proposal.sha256
                    and (result.project_path,result.repository,result.expected_status,result.desired_status) ==
                        (proposal.project_path,proposal.repository,proposal.expected_status,proposal.desired_status)):
                if self.proves_update(result.before_content_sha256, result.after_content_sha256, result.outcome):
                    kind = "verified"
                elif result.outcome == "already_desired" and self.proves_no_change(result.after_content_sha256):
                    kind = "no_change"
        except Exception:
            pass
        try:
            self._finish(kind, datetime.now(timezone.utc))
        except Exception:
            pass
