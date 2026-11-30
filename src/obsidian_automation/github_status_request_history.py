"""Correlate observations of the legacy Project Status Writer, not public Git.

The content-addressed proposal *and* its configured destination/account form a
private key. A retry is a new, witnessed invocation for that key, not another
systemd cycle, an idempotent receipt lookup, or an automatic retry policy.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, fields, replace
from datetime import datetime, timedelta, timezone


FAILURES = frozenset(("failed", "cas_conflict", "authority_rejected", "rejected"))
KINDS = FAILURES | {"started", "verified", "no_change", "unverified"}
MAX_EPISODES = 32  # Never discard an open incident or a recovery to fit a new one.
MAX_BYTES = 32768
SCOPE = "project_status_request_in_vault"


@dataclass(frozen=True, slots=True)
class RequestEvent:
    key: str
    attempt: str
    started_at: datetime
    at: datetime
    kind: str


@dataclass(frozen=True, slots=True)
class Episode:
    key: str
    first_failed_at: datetime
    last_failed_at: datetime
    reason: str
    last_retry_started_at: datetime | None = None
    no_change_at: datetime | None = None
    recovery_proof: RequestEvent | None = None

    @property
    def recovered_at(self):
        return self.recovery_proof.at if self.recovery_proof is not None else None


@dataclass(frozen=True, slots=True)
class RequestHistory:
    latest: RequestEvent
    last_verified: RequestEvent | None
    episodes: tuple[Episode, ...]
    incomplete: bool = False


def _hex(v, n):
    return type(v) is str and len(v) == n and re.fullmatch("[0-9a-f]+", v) is not None


def _utc(v):
    return type(v) is datetime and v.tzinfo is timezone.utc


def _require(condition):
    if not condition:
        raise ValueError("invalid_request_history")


def _check_event(e, now):
    _require(type(e) is RequestEvent and _hex(e.key, 64) and _hex(e.attempt, 32)
             and _utc(now) and _utc(e.started_at) and _utc(e.at) and e.started_at <= e.at <= now
             and type(e.kind) is str and e.kind in KINDS
             and (e.kind != "started" or e.started_at == e.at))


def _check(h, now):
    _require(type(h) is RequestHistory and type(h.incomplete) is bool
             and type(h.episodes) is tuple and len(h.episodes) <= MAX_EPISODES)
    _check_event(h.latest, now)
    proof = h.last_verified
    if proof is not None:
        _check_event(proof, now)
        _require(proof.kind == "verified" and proof.at <= h.latest.at)
    if h.latest.kind == "verified":
        _require(h.latest == proof)
    elif proof is not None:
        _require(proof.at < h.latest.started_at)
    previous = {}
    prev_first = None
    for ep in h.episodes:
        _require(type(ep) is Episode and _hex(ep.key, 64)
                 and type(ep.reason) is str and ep.reason in FAILURES
                 and _utc(ep.first_failed_at) and _utc(ep.last_failed_at)
                 and ep.first_failed_at <= ep.last_failed_at <= h.latest.at
                 and (prev_first is None or prev_first < ep.first_failed_at))
        prev_first = ep.first_failed_at
        if ep.key in previous:
            _require(previous[ep.key] is not None and previous[ep.key] < ep.first_failed_at)
        if ep.recovery_proof is not None:
            _check_event(ep.recovery_proof, now)
            _require(ep.recovery_proof.kind == "verified" and ep.recovery_proof.key == ep.key
                     and ep.recovery_proof.started_at == ep.last_retry_started_at)
        previous[ep.key] = ep.recovered_at
        retry = ep.last_retry_started_at
        if ep.first_failed_at != ep.last_failed_at:
            _require(retry is not None)
        if retry is not None:
            _require(_utc(retry) and ep.first_failed_at < retry <= h.latest.at)
        if ep.no_change_at is not None or ep.recovered_at is not None:
            _require(not (ep.no_change_at is not None and ep.recovered_at is not None))
            end = ep.recovered_at or ep.no_change_at
            _require(ep.reason == "failed" and retry is not None and _utc(end)
                     and ep.last_failed_at < retry <= end <= h.latest.at)
            if ep.recovered_at is not None:
                _require(proof is not None and end <= proof.at)
                if end == proof.at:
                    _require(ep.recovery_proof == proof)
    # Validate the latest transition against the episode it could have affected.
    same = next((ep for ep in reversed(h.episodes) if ep.key == h.latest.key), None)
    last = h.latest
    if last.kind in FAILURES:
        if same is None or same.recovered_at is not None:
            _require(h.incomplete and len(h.episodes) == MAX_EPISODES)
        else:
            _require(same.last_failed_at == last.at and same.reason == last.kind and same.no_change_at is None
                     and (same.last_retry_started_at == last.started_at
                          if same.first_failed_at != last.at else same.last_retry_started_at is None))
    elif same is not None and same.recovered_at is None:
        _require(same.reason == "failed" and same.last_retry_started_at == last.started_at
                 and same.last_failed_at < last.started_at and last.kind != "verified")
        _require(same.no_change_at == (last.at if last.kind == "no_change" else None))


def advance(history: RequestHistory | None, event: RequestEvent, *, now: datetime) -> RequestHistory:
    """One passive observation; the Writer holds its existing canonical I/O lock."""
    _check_event(event, now)
    episodes = []
    proof = None
    incomplete = False
    if history is not None:
        _check(history, now)
        latest = history.latest
        if event == latest:
            return history
        if event.kind == "started":
            _require(event.started_at > latest.at and event.attempt != latest.attempt)
        else:
            _require(latest.kind == "started" and (latest.key, latest.attempt, latest.started_at)
                     == (event.key, event.attempt, event.started_at))
        episodes = list(history.episodes)
        proof = history.last_verified
        # An unsatisfied start may be a crash or missed telemetry. Don't invent a failure time.
        incomplete = history.incomplete or (latest.kind == event.kind == "started")
    else:
        _require(event.kind == "started")

    index = next((i for i, ep in enumerate(episodes)
                  if ep.key == event.key and ep.recovered_at is None), None)
    if index is None:
        if event.kind in FAILURES:
            if len(episodes) < MAX_EPISODES:
                episodes.append(Episode(event.key, event.at, event.at, event.kind))
            else:
                incomplete = True
    else:
        ep = episodes[index]
        # The worker retires deterministic refusals and no-op receipts. Removing
        # a terminal artifact does not make a new invocation a qualifying retry.
        if ep.reason == "failed" and ep.no_change_at is None:
            if event.kind == "started":
                episodes[index] = replace(ep, last_retry_started_at=event.started_at)
            else:
                _require(event.started_at == ep.last_retry_started_at and event.started_at > ep.last_failed_at)
                if event.kind in FAILURES:
                    episodes[index] = replace(ep, reason=event.kind, last_failed_at=event.at)
                elif event.kind == "verified":
                    episodes[index] = replace(ep, recovery_proof=event)
                elif event.kind == "no_change":
                    episodes[index] = replace(ep, no_change_at=event.at)
        else:
            raise ValueError("request_already_retired")
    result = RequestHistory(event, event if event.kind == "verified" else proof, tuple(episodes), incomplete)
    _check(result, now)
    return result


def _stamp(at):
    return at.isoformat(timespec="microseconds").replace("+00:00", "Z") if at is not None else None


def _row(item):
    row = {}
    for field in fields(item):
        value = getattr(item, field.name)
        row[field.name] = (_stamp(value) if type(value) is datetime else
                           _row(value) if type(value) is RequestEvent else value)
    return row


def encode_history(history: RequestHistory, *, now: datetime) -> bytes:
    _check(history, now)
    value = {"version": 1, "scope": SCOPE, "latest": _row(history.latest),
             "last_verified": _row(history.last_verified) if history.last_verified else None,
             "episodes": [_row(e) for e in history.episodes], "incomplete": history.incomplete}
    data = (json.dumps(value, sort_keys=True, separators=(",", ":"))+"\n").encode("ascii")
    _require(len(data) <= MAX_BYTES)
    return data


def _from_row(cls, row):
    _require(type(row) is dict and set(row) == {f.name for f in fields(cls)})
    args = row.copy()
    for k, v in row.items():
        if v is not None and (k.endswith("_at") or k == "at"):
            _require(type(v) is str and len(v) == 27 and v.endswith("Z"))
            args[k] = datetime.fromisoformat(v)
        elif k == "recovery_proof" and v is not None:
            args[k] = _from_row(RequestEvent, v)
    return cls(**args)


def decode_history(data: bytes, *, now: datetime) -> RequestHistory:
    _require(type(data) is bytes and 0 < len(data) <= MAX_BYTES)
    try:
        obj = json.loads(data.decode("ascii"))
    except (ValueError, RecursionError):
        raise ValueError("invalid_request_history") from None
    _require(type(obj) is dict and set(obj) == {"version","scope","latest","last_verified","episodes","incomplete"}
             and type(obj["version"]) is int and obj["version"] == 1 and obj["scope"] == SCOPE
             and type(obj["episodes"]) is list and len(obj["episodes"]) <= MAX_EPISODES)
    value = RequestHistory(_from_row(RequestEvent, obj["latest"]),
                           _from_row(RequestEvent, obj["last_verified"]) if obj["last_verified"] is not None else None,
                           tuple(_from_row(Episode, row) for row in obj["episodes"]), obj["incomplete"])
    # Strict canonical round trip also rejects duplicate keys and noncanonical timestamps.
    _require(data == encode_history(value, now=now))
    return value


def project_request_history(history: object, *, now: datetime) -> dict:
    view = {"scope": SCOPE, "coverage": "unknown", "freshness": "unknown",
            "last_observed_at": None, "last_verified_success_at": None,
            "unresolved": None, "recovered": None}
    try:
        _check(history, now)
    except ValueError:
        return view
    unresolved, recovered = [], []
    latest = history.latest
    for ep in reversed(history.episodes):
        if ep.recovered_at is not None:
            phase = "recovered"
        elif ep.no_change_at is not None:
            phase = "no_change"
        elif ep.reason != "failed":
            phase = "rejected"
        elif latest.kind == "started" and latest.key == ep.key and latest.started_at == ep.last_retry_started_at:
            phase = "retry_started"
        else:
            phase = "unresolved"
        (recovered if phase == "recovered" else unresolved).append({
            "phase": phase, "reason": ep.reason,
            "first_failed_at": _stamp(ep.first_failed_at), "last_failed_at": _stamp(ep.last_failed_at),
            "last_retry_started_at": _stamp(ep.last_retry_started_at), "recovered_at": _stamp(ep.recovered_at)})
    return {**view, "coverage": "partial" if history.incomplete else "recorded_only",
            "freshness": "fresh" if now - latest.at <= timedelta(days=1) else "stale",
            "last_observed_at": _stamp(latest.at),
            "last_verified_success_at": _stamp(history.last_verified.at) if history.last_verified else None,
            "unresolved": unresolved, "recovered": recovered}
