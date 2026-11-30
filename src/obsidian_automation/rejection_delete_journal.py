"""Bounded Sync-owned immutable journal for synthetic #309 deletion attempts."""
from __future__ import annotations

from dataclasses import dataclass

from .artifact_lifecycle import ArtifactLifecycleError, _canonical_json_bytes, _decode_json_object, sha256_bytes
from .rejection_check_dav import DAVCheckError, is_strong_tag
from .rejection_fixture_dav import FixtureEndpoint
from .rejection_observer_current import PreflightKey
from .rejection_publication_fence import _entry_bytes, store_sync_record
from .validation_rejection_cleanup import STAGES, _target

MAX_ATTEMPTS = 2
_SUFFIX = ".delete-intent-v1.json"
_LIMIT = 8192
_KIND = "synthetic_rejection_delete_intent"


class JournalError(ArtifactLifecycleError):
    """A durable intent or progress slot is missing, conflicting or invalid."""


@dataclass(frozen=True)
class DeleteIntent:
    key: PreflightKey
    endpoint: FixtureEndpoint
    validators: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        if not isinstance(self.key, PreflightKey) or not isinstance(self.endpoint, FixtureEndpoint):
            raise JournalError("invalid delete intent pins")
        if (not isinstance(self.validators, tuple) or len(self.validators) != len(STAGES)
                or any(not isinstance(x, tuple) or len(x) != 2 or x[0] != stage or not is_strong_tag(x[1])
                       for stage, x in zip(STAGES, self.validators))):
            raise JournalError("invalid delete intent validators")

    @property
    def sha256(self) -> str:
        return sha256_bytes(_intent_bytes(self))


@dataclass(frozen=True)
class Progress:
    replies: tuple[int | str | None, ...]
    settled: str | None


def _intent_obj(i: DeleteIntent) -> dict:
    return {"record_version": 1, "kind": _KIND, "job_id": i.key.job_id,
            "generation_id": i.key.generation_id, "proof_sha256": i.key.sha256,
            "endpoint": {"port": i.endpoint.port, "instance": i.endpoint.instance},
            "targets": [{"stage": s, "target": _target(i.key.generation_id, s),
                         "validator": tag} for s, tag in i.validators]}


def _intent_bytes(i: DeleteIntent) -> bytes:
    return _canonical_json_bytes(_intent_obj(i))


def _intent_name(key):
    return key.generation_id + _SUFFIX


def _hold_name(key):
    return key.generation_id + ".delete-hold-v1.json"


def _parse_intent(raw, key, endpoint):
    try:
        o = _decode_json_object(raw, label="delete intent")
        expected = {"record_version": 1, "kind": _KIND, "job_id": key.job_id,
                    "generation_id": key.generation_id, "proof_sha256": key.sha256,
                    "endpoint": {"port": endpoint.port, "instance": endpoint.instance}}
        if any(o.get(k) != v for k, v in expected.items()) or type(o.get("record_version")) is not int:
            raise ValueError
        targets = o["targets"]
        if not isinstance(targets, list) or len(targets) != len(STAGES):
            raise ValueError
        validators = tuple((x["stage"], x["validator"]) for x in targets)
        intent = DeleteIntent(key, endpoint, validators)
        if _intent_bytes(intent) != raw or targets != _intent_obj(intent)["targets"]:
            raise ValueError
        return intent
    except (ArtifactLifecycleError, KeyError, TypeError, ValueError, RecursionError):
        raise JournalError("invalid or foreign delete intent") from None


def _read(fd, name):
    try:
        return _entry_bytes(fd, name, limit=_LIMIT, fence=True)
    except ArtifactLifecycleError as exc:
        raise JournalError("unsafe journal slot") from exc


def load_intent(fd, key, endpoint):
    name = _intent_name(key)
    raw = _read(fd, name)
    if raw is None:
        if (_read(fd, _hold_name(key)) is not None
                or any(_read(fd, _slot_name(key, s, a, t)) is not None
                       for s in STAGES for a in range(1, MAX_ATTEMPTS + 1) for t in ("start", "reply", "settled"))):
            raise JournalError("orphaned generation journal slots")
        return None
    return _parse_intent(raw, key, endpoint)


def observed_intent(fd: int, key: PreflightKey) -> DeleteIntent:
    """Historical decoding for reporting, NOT an independently enrolled endpoint or effect grant."""
    raw = _read(fd, _intent_name(key))
    if raw is None:
        raise JournalError("missing delete intent")
    try:
        endpoint = _decode_json_object(raw, label="historical intent")["endpoint"]
        return _parse_intent(raw, key, FixtureEndpoint(endpoint["port"], endpoint["instance"]))
    except (ArtifactLifecycleError, DAVCheckError, KeyError, TypeError, ValueError, RecursionError):
        raise JournalError("unverified historical intent") from None


