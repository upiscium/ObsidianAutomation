"""Fixed-file adapter for passive legacy Project Status Writer observations."""
from __future__ import annotations
import grp
import os
import pwd
import re
import stat
from datetime import datetime, timezone
from .fixed_status_file import read_bytes, update_bytes
from .github_pipeline_evidence_reader import _read_regular_file
from .github_status_request_history import MAX_BYTES, RequestEvent, RequestHistory, advance, decode_history, encode_history

_LEAF = "status-request-incidents.json"
_MAX_BYTES = MAX_BYTES

def _identity() -> tuple[int, int]:
    uid = pwd.getpwnam("obsidian-github-writer").pw_uid
    gid = grp.getgrnam("obsidian-github-pipeline").gr_gid
    return uid, gid

def _open_directory(uid: int, gid: int) -> int:
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for component in ("var", "lib", "obsidian-github-pipeline", "27-Transport"):
            nxt = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = nxt
            st = os.fstat(fd)
            is_parent = component == "27-Transport"
            is_pipeline = component == "obsidian-github-pipeline"
            if (not stat.S_ISDIR(st.st_mode) or st.st_uid != (uid if is_parent else 0) or
                ((is_parent or is_pipeline) and st.st_gid != gid) or st.st_mode & 0o022 or
                (is_parent and stat.S_IMODE(st.st_mode) != 0o2750) or
                (is_pipeline and stat.S_IMODE(st.st_mode) != 0o750)):
                raise OSError("unsafe request status directory")
        return fd
    except BaseException:
        os.close(fd)
        raise

def _decode(data: bytes) -> RequestHistory:
    return decode_history(data, now=datetime.now(timezone.utc))

def _read_request_at(fd: int, uid: int, gid: int) -> RequestHistory | None:
    data = read_bytes(fd, _LEAF, uid, gid, _MAX_BYTES)
    return _decode(data) if data is not None else None


def read_bound_result(proposal_sha: str) -> bytes:
    """Producer-only check of its existing, bounded, owner-attested terminal artifact."""
    uid, gid = _identity()
    if uid == 0 or uid != os.geteuid() or re.fullmatch("[0-9a-f]{64}", proposal_sha) is None:
        raise PermissionError("invalid_result_source")
    fd = _open_directory(uid, gid)
    try:
        data, _ = _read_regular_file(fd, proposal_sha+".github-status.transport-result.json", uid=uid, gid=gid)
        return data
    finally:
        os.close(fd)

def _record_at(fd: int, uid: int, gid: int, event: RequestEvent) -> None:
    def transform(data: bytes | None) -> bytes | None:
        now = datetime.now(timezone.utc)
        previous = decode_history(data, now=now) if data is not None else None
        history = advance(previous, event, now=now)
        if history is None or history == previous:
            return None
        return encode_history(history, now=now)
    update_bytes(fd, _LEAF, uid, gid, _MAX_BYTES, transform)

def read_request_history() -> RequestHistory | None:
    try:
        uid, gid = _identity()
        if uid == 0:
            return None
        fd = _open_directory(uid, gid)
        try:
            return _read_request_at(fd, uid, gid)
        finally:
            os.close(fd)
    except (OSError, ValueError, KeyError, TypeError):
        return None

def record_request_event(event: RequestEvent) -> None:
    uid, gid = _identity()
    if uid == 0 or os.geteuid() != uid:
        raise PermissionError("only the non-root Project Status Writer may record request status")
    fd = _open_directory(uid, gid)
    try:
        _record_at(fd, uid, gid, event)
    finally:
        os.close(fd)
