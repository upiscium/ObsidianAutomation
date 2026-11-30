"""Packet-level negative controls; the separate remapped-UID wire suite tests actual role custody."""
from contextlib import contextmanager
import os
import socket
import threading

import pytest

from obsidian_automation import rejection_observer_current as current
from obsidian_automation.rejection_sync_predelete import HandoffObservation, recheck_before_delete
from obsidian_automation.validation_rejection_cleanup import STAGES


KEY = current.PreflightKey("b"*64, "a"*64, "c"*64)


@contextmanager
def _exchange(reply):
    # The ordinary suite has one UID. Test data/framing against real
    # SEQPACKET sockets here; do not claim this substitutes for the two UIDs.
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    errors = []
    with left, right:
        right.settimeout(2)
        def respond():
            try:
                req = right.recv(512)
                right.sendall(reply(req))
            except BaseException as exc:
                errors.append(exc)
        worker = threading.Thread(target=respond)
        worker.start()
        try:
            yield left
        finally:
            worker.join(3)
            assert not worker.is_alive() and not errors, errors


@pytest.mark.parametrize(("reply", "expected"), [
    (lambda r: b"M"+r[:-32]+b"\0"*32, "current_reply_invalid"),  # cached nonce
    (lambda r: b"M"+KEY._prefix("capture_begin")+r[-32:], "current_reply_invalid"),
    (lambda r: b"M"+current.PreflightKey("d"*64, KEY.generation_id, KEY.sha256)._prefix("check_end")+r[-32:],
     "current_reply_invalid"),
    (lambda r: b"M"+r+b"x", "current_reply_invalid"),
    (lambda r: b"M"+r[:-1], "current_reply_invalid"),
    (lambda r: b"S"+r, "generation_changed"),
    (lambda r: b"X"+r, "current_proof_mismatch"),
    (lambda r: b"U"+r, "current_unverified"),
    (lambda r: b"?"+r, "current_reply_invalid"),
])
def test_stale_wrong_or_negative_answers_cannot_match(monkeypatch, reply, expected):
    monkeypatch.setattr(current, "_require_role", lambda *args, **kw: None)
    with _exchange(reply) as channel, pytest.raises(current.RecheckRefused, match="^"+expected+"$"):
        current.require_current(channel, KEY, phase="check_end", observer_uid=os.getuid(), sync_uid=os.getuid()+1)


def test_unexpected_kernel_peer_never_receives_a_request(monkeypatch):
    monkeypatch.setattr(current, "_require_role", lambda *args, **kw: None)
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with left, right, pytest.raises(current.RecheckRefused, match="current_peer_unqualified"):
        try:
            current.require_current(left, KEY, phase="capture_begin", observer_uid=os.getuid()+1, sync_uid=os.getuid())
        finally:
            right.setblocking(False)
            with pytest.raises(BlockingIOError):
                right.recv(512)


@pytest.mark.parametrize("change", ["scope", "port", "order", "missing", "weak"])
def test_unbound_baseline_refused_before_io(tmp_path, change):
    validators = tuple((stage, '"v1"') for stage in STAGES)
    enrolled = current.PreflightKey(KEY.job_id, "e"*64, KEY.sha256) if change=="scope" else KEY
    if change == "order":
        validators = validators[::-1]
    if change == "missing":
        validators = validators[:-1]
    if change == "weak":
        validators = ((STAGES[0], 'W/"v1"'), *validators[1:])
    snapshot = HandoffObservation(enrolled, 1111 if change=="port" else 1234, validators)
    with pytest.raises(current.RecheckRefused, match="handoff_observation_mismatch"):
        recheck_before_delete(tmp_path, KEY, baseline=snapshot, fixture_port=1234,
                              current_channel=None, observer_uid=10011, sync_uid=10012)
