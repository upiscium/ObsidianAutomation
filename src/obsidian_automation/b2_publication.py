"""Private, single-owner B2 -> local Publisher handoff and read-only result join.

Content-addressed P1 plans can be shared. A delivery result cannot. Neither
HTTP payloads, the latest SHA, nor a Gitea Actions run are producer receipts.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from . import local_publication_preview as preview
from .b2_publication_origin import B2Origin, read_origin
from .publication_gitea_origin import api_for_clone
from .publication_https_source import ReaderAccess, PrivateSource

# This contract cannot describe a live write. It also cannot upgrade a v1
# state match, a retry observation or Git's "already up to date" response.
FIXTURE_UPDATE = {"transport": "disposable_file", "dispatch": "accepted_fast_forward",
                  "readback": "verified_candidate"}
HTTPS_UPDATE = {"dispatch": "accepted_fast_forward", "readback": "verified_candidate"}


def https_delivery_fields(bound):
    """Separate v3 transport contract; never upgrade a file fixture or v1 result."""
    return {**bound.delivery_fields(), "version": 3, "transport": "https",
            "target_url": "https://github.com/upiscium/ObsidianCore.git", "target_ref": "refs/heads/main"}


class HandoffError(ValueError):
    """Only fixed, non-secret reasons cross the command boundary."""


@dataclass(frozen=True, slots=True, repr=False)
class CandidateBinding:
    origin: B2Origin
    run_key: str
    core_before_sha: str
    candidate_sha: str | None
    policy_sha256: str
    publisher_revision: str

    def fields(self):
        return {"version": 1, **asdict(self)}

    def delivery_fields(self):
        return {"version": 2, "run_id": self.origin.run_id,
                "connection_generation": self.origin.generation,
                "origin_repo_id": self.origin.repository_id,
                "origin_endpoint_sha256": self.origin.endpoint_sha256,
                "source_sha": self.origin.source_sha, "core_before_sha": self.core_before_sha,
                "candidate_sha": self.candidate_sha, "publisher_revision": self.publisher_revision,
                "policy_sha256": self.policy_sha256, "run_key": self.run_key}


def require_origin(state, *, run_id, repository_id, endpoint_sha256):
    return read_origin(state, run_id=run_id, repository_id=repository_id,
                       endpoint_sha256=endpoint_sha256, current=True)


def _digest(value, length):
    return type(value) is str and re.fullmatch("[0-9a-f]{%d}" % length, value) and value != "0"*length


def _canonical(obj):
    return (json.dumps(obj, sort_keys=True, separators=(",", ":"))+"\n").encode("ascii")


def _private_dir(path: Path):
    s = path.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != os.geteuid() or s.st_mode & 0o077:
        raise HandoffError("untrusted_publisher_state")


def _record(path: Path):
    # The base and all generated subdirectories have already been checked.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                or stat.S_IMODE(st.st_mode) != 0o600 or st.st_nlink != 1 or not 0 < st.st_size <= 4096):
            raise HandoffError("invalid_publisher_record")
        raw = f.read(4097)
    value = json.loads(raw)
    # Reject duplicate keys, truncation, noncanonical records and free text.
    if type(value) is not dict or len(raw) != st.st_size or _canonical(value) != raw:
        raise HandoffError("invalid_publisher_record")
    return value


def _plan(state, origin, before, policy, revision):
    if not all((_digest(before, 40), _digest(policy, 64), _digest(revision, 40))):
        raise HandoffError("invalid_publication_pin")
    # Exactly P1's v1 plan key; never select a receipt by SHA or directory time.
    key = preview.plan_key(origin.source_sha, before, policy, revision)
    _private_dir(state)
    _private_dir(state/"receipts")
    receipt = _record(state/"receipts"/(key+".json"))
    candidate = receipt.get("candidate_sha")
    if candidate is not None and (not _digest(candidate, 40) or candidate == before):
        raise HandoffError("invalid_candidate")
    expected = {"version": 1, "run_key": key, "status": "candidate_prepared" if candidate else "no_changes",
                "source_sha": origin.source_sha, "core_before_sha": before, "candidate_sha": candidate,
                "policy_sha256": policy, "publisher_revision": revision}
    if _canonical(receipt) != _canonical(expected):
        raise HandoffError("plan_mismatch")
    # A completed receipt is not an intent, and vice versa. Do not adopt a
    # partially restored P1 directory (or prefer success over a contradictory failure).
    plans = state/"runs"
    _private_dir(plans)
    plan = plans/key
    _private_dir(plan)
    pending = _record(plan/"intent.json")
    expected_intent = {k:v for k,v in expected.items() if k not in ("status", "candidate_sha")}
    failure = plan/"failure.json"
    if (_canonical(pending) != _canonical({**expected_intent, "state":"started"})
            or failure.exists() or failure.is_symlink()):
        raise HandoffError("plan_mismatch")
    return CandidateBinding(origin, key, before, candidate, policy, revision)


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _separate_states(b2_state, publisher_state):
    b2, publisher = b2_state.resolve(), publisher_state.resolve()
    if (not b2_state.is_absolute() or not publisher_state.is_absolute()
            or b2.is_relative_to(publisher) or publisher.is_relative_to(b2)):
        raise HandoffError("overlapping_state")


def receive_run(b2_state: Path, publisher_state: Path, *, run_id: str,
                repository_id: int, endpoint_sha256: str) -> None:
    """Receive only the ID emitted after B2 commit. No checkout, Git, provider call or send."""
    _separate_states(b2_state, publisher_state)
    origin = require_origin(b2_state, run_id=run_id, repository_id=repository_id, endpoint_sha256=endpoint_sha256)
    _private_dir(publisher_state)  # must already exist and be private
    root = publisher_state/"b2-handoffs"
    root.mkdir(mode=0o700, exist_ok=True)
    _private_dir(root)
    run = root/origin.run_id
    run.mkdir(mode=0o700, exist_ok=True)
    _private_dir(run)
    path = run/"source.json"
    delivery = publisher_state/"deliveries"/origin.run_id
    if not path.exists() and (delivery.exists() or delivery.is_symlink()):
        raise HandoffError("prior_unbound_attempt")
    _store_once(path, {"version": 1, "origin": asdict(origin)})


def _store_once(path, fields):
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        if _canonical(_record(path)) != _canonical(fields):
            raise HandoffError("conflicting_run_binding") from None
    else:
        with os.fdopen(fd, "wb") as f:
            f.write(_canonical(fields))
            f.flush()
            os.fsync(f.fileno())
    for directory in (path.parent, path.parent.parent, path.parent.parent.parent):
        _sync_dir(directory)


def _received(publisher_state, origin):
    root = publisher_state/"b2-handoffs"
    for directory in (publisher_state,root,root/origin.run_id):
        _private_dir(directory)
    if _canonical(_record(root/origin.run_id/"source.json")) != _canonical({"version": 1, "origin": asdict(origin)}):
        raise HandoffError("producer_handoff_mismatch")


def _bind(b2_state, publisher_state, bound):
    origin = bound.origin
    _received(publisher_state, origin)
    path = publisher_state/"b2-handoffs"/origin.run_id/"candidate.json"
    if require_origin(b2_state, run_id=origin.run_id, repository_id=origin.repository_id,
                      endpoint_sha256=origin.endpoint_sha256) != origin:
        raise HandoffError("origin_changed")
    # Never upgrade an unbound send/retained v1 result after the fact.
    delivery = publisher_state/"deliveries"/origin.run_id
    if not path.exists() and (delivery.exists() or delivery.is_symlink()):
        raise HandoffError("prior_unbound_attempt")
    _store_once(path, bound.fields())
    return bound


def bind_cached_plan(b2_state: Path, publisher_state: Path, *, run_id: str, repository_id: int,
                     endpoint_sha256: str, core_before_sha: str, policy_sha256: str,
                     publisher_revision: str) -> CandidateBinding:
    """Select a retained P1 plan for a named B2 execution. NOT proof of send or validation this run."""
    _separate_states(b2_state, publisher_state)
    origin = require_origin(b2_state, run_id=run_id, repository_id=repository_id, endpoint_sha256=endpoint_sha256)
    return _bind(b2_state, publisher_state, _plan(publisher_state, origin, core_before_sha, policy_sha256,
                                                   publisher_revision))


def _prepare_with_origin(b2_state: Path, config: preview.PreviewConfig, origin: B2Origin,
                         *, reader: ReaderAccess | None = None) -> CandidateBinding:
    """Carry the selected producer ID across P1's validation/cache and convergence checks."""
    _separate_states(b2_state, config.state_dir)
    pins = dict(run_id=origin.run_id, repository_id=origin.repository_id, endpoint_sha256=origin.endpoint_sha256)
    def admit():
        if require_origin(b2_state, **pins) != origin:
            raise HandoffError("origin_changed")
        _received(config.state_dir, origin)
    admit()
    transport = None if reader is None else PrivateSource(
        origin, config.source_url, reader, admission=admit, private_states=(b2_state, config.state_dir))
    result = preview.prepare_local_preview(preview.SnapshotEvidence(
        origin.status, "verify", origin.source_sha, "verified"), config,
        **({"private_source": transport} if transport is not None else {}))
    bound = _plan(config.state_dir, origin, result.core_before_sha,
                  preview._policy_sha(config.policy_path), config.publisher_revision)
    if ((result.source_sha, result.run_key, result.candidate_sha, result.policy_sha256) !=
            (origin.source_sha, bound.run_key, bound.candidate_sha, bound.policy_sha256)):
        raise HandoffError("plan_mismatch")
    return _bind(b2_state, config.state_dir, bound)


