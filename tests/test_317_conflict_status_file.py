from datetime import datetime, timedelta, timezone
import json
import os

import pytest
from obsidian_automation.core_ordered_observation import (
    CONFLICT_REASON, CoreConflictObservation, CoreOrderedObservation, project_conflict,
)
from obsidian_automation import core_audit_status_file as handoff
from obsidian_automation.core_audit_observation import CoreAuditObservation
from test_317_core_audit_status import status_dir


def event(at=None, **changes):
    fields = dict(observed_at=at or datetime(2026, 1, 1, tzinfo=timezone.utc),
                  base_commit="a" * 40, head_commit="b" * 40,
                  scope_sha256="c" * 64, plan_sha256="d" * 64)
    fields.update(changes)
    return CoreConflictObservation(**fields)


def test_projection_normalizes_and_redacts_hashes():
    e = event(datetime(2026, 1, 1, 0, 0, 0, 123456, timezone.utc))
    result = project_conflict(e, now=e.observed_at)
    assert result == {"scope": "ordered_core_changes", "result": "conflict", "reason": CONFLICT_REASON,
                      "observed_at": "2026-01-01T00:00:00.123456Z",
                      "base_commit": "a" * 40, "head_commit": "b" * 40}
    assert "c" * 64 not in repr(e) and "d" * 64 not in repr(e)


def test_invalid_and_future_observations_are_rejected():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert project_conflict(event(now + timedelta(seconds=1)), now=now) is None
    assert project_conflict(event(reason="other"), now=now) is None
    assert project_conflict(event(scope_sha256="bad"), now=now) is None


def test_persisted_encoding_is_canonical_and_reason_fixed():
    e = event()
    encoded = handoff._encode_conflict(e)
    assert handoff._decode_conflict(encoded) == e


def test_fixed_leaf_is_idempotent_and_accepts_strictly_newer_same_plan(status_dir):
    directory, fd, uid = status_dir
    leaf = directory / handoff._CONFLICT_LEAF
    first = event()
    handoff._write_conflict_at(fd, uid, first)
    inode = leaf.stat().st_ino
    handoff._write_conflict_at(fd, uid, first)
    assert leaf.stat().st_ino == inode
    newer = event(first.observed_at + timedelta(seconds=1))
    assert newer.plan_sha256 == first.plan_sha256
    handoff._write_conflict_at(fd, uid, newer)
    assert handoff._read_conflict_at(fd, uid) == newer
    newer_inode = leaf.stat().st_ino
    with pytest.raises(ValueError, match="not_newer"):
        handoff._write_conflict_at(fd, uid, first)
    assert leaf.stat().st_ino == newer_inode
    assert handoff._read_conflict_at(fd, uid) == newer


@pytest.mark.parametrize("corruption", ["malformed", "noncanonical"])
def test_invalid_existing_conflict_is_never_replaced(status_dir, corruption):
    directory, fd, uid = status_dir
    handoff._write_conflict_at(fd, uid, event())
    leaf = directory / handoff._CONFLICT_LEAF
    if corruption == "malformed":
        leaf.write_bytes(b"{not-json")
    else:
        record = json.loads(leaf.read_bytes())
        record["extra"] = "private"
        leaf.write_text(json.dumps(record))
    original = leaf.read_bytes()
    with pytest.raises((ValueError, TypeError, KeyError)):
        handoff._write_conflict_at(fd, uid, event(event().observed_at + timedelta(seconds=2)))
    assert leaf.read_bytes() == original


@pytest.mark.parametrize("bad", ["symlink", "hardlink", "mode", "oversize", "fifo"])
def test_conflict_reader_rejects_unsafe_fixed_leaf(status_dir, bad):
    directory, fd, uid = status_dir
    leaf = directory / handoff._CONFLICT_LEAF
    if bad == "symlink":
        leaf.symlink_to(directory / "missing-target")
    elif bad == "fifo":
        os.mkfifo(leaf, 0o600)
    else:
        handoff._write_conflict_at(fd, uid, event())
        if bad == "hardlink":
            os.link(leaf, directory / "second")
        elif bad == "mode":
            leaf.chmod(0o660)
        else:
            leaf.write_bytes(b"x" * (handoff._LIMIT + 1))
    with pytest.raises((OSError, ValueError)):
        handoff._read_conflict_at(fd, uid)


def test_conflict_history_does_not_mutate_audit_or_ordered_records(status_dir):
    directory, fd, uid = status_dir
    audit = CoreAuditObservation(event().observed_at, "1" * 40, "2" * 64, 1, 0)
    ordered = CoreOrderedObservation(event().observed_at, "1" * 40, "2" * 40, "3" * 64, "4" * 64, 1, 0, 0)
    handoff._write_at(fd, uid, audit)
    handoff._write_ordered_at(fd, uid, ordered)
    audit_path, ordered_path = directory / handoff._LEAF, directory / handoff._ORDERED_LEAF
    before = (audit_path.read_bytes(), audit_path.stat().st_ino,
              ordered_path.read_bytes(), ordered_path.stat().st_ino)
    handoff._write_conflict_at(fd, uid, event())
    handoff._write_conflict_at(fd, uid, event(event().observed_at + timedelta(seconds=1)))
    assert (audit_path.read_bytes(), audit_path.stat().st_ino,
            ordered_path.read_bytes(), ordered_path.stat().st_ino) == before
