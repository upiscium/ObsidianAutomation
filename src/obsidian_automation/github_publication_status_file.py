"""Fixed, bounded, atomic storage for publication ref-check history."""
from __future__ import annotations

import json
import os
import pwd
import stat
from datetime import datetime, timezone
from typing import Any

from .github_publication_status import VERIFIED, PublicationHistory, RefCheck, consistent_attempt, valid_check, valid_history
from .fixed_status_file import read_bytes, update_bytes

_LEAF = "last-publication.json"
_MAX_BYTES = 4096


def _uid() -> int:
    return pwd.getpwnam("gitea-runner").pw_uid


def _open_directory(uid: int) -> int:
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for component in ("var", "lib", "obsidian-github-publication-status"):
            nxt = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW |
                          os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = nxt
            st = os.fstat(fd)
            expected_uid = uid if component == "obsidian-github-publication-status" else 0
            if (not stat.S_ISDIR(st.st_mode) or st.st_uid != expected_uid or
                    st.st_mode & 0o022):
                raise OSError("unsafe publication status directory")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _event_json(event: RefCheck, *, version: int = 2) -> dict[str, str | None]:
    value = {
        "observed_at": event.observed_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        "candidate": event.candidate,
        "outcome": event.outcome,
    }
    if version == 2:
        value.update(run_key=event.run_key, run_effect=event.run_effect)
    return value


def _serialize(history: PublicationHistory, *, version: int = 2) -> bytes:
    if version not in (1, 2) or not valid_history(history, now=datetime.now(timezone.utc)):
        raise ValueError("invalid publication history")
    if version == 1 and any(e is not None and e.run_key is not None
                            for e in (history.latest,history.last_verified,history.last_advanced)):
        raise ValueError("cannot downgrade attributed history")
    value = {"version": version, "latest": _event_json(history.latest, version=version),
             "last_verified": _event_json(history.last_verified, version=version) if history.last_verified else None}
    if version == 2:
        value["last_advanced"] = _event_json(history.last_advanced) if history.last_advanced else None
    data = (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
    if not 1 <= len(data) <= _MAX_BYTES:
        raise ValueError("publication history size invalid")
    return data


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON key")
        value[key] = item
    return value


def _decode_event(value: Any, *, version: int) -> RefCheck:
    fields = {"observed_at", "candidate", "outcome"}
    if version == 2:
        fields |= {"run_key", "run_effect"}
    if type(value) is not dict or set(value) != fields:
        raise ValueError("invalid event fields")
    stamp = value["observed_at"]
    if type(stamp) is not str or not stamp.endswith("Z"):
        raise ValueError("invalid timestamp")
    observed = datetime.fromisoformat(stamp[:-1] + "+00:00")
    args = {}
    if version == 2:
        args = {"run_key": value["run_key"], "run_effect": value["run_effect"]}
    return RefCheck(observed_at=observed, candidate=value["candidate"], outcome=value["outcome"], **args)


def _read_at(fd: int, uid: int) -> PublicationHistory | None:
    data = read_bytes(fd, _LEAF, uid, None, _MAX_BYTES)
    if data is None:
        return None
    return _decode_publication_data(data)


def _decode_publication_data(data: bytes) -> PublicationHistory:
    try:
        obj = json.loads(data.decode("ascii"), object_pairs_hook=_unique_object)
    except RecursionError:
        # A deeply nested input can hit the decoder limit before the size cap.
        # Treat it like any other invalid schema, including on the writer path.
        raise ValueError("invalid publication status schema") from None
    if type(obj) is not dict or type(obj.get("version")) is not int or obj["version"] not in (1, 2):
        raise ValueError("invalid publication status schema")
    version = obj["version"]
    fields = {"version", "latest", "last_verified"} | ({"last_advanced"} if version == 2 else set())
    if set(obj) != fields:
        raise ValueError("invalid publication status schema")
    def decode(entry):
        return None if entry is None else _decode_event(entry, version=version)
    history = PublicationHistory(_decode_event(obj["latest"], version=version), decode(obj["last_verified"]),
                                 decode(obj.get("last_advanced")))
    if data != _serialize(history, version=version):
        raise ValueError("noncanonical publication status")
    return history


def _record_at(fd: int, uid: int, event: RefCheck) -> None:
    def transform(data: bytes | None) -> bytes | None:
        if not valid_check(event, now=datetime.now(timezone.utc)):
            raise ValueError("invalid event")
        previous = _decode_publication_data(data) if data is not None else None
        if previous is not None:
            latest = previous.latest
            if any(not consistent_attempt(event, old) for old in
                   (latest, previous.last_verified, previous.last_advanced) if old is not None):
                raise ValueError("conflicting publisher attempt")
            if event.observed_at < latest.observed_at:
                raise ValueError("out-of-order observation")
            if event.observed_at == latest.observed_at:
                if event != latest:
                    raise ValueError("conflicting observation")
                return None
            verified = event if event.outcome in VERIFIED else previous.last_verified
        else:
            verified = event if event.outcome in VERIFIED else None
        advanced = previous.last_advanced if previous else None
        if event.run_effect == "verified_advance" and (advanced is None or advanced.run_key != event.run_key):
            advanced = event  # rereading the same retained dispatch is not another verified write
        history = PublicationHistory(event, verified, advanced)
        return _serialize(history)
    update_bytes(fd, _LEAF, uid, None, _MAX_BYTES, transform)


def read_publication_history() -> PublicationHistory | None:
    try:
        uid = _uid()
        if uid == 0:
            return None
        fd = _open_directory(uid)
        try:
            return _read_at(fd, uid)
        finally:
            os.close(fd)
    except (OSError, ValueError, KeyError):
        return None


def record_ref_check(event: RefCheck) -> None:
    uid = _uid()
    if uid == 0 or os.geteuid() != uid:
        raise PermissionError("only the non-root gitea-runner may record status")
    fd = _open_directory(uid)
    try:
        _record_at(fd, uid, event)
    finally:
        os.close(fd)
