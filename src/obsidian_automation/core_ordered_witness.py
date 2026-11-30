"""Passive evidence for one *actual* ordered transport call. Not a second executor.

The managed transport validates preflight and the desired state (managed keys
only for appearance). This witness additionally checks the scope, completeness
and per-path operation sequence of those same reads. Never consult or replay
older plan/receipt files to manufacture this evidence.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import os
import re
import stat

from .core_live_reconciliation import _binding
from .core_ordered_observation import (
    CoreConflictObservation, CoreOrderedObservation, audit_scope, project_conflict, project_ordered,
)
from .core_promotion import CORE_REPOSITORY, MAX_PROMOTION_CHANGES, PROMOTION_POLICY_VERSION, promotion_plan_sha256
from .core_promotion_transport import (
    ConditionalPutReadbackConflict, HTTPResponse, MAX_REMOTE_RESPONSE_BYTES, PromotionReceipt, PromotionTransportNetworkError,
)
from .managed_promotion_transport import APPEARANCE_PATH
from .webdav_create import build_target_url


def private_artifact_matches(directory, leaf, digest):
    """Producer only, fixed content-addressed leaf under its locked state. Never send file data to the Dashboard."""
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    directory_fd = os.open(directory, flags | os.O_DIRECTORY)
    try:
        parent = os.fstat(directory_fd)
        if parent.st_uid != os.geteuid() or parent.st_mode & 0o022:
            return False
        fd = os.open(leaf, flags | os.O_NONBLOCK, dir_fd=directory_fd)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                    or info.st_uid != os.geteuid() or not 0 < info.st_size <= 32 * 1024 * 1024):
                return False
            contents = sha256()
            remaining = info.st_size
            while remaining:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    return False
                contents.update(chunk)
                remaining -= len(chunk)
            # Compare inode identity/ctime, not the read-updated access time.
            def key(s):
                return s.st_dev, s.st_ino, s.st_ctime_ns, s.st_size
            return (contents.hexdigest() == digest and key(os.fstat(fd)) == key(info)
                    and key(os.stat(leaf, dir_fd=directory_fd, follow_symlinks=False)) == key(info))
        finally:
            os.close(fd)
    finally:
        os.close(directory_fd)


@dataclass(frozen=True, slots=True)
class _Event:
    method: str
    status: int | None
    etag: str | None = None
    content_sha256: str | None = None


class OrderedWitness:
    def __init__(self, plan, base_url, username, request):
        self.started = datetime.now(timezone.utc)
        self.plan, self.user, self.request = plan, username, request
        self.scope = audit_scope(_binding(base_url, username), plan.policy_sha256)
        self.valid = 1 <= len(plan.changes) <= MAX_PROMOTION_CHANGES
        self.traces = {build_target_url(base_url, change.path): [] for change in plan.changes} if self.valid else {}
        self.valid = self.valid and len(self.traces) == len(plan.changes)
        self._last_event = None
        self._refused_read_at = None

    def __call__(self, **opts):
        # Forward the original options *once*. Witness bookkeeping never asks
        # for a GET of its own and cannot change the writer's inputs or response.
        try:
            result = self.request(**opts)
        except PromotionTransportNetworkError:
            self._observe(opts, None)
            raise
        except Exception:
            self.valid = False
            raise
        self._observe(opts, result)
        return result

    def _observe(self, opts, response):
        self._refused_read_at = None
        if not self.valid:
            return
        events = self.traces.get(opts["target_url"])
        method = opts["method"]
        if (events is None or len(events) >= 3 or opts["username"] != self.user
                or (response is not None and (type(response) is not HTTPResponse or type(response.status) is not int))):
            self.valid = False
            return
        status = response.status if response is not None else None
        if method == "GET":
            if status != 404 and not (status == 200 and response.complete_get is True and type(response.body) is bytes
                                      and len(response.body) <= MAX_REMOTE_RESPONSE_BYTES):
                self.valid = False
                return
            # No body, URL, credential, file names or ETags in the status record.
            etag = response.etag
            if (status == 200 and len(events) == 2 and self._last_event is events[1]
                    and events[1].method == "PUT" and events[1].status == 412):
                self._refused_read_at = datetime.now(timezone.utc)
            events.append(_Event(method, status, etag if type(etag) is str and len(etag) <= 1024 else None,
                                 sha256(response.body).hexdigest() if status == 200 else None))
        elif method in ("PUT", "DELETE"):
            guards = {k: v for k, v in opts["headers"].items() if k.lower() in ("if-match", "if-none-match")}
            if len(events) != 1 or events[0].method != "GET":
                self.valid = False
                return
            tag = events[0].etag
            if events[0].status == 404:
                guarded = method == "PUT" and guards == {"If-None-Match": "*"}
            else:
                # Exactly one strong entity-tag. A comma *inside* one opaque
                # tag is fine; a list of alternative tags is not this guard.
                guarded = (type(tag) is str and re.fullmatch(r'"[\x21\x23-\x7e\x80-\xff]*"', tag) is not None
                           and guards == {"If-Match": tag})
            self.valid = self.valid and guarded
            body = opts.get("body")
            sent = (sha256(body).hexdigest() if method == "PUT" and status == 412 and type(body) is bytes
                    and len(body) <= MAX_REMOTE_RESPONSE_BYTES else None)
            events.append(_Event(method, status, content_sha256=sent))
        else:
            self.valid = False
            return
        self._last_event = events[-1]

    def conflict(self, failure: ConditionalPutReadbackConflict) -> CoreConflictObservation | None:
        """Verify the final PUT/GET pair for *this failed change*, not an earlier 412 in the plan."""
        plan, at = self.plan, self._refused_read_at
        if (not self.valid or type(failure) is not ConditionalPutReadbackConflict or at is None or at < self.started
                or plan.source_repository != CORE_REPOSITORY or plan.policy_version != PROMOTION_POLICY_VERSION):
            return None
        for change, events in zip(plan.changes, self.traces.values(), strict=True):
            if change != failure.change:
                continue
            remote = failure.readback
            if (change.path != remote.path or change.action not in ("create", "update")
                    or len(events) != 3 or self._last_event is not events[-1]):
                return None
            first, put, last = events
            if (first.method != "GET" or first.status != (404 if change.action == "create" else 200)
                    or put.method != "PUT" or put.status != 412 or put.content_sha256 is None
                    or last.method != "GET" or last.status != 200 or remote.status_code != 200
                    or last.content_sha256 != remote.content_sha256 or last.content_sha256 == put.content_sha256):
                return None
            # The typed Appearance failure comes only after its managed keys
            # did not match. The merged PUT can include unrelated private keys.
            if not (change.path == APPEARANCE_PATH and change.action == "update"):
                if (first.content_sha256 != change.before_sha256 or put.content_sha256 != change.after_sha256
                        or last.content_sha256 == change.before_sha256):
                    return None
            e = CoreConflictObservation(at, plan.base_commit, plan.head_commit, self.scope, promotion_plan_sha256(plan))
            return e if project_conflict(e, now=datetime.now(timezone.utc)) is not None else None
        return None

    def finish(self, receipt, digest, checkpoint):
        plan = self.plan
        if (not self.valid or type(receipt) is not PromotionReceipt or plan.source_repository != CORE_REPOSITORY
                or plan.policy_version != PROMOTION_POLICY_VERSION or receipt.policy_version != plan.policy_version
                or (receipt.base_commit, receipt.head_commit, receipt.policy_sha256) !=
                   (plan.base_commit, plan.head_commit, plan.policy_sha256)
                or receipt.plan_sha256 != promotion_plan_sha256(plan)
                or digest != sha256(receipt.to_json_bytes()).hexdigest()
                or (checkpoint.source_repository, checkpoint.last_observed_core_commit,
                    checkpoint.policy_version, checkpoint.policy_sha256) !=
                   (CORE_REPOSITORY, plan.head_commit, plan.policy_version, plan.policy_sha256)
                or len(receipt.outcomes) != len(plan.changes)):
            return None
        counts = Counter()
        # Traces were initialized in plan order. A count alone would miss a
        # read of A twice instead of the final observation of B.
        for change, item, events in zip(plan.changes, receipt.outcomes, self.traces.values(), strict=True):
            if ((change.action, change.path, change.before_sha256, change.after_sha256) !=
                    (item.action, item.path, item.before_sha256, item.after_sha256)):
                return None
            expected = 404 if change.action == "delete" else 200
            if not events or events[-1].method != "GET" or events[-1].status != expected:
                return None
            # Appearance updates are compared by their *managed* JSON keys by
            # the primary transport. Do not claim its preserved private keys
            # equal Core. Every other change must match the actual full digest.
            semantic = change.path == APPEARANCE_PATH and change.action == "update"
            if not semantic and events[-1].content_sha256 != change.after_sha256:
                return None
            if item.result == "already_applied":
                if len(events) != 1:
                    return None
            else:
                if (len(events) != 3 or events[0].method != "GET"
                        or events[0].status != (404 if change.action == "create" else 200)
                        or (not semantic and events[0].content_sha256 != change.before_sha256)
                        or events[1].method != ("DELETE" if change.action == "delete" else "PUT")):
                    return None
                status = events[1].status
                if item.result != ("applied" if type(status) is int and 200 <= status < 300 else "recovered"):
                    return None
            counts[item.result] += 1
        when = datetime.fromisoformat(receipt.completed_at)
        observation = CoreOrderedObservation(when, plan.base_commit, plan.head_commit, self.scope, digest,
                                             counts["applied"], counts["recovered"], counts["already_applied"])
        if project_ordered(observation, now=datetime.now(timezone.utc)) is None or when < self.started:
            return None
        return observation
