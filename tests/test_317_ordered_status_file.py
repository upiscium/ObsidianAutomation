"""Fixed private ordered-promotion handoff contract."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os

import pytest

from obsidian_automation import core_audit_status_file as handoff
from obsidian_automation.core_ordered_observation import CoreOrderedObservation, project_ordered


NOW = datetime(2026, 11, 1, tzinfo=timezone.utc)
EVENT = CoreOrderedObservation(NOW, "1" * 40, "2" * 40, "3" * 64, "4" * 64, 1, 0, 0)


@pytest.fixture
def status_dir(tmp_path):
    path = tmp_path / "private"
    path.mkdir(mode=0o700)
    fd = os.open(path, handoff._DIR)
    try:
        yield path, fd, os.geteuid()
    finally:
        os.close(fd)


def test_ordered_record_is_canonical_private_and_independent(status_dir):
    path, fd, uid = status_dir
    handoff._write_ordered_at(fd, uid, EVENT)
    target = path / handoff._ORDERED_LEAF
    assert target.stat().st_mode & 0o777 in (0o600, 0o640)
    assert handoff._read_ordered_at(fd, uid) == EVENT
    assert not (path / handoff._LEAF).exists()
    assert b"version" in target.read_bytes()
    target.write_bytes(target.read_bytes().replace(b'"version":1', b'"version":1,"private":"x"'))
    with pytest.raises((KeyError, ValueError)):
        handoff._read_ordered_at(fd, uid)


def test_ordered_rejects_noncanonical_and_does_not_replace_invalid(status_dir):
    path, fd, uid = status_dir
    handoff._write_ordered_at(fd, uid, EVENT)
    target = path / handoff._ORDERED_LEAF
    original = target.read_bytes()
    record = json.loads(original)
    record["extra"] = "private"
    target.write_text(json.dumps(record))
    with pytest.raises(ValueError):
        handoff._write_ordered_at(fd, uid, EVENT)


def test_projection_rejects_invalid_and_accepts_valid_timestamp():
    assert project_ordered(EVENT, now=NOW) is not None
    assert project_ordered(EVENT, now=datetime(2026, 10, 31, tzinfo=timezone.utc)) is None


def test_same_record_idempotent_but_older_or_relabeled_receipt_cannot_replace_it(status_dir):
    path, fd, uid = status_dir
    handoff._write_ordered_at(fd, uid, EVENT)
    file = path / handoff._ORDERED_LEAF
    inode = file.stat().st_ino
    handoff._write_ordered_at(fd, uid, EVENT)
    assert file.stat().st_ino == inode
    for changed in (replace(EVENT, head_commit="f"*40), replace(EVENT, verified_at=NOW+timedelta(seconds=1)),
                    replace(EVENT, receipt_sha256="e"*64, verified_at=NOW-timedelta(seconds=1))):
        with pytest.raises(ValueError):
            handoff._write_ordered_at(fd, uid, changed)
        assert file.stat().st_ino == inode and handoff._read_ordered_at(fd, uid) == EVENT


def test_historical_audit_wire_version_is_not_given_an_invented_scope(status_dir):
    _, fd, uid = status_dir
    audit = handoff.CoreAuditObservation(NOW, EVENT.head_commit, "a"*64, 1, 0)
    for item, version in [(audit, 1), (replace(audit, observed_at=NOW+timedelta(seconds=1), scope_sha256=EVENT.scope_sha256), 2)]:
        handoff._write_at(fd, uid, item)
        assert json.loads(handoff._encode(item))["version"] == version and handoff._read_at(fd, uid) == item
        assert ("scope_sha256" in json.loads(handoff._encode(item))) == (version == 2)
