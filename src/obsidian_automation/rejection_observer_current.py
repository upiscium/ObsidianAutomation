"""Fresh Observer checks on an already connected local channel. No listener or service installation."""
from __future__ import annotations

import os
import socket
import sqlite3
import struct
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .artifact_lifecycle import ArtifactLifecycleError, _require_sha256
from .production_io import ProductionIOError, canonical_io_lock_observer
from .rejection_observer_handoff import _require_role
from .rejection_observer_record import prepare_observer_preflight
from .validation_rejection_cleanup import RejectionCleanupError, RejectionGenerationChanged

# Two bounded, fresh challenge-response exchanges per check. A stored v2
# file (even on the correct inode), an old reply or a bare service exit is not one.
_MAGIC = b"OA309:current:1:"
_NONCE = 32
_TIMEOUT = 5.0
_PHASES = {"capture_begin": b"A", "capture_end": b"B", "check_begin": b"C", "check_end": b"D",
           "publication_fence": b"F", "fixture_intent": b"I", "fixture_delete_step": b"S"}
_VERDICTS = {b"S": "generation_changed", b"X": "current_proof_mismatch", b"U": "current_unverified"}


class RecheckRefused(RejectionCleanupError):
    def __init__(self, code: str, stage: str | None = None):
        self.code = code
        self.stage = stage
        super().__init__(code if stage is None else f"{stage}: {code}")


@dataclass(frozen=True)
class PreflightKey:
    job_id: str
    generation_id: str
    sha256: str

    def __post_init__(self) -> None:
        for value in (self.job_id, self.generation_id, self.sha256):
            _require_sha256(value, label="enrolled preflight identity")

    def _prefix(self, phase: str) -> bytes:
        if phase not in _PHASES:
            raise ValueError("unsupported check phase")
        return _MAGIC + _PHASES[phase] + bytes.fromhex(self.job_id + self.generation_id + self.sha256)


@contextmanager
def _peer(channel: socket.socket, observer_uid: int, sync_uid: int, *, observer_side: bool):
    _require_role(observer_uid, sync_uid, writer=observer_side)
    if (channel.family != socket.AF_UNIX
            or channel.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_SEQPACKET):
        raise RecheckRefused("current_channel_unqualified")
    fmt = struct.Struct("3i")  # Linux SO_PEERCRED: pid, uid, gid
    pid, uid, _ = fmt.unpack(channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, fmt.size))
    if pid <= 0 or uid != (sync_uid if observer_side else observer_uid):
        raise RecheckRefused("current_peer_unqualified")
    old_timeout = channel.gettimeout()
    channel.settimeout(_TIMEOUT)
    try:
        yield
    finally:
        channel.settimeout(old_timeout)


def _receive(channel: socket.socket, size: int) -> bytes:
    data, _, flags, _ = channel.recvmsg(size)
    if len(data) != size or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
        raise RecheckRefused("current_reply_invalid")
    return data


def _send(channel: socket.socket, packet: bytes) -> None:
    if channel.send(packet) != len(packet):
        raise RecheckRefused("current_channel_unavailable")


def require_current(
    channel: socket.socket, key: PreflightKey, *, phase: str, observer_uid: int, sync_uid: int,
) -> None:
    """Sync side. Do not accept a reply to an earlier check, phase or job."""
    req = key._prefix(phase) + os.urandom(_NONCE)
    try:
        with _peer(channel, observer_uid, sync_uid, observer_side=False):
            _send(channel, req)
            reply = _receive(channel, len(req) + 1)
    except OSError:
        raise RecheckRefused("current_channel_unavailable") from None
    if reply[1:] != req:
        raise RecheckRefused("current_reply_invalid")
    if reply[:1] != b"M":
        raise RecheckRefused(_VERDICTS.get(reply[:1], "current_reply_invalid"))


def answer_current_check(
    channel: socket.socket, ai_root: Path, key: PreflightKey, *, phase: str, observer_uid: int, sync_uid: int,
) -> None:
    """Observer side for ONE enrolled request, not a generic query or durable token issuer."""
    prefix = key._prefix(phase)
    with _peer(channel, observer_uid, sync_uid, observer_side=True):
        req = _receive(channel, len(prefix) + _NONCE)
        if not req.startswith(prefix):
            raise RecheckRefused("current_request_not_enrolled")
        try:
            # Never wait for socket/remote I/O while holding the canonical
            # lock. The end check takes a NEW snapshot, not the begin result.
            with canonical_io_lock_observer(ai_root):
                current = prepare_observer_preflight(ai_root, job_id=key.job_id, generation_id=key.generation_id)
            verdict = b"M" if current.sha256 == key.sha256 else b"X"
        except RejectionGenerationChanged:
            verdict = b"S"
        except (ArtifactLifecycleError, ProductionIOError, OSError, sqlite3.Error):
            verdict = b"U"
        _send(channel, verdict + req)
