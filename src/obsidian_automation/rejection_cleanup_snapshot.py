"""Explicit Sync-side projection. Only output is a sanitized status file; never invoked by HTTP."""
from __future__ import annotations

import argparse
import fcntl
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

from .admin_cleanup_status import MAX_CASES, parse_cleanup_snapshot
from .artifact_lifecycle import ArtifactLifecycleError, _canonical_json_bytes, _write_all
from .cleanup_status_path import STATUS_NAME, check_leaf, no_acl, status_directory, unprivileged_uid, valid_id
from .rejection_delete_journal import JournalError, load_hold, load_progress, observed_intent
from .rejection_observer_current import PreflightKey
from .rejection_publication_fence import _record, publication_gate
from .validation_rejection_cleanup import STAGES

MAX_ENTRIES = 2048
_GENERATION = re.compile(r"[0-9a-f]{64}")
_SLOT = re.compile(r"(?:intent|hold|[0-3]-[12]-(?:start|reply|settled))-v1\.json")


def _targets(directory, generation):
    proof = _record(directory, generation)  # exact historical fence; no live check, repair, or fsync
    if proof is None:
        raise JournalError("missing generation fence")
    intent = observed_intent(directory, PreflightKey(proof.job_id, generation, proof.sha256))
    states, hold = load_progress(directory, intent), load_hold(directory, intent)
    return [{"stage": s, "attempt": len(states[s].replies),
             "reply": states[s].replies[-1] if states[s].replies else None,
             "settled": states[s].settled, "hold": hold[1] if hold and hold[0] == s else None}
            for s in STAGES]


def _scan(directory):
    # Classify names only. Never open arbitrary result-directory entries, or
    # mistake a publication receipt/fence for evidence of an attempted delete.
    generations: dict[str, bool] = {}
    partial = False
    with os.scandir(directory) as entries:
        for count, entry in enumerate(entries):
            if count >= MAX_ENTRIES:
                return "unknown", []  # cannot rule out an unexamined malformed/contradictory slot
            generation, sep, suffix = entry.name.partition(".delete-")
            if not sep:
                continue
            if not _GENERATION.fullmatch(generation):
                partial = True
                continue
            generations[generation] = generations.get(generation, True) and bool(_SLOT.fullmatch(suffix))
    cases = []
    for generation in sorted(generations)[:MAX_CASES]:
        try:
            targets = _targets(directory, generation) if generations[generation] else None
        except (OSError, ArtifactLifecycleError):
            targets = None
        partial |= targets is None
        cases.append({"generation_id": generation, "targets": targets})
    return ("partial" if partial or len(generations) > MAX_CASES else "complete"), cases


def _snapshot(ai_root):
    try:
        with publication_gate(ai_root, wait=False) as directory:
            coverage, cases = _scan(directory)
            stamp = datetime.now(timezone.utc)
    except (OSError, ArtifactLifecycleError):
        coverage, cases, stamp = "unknown", [], datetime.now(timezone.utc)
    value = {"record_version": 1, "kind": "cleanup_journal_observation",
             "observed_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"), "coverage": coverage, "cases": cases}
    data = _canonical_json_bytes(value)
    parse_cleanup_snapshot(data)  # same bounded schema as the web reader, not raw journal/exception bytes
    return data


def _store(parent: int, data: bytes, uid: int, gid: int) -> None:
    try:
        prior = os.stat(STATUS_NAME, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        check_leaf(prior, uid, gid)
    # Only in this pre-enrolled directory. Stage privately; rename after ACL,
    # owner/group, exact bytes and fsync checks. No glob/cleanup of other files.
    temp = f".cleanup-{secrets.token_hex(16)}.tmp"
    fd = os.open(temp, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent)
    renamed = False
    try:
        _write_all(fd, data)
        os.fchmod(fd, 0o440)
        check_leaf(os.fstat(fd), uid, gid)
        no_acl(fd)
        if os.pread(fd, len(data) + 1, 0) != data:
            raise ValueError("status staging failed")
        os.fsync(fd)
        os.replace(temp, STATUS_NAME, src_dir_fd=parent, dst_dir_fd=parent)
        renamed = True
        os.fsync(parent)
    finally:
        try:
            if not renamed:
                os.unlink(temp, dir_fd=parent)
        finally:
            os.close(fd)


def export_cleanup_snapshot(ai_root: Path, status_directory_path: Path, *, sync_uid: int, dashboard_gid: int) -> None:
    """One explicit local observation, independent from any Scheduler or deletion step."""
    if (not valid_id(sync_uid) or sync_uid != unprivileged_uid() or not valid_id(dashboard_gid)
            or ai_root.anchor != "/" or ".." in ai_root.parts or status_directory_path.is_relative_to(ai_root)):
        raise ValueError("invalid status projection configuration")
    with status_directory(status_directory_path / STATUS_NAME, sync_uid, writing=True) as (parent, gid):
        if gid != dashboard_gid:
            raise ValueError("unexpected status reader group")
        fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)  # no late, older exporter replacing a newer sample
        _store(parent, _snapshot(ai_root), sync_uid, gid)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Project private cleanup journal observations; no provider operations.")
    parser.add_argument("--ai-root", type=Path, required=True)
    parser.add_argument("--status-directory", type=Path, required=True)
    parser.add_argument("--sync-uid", type=int, required=True)
    parser.add_argument("--dashboard-gid", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        export_cleanup_snapshot(args.ai_root, args.status_directory, sync_uid=args.sync_uid, dashboard_gid=args.dashboard_gid)
    except (ValueError, OSError, ArtifactLifecycleError):
        parser.exit(2, "Cleanup status snapshot not published or not durably confirmed.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