def save_intent(fd, intent):
    prior = load_intent(fd, intent.key, intent.endpoint)
    if prior is not None and prior != intent:
        raise JournalError("conflicting delete intent")
    try:
        store_sync_record(fd, _intent_name(intent.key), _intent_bytes(intent))
    except (OSError, ArtifactLifecycleError) as exc:
        raise JournalError("delete intent not committed") from exc


def _slot_name(key, stage, attempt, kind):
    return f"{key.generation_id}.delete-{STAGES.index(stage)}-{attempt}-{kind}-v1.json"


def _slot_bytes(intent, stage, attempt, kind, value):
    return _canonical_json_bytes({"record_version": 1, "kind": "synthetic_delete_" + kind,
                                  "intent_sha256": intent.sha256, "stage": stage, "attempt": attempt, "value": value})


def _put(fd, intent, stage, attempt, kind, value):
    if not isinstance(intent, DeleteIntent) or stage not in STAGES or type(attempt) is not int or not 1 <= attempt <= MAX_ATTEMPTS:
        raise JournalError("invalid journal slot")
    try:
        store_sync_record(fd, _slot_name(intent.key, stage, attempt, kind),
                          _slot_bytes(intent, stage, attempt, kind, value))
    except (OSError, ArtifactLifecycleError) as exc:
        raise JournalError("journal slot not committed") from exc


def record_start(fd, intent, stage, attempt):
    _put(fd, intent, stage, attempt, "start", True)


def record_reply(fd, intent, stage, attempt, reply):
    if reply != "unknown" and (type(reply) is not int or not 200 <= reply <= 599):
        raise JournalError("invalid reply")
    _put(fd, intent, stage, attempt, "reply", reply)


def record_absent(fd, intent, stage, attempt, settled):
    if settled not in ("absent_after_ack", "absent_after_uncertain"):
        raise JournalError("invalid settlement")
    _put(fd, intent, stage, attempt, "settled", settled)


HOLD_REASONS = frozenset({"target_reappeared", "ack_not_absent", "content_changed",
                          "etag_changed", "unexpected_absence"})


def _hold_bytes(intent, stage, reason):
    if stage not in STAGES or reason not in HOLD_REASONS:
        raise JournalError("invalid cleanup hold")
    return _canonical_json_bytes({"record_version": 1, "kind": "synthetic_delete_hold",
                                  "intent_sha256": intent.sha256, "stage": stage, "reason": reason})


def record_hold(fd, intent, stage, reason):
    store_sync_record(fd, _hold_name(intent.key), _hold_bytes(intent, stage, reason))


def load_hold(fd, intent) -> tuple[str, str] | None:
    raw = _read(fd, _hold_name(intent.key))
    if raw is None:
        return None
    try:
        data = _decode_json_object(raw, label="cleanup hold")
        stage, reason = data["stage"], data["reason"]
        if _hold_bytes(intent, stage, reason) != raw:
            raise ValueError
        return stage, reason
    except (ArtifactLifecycleError, KeyError, TypeError, ValueError, RecursionError):
        raise JournalError("invalid or foreign cleanup hold") from None


def uncertain(reply: int | str | None) -> bool:
    return reply == "unknown" or type(reply) is int and (reply == 404 or 500 <= reply <= 599)


def _attempt(fd, intent, stage, attempt):
    entries = {}
    for kind in ("start", "reply", "settled"):
        raw = _read(fd, _slot_name(intent.key, stage, attempt, kind))
        if raw is not None:
            try:
                value = _decode_json_object(raw, label="journal slot")["value"]
                if _slot_bytes(intent, stage, attempt, kind, value) != raw:
                    raise ValueError
                entries[kind] = value
            except (ArtifactLifecycleError, KeyError, TypeError, ValueError, RecursionError):
                raise JournalError("invalid journal slot") from None
    return entries


def load_progress(fd: int, intent: DeleteIntent) -> dict[str, Progress]:
    result = {}
    earlier_settled = True
    for stage in STAGES:
        replies, settled = [], None
        for n in range(1, MAX_ATTEMPTS + 1):
            slots = _attempt(fd, intent, stage, n)
            if not slots:
                continue
            if (not earlier_settled or settled is not None or n != len(replies) + 1
                    or (replies and not uncertain(replies[-1])) or slots.get("start") is not True):
                raise JournalError("out-of-order or orphaned journal slot")
            reply = slots.get("reply")
            if "reply" in slots and reply != "unknown" and (type(reply) is not int or not 200 <= reply <= 599):
                raise JournalError("invalid journal reply")
            if "settled" in slots:
                settled = slots["settled"]
                if not ((settled == "absent_after_ack" and reply in (200, 204))
                        or (settled == "absent_after_uncertain" and uncertain(reply))):
                    raise JournalError("unsupported absence settlement")
            replies.append(reply)
        result[stage] = Progress(tuple(replies), settled)
        earlier_settled = earlier_settled and settled is not None
    return result