def prepare_b2_preview(b2_state: Path, config: preview.PreviewConfig, *,
                       run_id: str, repository_id: int, reader: ReaderAccess | None = None) -> CandidateBinding:
    """Fixed-purpose local Publisher intake. No push, attestation by SHA, or scheduler.

    The configured source URL must match the producer's authenticated origin.
    With reader enrollment, authenticated Git acquisition requires an isolated
    Node validator. No credentials are installed or reused from the Snapshot.
    With no reader the original credential-free preview contract is unchanged.
    """
    if config.allow_file_fixture or config.core_url != "https://github.com/upiscium/ObsidianCore.git":
        raise HandoffError("unexpected_repository")
    if reader is None:
        preview._validate_url(config.source_url, fixture=False, core=False)
    elif api_for_clone(config.source_url) is None:
        raise HandoffError("unexpected_repository")
    origin = require_origin(b2_state, run_id=run_id, repository_id=repository_id,
                            endpoint_sha256=sha256(config.source_url.encode()).hexdigest())
    return _prepare_with_origin(b2_state, config, origin, reader=reader)


def publication_state(b2_state: Path, publisher_state: Path, *, run_id: str,
                      repository_id: int, endpoint_sha256: str) -> str:
    """Historical read only, never admission, Git I/O, retry or backfill."""
    try:
        _separate_states(b2_state, publisher_state)
        origin = read_origin(b2_state, run_id=run_id, repository_id=repository_id,
                             endpoint_sha256=endpoint_sha256, current=False)
        root = publisher_state/"b2-handoffs"
        _received(publisher_state, origin)
        try:
            evidence = _record(root/run_id/"candidate.json")
        except FileNotFoundError:
            return "source_received"
        bound = _plan(publisher_state, origin, evidence["core_before_sha"], evidence["policy_sha256"],
                      evidence["publisher_revision"])
        if _canonical(bound.fields()) != _canonical(evidence):
            return "unconfirmed"
        folder = publisher_state/"deliveries"
        try:
            _private_dir(folder)
            _private_dir(folder/run_id)
            intent = _record(folder/run_id/"intent.json")
        except FileNotFoundError:
            return "candidate_bound"
        fields = bound.delivery_fields()
        https = https_delivery_fields(bound)
        if _canonical(intent) == _canonical({**https, "status": "started"}):
            result = _record(folder/run_id/"result.json")
            other = folder/run_id/"reconcile.json"
            if other.exists() or other.is_symlink():
                return "unconfirmed"
            if (bound.candidate_sha is not None and _canonical(result) == _canonical({
                    **https, "status": "published_verified", **HTTPS_UPDATE})):
                return "https_verified_update"
            if bound.candidate_sha is None and _canonical(result) == _canonical({
                    **https, "status": "no_changes_verified"}):
                return "https_verified_no_change"
            return "unconfirmed"
        if _canonical(intent) != _canonical({**fields, "status": "started"}):
            return "unconfirmed"
        result = _record(folder/run_id/"result.json")
        # V1 published_verified or reconciled_verified never attests a send.
        # Bound mode never produces a reconcile.json: an extra result is
        # contradictory, not permission to choose the most positive outcome.
        other = folder/run_id/"reconcile.json"
        if other.exists() or other.is_symlink():
            return "unconfirmed"
        if (bound.candidate_sha is not None and _canonical(result) == _canonical({
                **fields, "status": "published_verified", **FIXTURE_UPDATE})):
            return "fixture_verified_update"
        if bound.candidate_sha is None and _canonical(result) == _canonical({**fields, "status": "no_changes_verified"}):
            return "fixture_verified_no_change"
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        pass
    return "unconfirmed"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Check the private local Publisher handoff for ONE B2 run")
    parser.add_argument("operation", choices=("check-origin", "receive", "bind-plan", "inspect", "prepare-https"))
    parser.add_argument("--b2-state", type=Path, required=True)
    parser.add_argument("--publisher-state", type=Path)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--repository-id", required=True, type=int)
    parser.add_argument("--endpoint-sha256", required=True)
    parser.add_argument("--core-before-sha")
    parser.add_argument("--policy-sha256")
    parser.add_argument("--publisher-revision")
    parser.add_argument("--source-url", help="Pinned, credential-free private Gitea clone URL")
    parser.add_argument("--reader-directory", type=Path, help="Separate private reader enrollment (not the B2 writer)")
    parser.add_argument("--reader-ca-file", type=Path, help="Optional CA file for this private source only")
    parser.add_argument("--policy", type=Path)
    args = parser.parse_args(argv)
    if not args.b2_state.is_absolute() or (args.operation != "check-origin" and args.publisher_state is None):
        parser.error("specify the required private state directories")
    opts = dict(run_id=args.run_id, repository_id=args.repository_id, endpoint_sha256=args.endpoint_sha256)
    try:
        if args.operation == "prepare-https":
            if (not args.source_url or api_for_clone(args.source_url) is None
                    or sha256(args.source_url.encode()).hexdigest() != args.endpoint_sha256
                    or not _digest(args.publisher_revision, 40) or args.reader_directory is None
                    or args.policy is None or not args.policy.is_absolute()):
                raise HandoffError("reader_configuration_missing")
            cfg = preview.PreviewConfig(args.source_url, "https://github.com/upiscium/ObsidianCore.git",
                                        args.policy, args.publisher_state, args.publisher_revision)
            access = ReaderAccess(args.reader_directory, args.reader_ca_file) if args.reader_ca_file else ReaderAccess(args.reader_directory)
            result = prepare_b2_preview(args.b2_state, cfg, run_id=args.run_id,
                                        repository_id=args.repository_id, reader=access)
            state = "candidate_bound" if result.candidate_sha is not None else "no_changes"
        elif args.operation == "inspect":
            state = publication_state(args.b2_state, args.publisher_state, **opts)
        elif args.operation == "receive":
            receive_run(args.b2_state, args.publisher_state, **opts)
            state = "source_received"
        elif args.operation == "bind-plan":
            bind_cached_plan(args.b2_state, args.publisher_state, **opts, core_before_sha=args.core_before_sha,
                             policy_sha256=args.policy_sha256, publisher_revision=args.publisher_revision)
            state = "candidate_bound"
        else:
            require_origin(args.b2_state, **opts)
            state = "source_verified"
    except (OSError, ValueError, TypeError, KeyError, RecursionError, preview.PreviewError):
        state = "unconfirmed"
    print("b2_publication="+state)
    return 2 if state == "unconfirmed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
