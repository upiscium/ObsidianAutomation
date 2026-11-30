from datetime import datetime, timedelta, timezone
import json
import os

import pytest
from obsidian_automation import core_audit_status_file as handoff
from obsidian_automation.core_audit_observation import CorePolicyMismatch, POLICY_MISMATCH_REASON
from test_317_core_audit_status import status_dir


def event(at=None, **changes):
    fields = dict(observed_at=at or datetime(2026, 1, 1, tzinfo=timezone.utc),
                  checkpoint_commit="a" * 40, source_commit="a" * 40)
    fields.update(changes)
    return CorePolicyMismatch(**fields)


def test_policy_record_is_canonical_and_redacted():
    encoded = handoff._encode_policy(event())
    assert handoff._decode_policy(encoded) == event()
    record = json.loads(encoded)
    assert record == {"version": 1, "kind": "policy_mismatch", "reason": POLICY_MISMATCH_REASON,
                      "observed_at": "2026-01-01T00:00:00.000000Z",
                      "checkpoint_commit": "a" * 40, "source_commit": "a" * 40}


def test_fixed_policy_slot_is_idempotent_and_requires_newer_time(status_dir):
    directory, fd, uid = status_dir
    leaf = directory / handoff._POLICY_LEAF
    first = event()
    handoff._write_policy_at(fd, uid, first)
    inode = leaf.stat().st_ino
    handoff._write_policy_at(fd, uid, first)
    assert leaf.stat().st_ino == inode
    newer = event(first.observed_at + timedelta(microseconds=1))
    handoff._write_policy_at(fd, uid, newer)
    with pytest.raises(ValueError, match="not_newer"):
        handoff._write_policy_at(fd, uid, first)
    with pytest.raises(ValueError, match="not_newer"):
        handoff._write_policy_at(fd, uid, event(newer.observed_at, source_commit="b" * 40))
    assert handoff._read_policy_at(fd, uid) == newer


@pytest.mark.parametrize("mutation", ["extra", "duplicate", "timestamp"])
def test_policy_reader_rejects_noncanonical_json(status_dir, mutation):
    directory, fd, uid = status_dir
    data = handoff._encode_policy(event())
    if mutation == "extra":
        record = json.loads(data)
        record["private"] = "forbidden"
        data = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
    elif mutation == "duplicate":
        data = data.replace(b'"version":1', b'"version":1,"version":1')
    else:
        data = data.replace(b".000000Z", b"Z")
    path = directory / handoff._POLICY_LEAF
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
        f.write(data)
    with pytest.raises((ValueError, TypeError, KeyError)):
        handoff._read_policy_at(fd, uid)
    with pytest.raises((ValueError, TypeError, KeyError)):
        handoff._write_policy_at(fd, uid, event())
    assert path.read_bytes() == data


def test_visible_but_unconfirmed_directory_sync_is_not_a_second_promotion(status_dir, monkeypatch):
    directory, fd, uid = status_dir
    fsync = os.fsync
    calls = []

    def fail_dir(target):
        calls.append("dir" if target == fd else "file")
        if target == fd:
            raise OSError("test-only fsync failure")
        fsync(target)

    monkeypatch.setattr(os, "fsync", fail_dir)
    with pytest.raises(OSError):
        handoff._write_policy_at(fd, uid, event())
    p = directory / handoff._POLICY_LEAF
    inode = p.stat().st_ino
    assert handoff._read_policy_at(fd, uid) == event() and calls == ["file", "dir"]
    with pytest.raises(OSError):
        handoff._write_policy_at(fd, uid, event())
    assert calls == ["file", "dir", "dir"] and p.stat().st_ino == inode
    monkeypatch.setattr(os, "fsync", fsync)
    handoff._write_policy_at(fd, uid, event())
    assert p.stat().st_ino == inode
