"""#511 P2/A: strictly synthetic, opt-in non-force Push/readback proof.

No CLI, scheduler, production credentials or HTTPS Push support. Source records
come from read-only SnapshotJob SQLite, never from caller-constructed JSON.
"""
from __future__ import annotations

import fcntl
import math
import os
import re
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import local_publication_preview as lp
from .local_publication_preview import readback_candidate as _readback

_RUN_ID = re.compile(r"[a-f0-9]{32}\Z")
_MARKER = "OA511-P2-ISOLATED-FIXTURE-v1\n"
_REVISION = 1


class DeliveryError(lp.PreviewError):
    """A non-secret, fixed reason code for P2 fixture admission failure."""


@dataclass(frozen=True)
class FixtureDeliveryConfig:
    """Never use for production: file-only, under an explicit disposable root."""

    preview: lp.PreviewConfig
    b2_state: Path
    b2_run_id: str
    b2_connection_generation: str
    fixture_root: Path
    enabled: bool = False


@dataclass(frozen=True)
class DeliveryResult:
    status: str
    run_id: str
    source_sha: str
    core_before_sha: str | None
    candidate_sha: str | None


def _relative_under(path: Path, root: Path) -> Path:
    try:
        return path.resolve(strict=True).relative_to(root)
    except (OSError, ValueError) as exc:
        raise DeliveryError("fixture_out_of_bounds") from exc


def _fixture_repo(url: str, root: Path, expected: str) -> Path:
    parsed = urlsplit(url)
    if (parsed.scheme != "file" or parsed.netloc or parsed.query or parsed.fragment
        or parsed.username is not None or parsed.password is not None
        or not parsed.path.startswith("/")):
        raise DeliveryError("fixture_url_only")
    raw = Path(unquote(parsed.path))
    if raw.is_symlink():
        raise DeliveryError("fixture_out_of_bounds")
    # A matching basename under b2-state or a nested directory is not
    # the fixed disposable endpoint. Admit only the root's direct sibling.
    if _relative_under(raw, root) != Path(expected):
        raise DeliveryError("wrong_fixture_repository")
    return raw


def _validate_fixture(config: FixtureDeliveryConfig) -> None:
    if not config.enabled or not config.preview.allow_file_fixture:
        raise DeliveryError("fixture_disabled")
    root_path = config.fixture_root
    if root_path.is_symlink() or not root_path.is_dir():
        raise DeliveryError("untrusted_fixture_root")
    root = root_path.resolve(strict=True)
    if root.stat().st_mode & 0o077:
        raise DeliveryError("untrusted_fixture_root")
    marker = root / ".oa511-p2-disposable-fixture"
    if (marker.is_symlink() or not marker.is_file()
        or marker.read_text() != _MARKER
        or marker.stat().st_mode & 0o077):
        raise DeliveryError("untrusted_fixture_root")
    _fixture_repo(config.preview.source_url, root, "source.git")
    _fixture_repo(config.preview.core_url, root, "core.git")
    # Lexical is_relative_to is insufficient for '..' or an ancestor symlink.
    try:
        local_state = config.preview.state_dir.resolve().relative_to(root)
        b2_state = config.b2_state.resolve(strict=True).relative_to(root)
    except (OSError, ValueError) as exc:
        raise DeliveryError("fixture_out_of_bounds") from exc
    # The isolated fixture has fixed sibling paths. Merely checking that
    # state is under root would permit writes inside source.git/core.git or
    # the B2 owner's directory, violating the no-extra-effects boundary.
    if local_state != Path("p2-state") or b2_state != Path("b2-state"):
        raise DeliveryError("fixture_out_of_bounds")
    if not _RUN_ID.fullmatch(config.b2_run_id):
        raise DeliveryError("invalid_b2_run_id")
    if (not isinstance(config.b2_connection_generation, str)
        or not 1 <= len(config.b2_connection_generation) <= 128
        or any(ord(char) < 32 for char in config.b2_connection_generation)):
        raise DeliveryError("invalid_connection_generation")


def read_verified_b2_run(
    state: Path, *, run_id: str, connection_generation: str
) -> lp.SnapshotEvidence:
    """Read the latest terminal B2 run and connection binding, with zero writes.

    This proves the current SQLite run/connection contract in the same service
    trust domain. A deployed B2-origin identity/credential gate is still P2/B.
    """
    if not _RUN_ID.fullmatch(run_id):
        raise DeliveryError("invalid_b2_run_id")
    if state.is_symlink() or not state.is_dir() or state.stat().st_mode & 0o077:
        raise DeliveryError("untrusted_b2_state")
    dbfile = state / "snapshot.sqlite3"
    if dbfile.is_symlink() or not dbfile.is_file():
        raise DeliveryError("untrusted_b2_state")
    try:
        conn = sqlite3.connect(dbfile.as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            names = conn.execute(
                "SELECT source_name,destination_name FROM settings WHERE id=1"
            ).fetchone()
            verified = conn.execute(
                "SELECT verified FROM connection_write WHERE id=1"
            ).fetchone()
            binding = conn.execute(
                "SELECT generation FROM connection_binding WHERE id=1"
            ).fetchone()
            latest = conn.execute(
                "SELECT run_id,trigger,status,stage,remote_ref,created,completed "
                "FROM runs ORDER BY created DESC,rowid DESC LIMIT 1"
            ).fetchone()
            # B2 has a single owner and inserts each admission once. A clock
            # rollback must not make an older run eligible to publish again.
            last_admitted = conn.execute("SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise DeliveryError("b2_state_unreadable") from exc
    if (
        names != ("nextcloud", "gitea")
        or verified != (1,)
        or binding != (connection_generation,)
    ):
        raise DeliveryError("b2_binding_unverified")
    if latest is None or latest[0] != run_id or last_admitted != (run_id,):
        raise DeliveryError("b2_not_latest")
    if (
        latest[1] not in {"scheduled", "manual"}
        or latest[2] not in {"saved", "no_changes"}
        or latest[3] != "verify"
        or not all(type(t) in (int, float) and math.isfinite(t) for t in latest[5:])
        or not 0 <= latest[5] <= latest[6]
    ):
        raise DeliveryError("b2_run_not_verified")
    try:
        lp._sha(latest[4])
    except lp.PreviewError as exc:
        raise DeliveryError("b2_run_not_verified") from exc
    return lp.SnapshotEvidence(latest[2], latest[3], latest[4], "verified")


def _check_current_b2(config: FixtureDeliveryConfig, evidence: lp.SnapshotEvidence) -> None:
    if read_verified_b2_run(config.b2_state, run_id=config.b2_run_id,
                            connection_generation=config.b2_connection_generation) != evidence:
        raise DeliveryError("b2_changed_before_delivery")


def _write(path: Path, fields: dict[str, object]) -> None:
    lp._atomic_receipt(path, fields)


def _load_record(path: Path) -> dict[str, object]:
    try:
        return lp._read_receipt(path)
    except lp.PreviewError:
        raise DeliveryError("invalid_delivery_receipt") from None


def _bound_fields(
    *, config: FixtureDeliveryConfig, evidence: lp.SnapshotEvidence,
    run_key: object, before: object, candidate: object, policy: str,
) -> dict[str, object]:
    """Join the B2 authority to the recorded P1 plan, not just a SHA-shaped string."""
    try:
        inputs = lp._preview_inputs(lp._sha(evidence.remote_ref), lp._sha(before),
                                    policy, lp._sha(config.preview.publisher_revision))
        receipt = config.preview.state_dir / "receipts" / f"{inputs['run_key']}.json"
        prepared = lp._recorded_candidate(receipt, inputs)
    except lp.PreviewError:
        raise DeliveryError("invalid_delivery_receipt") from None
    if run_key != inputs["run_key"] or candidate != prepared:
        raise DeliveryError("invalid_delivery_receipt")
    return {**inputs, "candidate_sha": prepared, "version": _REVISION, "run_id": config.b2_run_id,
            "connection_generation": config.b2_connection_generation}


def _result_from(fields: dict[str, object], status: str) -> DeliveryResult:
    return DeliveryResult(
        status, str(fields["run_id"]), str(fields["source_sha"]),
        str(fields["core_before_sha"]),
        str(fields["candidate_sha"]) if fields["candidate_sha"] else None,
    )


def _recorded_status(path: Path, fields: dict[str, object], allowed: tuple[str, ...]) -> str | None:
    """An optional terminal record must describe this entire intent, except for status."""
    if not path.exists() and not path.is_symlink():
        return None
    record = _load_record(path)
    status = record.pop("status", None)
    if record != fields or type(status) is not str or status not in allowed:
        raise DeliveryError("invalid_delivery_receipt")
    return status


def _result_saved(run_dir: Path, fields: dict[str, object], status: str) -> DeliveryResult:
    _write(run_dir / "result.json", {**fields, "status": status})
    return _result_from(fields, status)


def _reconcile_existing(
    run_dir: Path,
    config: FixtureDeliveryConfig,
    evidence: lp.SnapshotEvidence,
    *,
    env: dict[str, str], state: Path,
) -> DeliveryResult:
    """Reconcile an existing intent/receipt. Never resend an unknown push."""
    # The first SQLite read precedes delivery.lock. Another run may already
    # have completed its own publication of this exact candidate in between.
    _check_current_b2(config, evidence)
    if run_dir.is_symlink() or not run_dir.is_dir():
        raise DeliveryError("unsafe_delivery_state")
    intent = _load_record(run_dir / "intent.json")
    policy = lp._policy_sha(config.preview.policy_path)
    if (intent.get("run_id") != config.b2_run_id or intent.get("source_sha") != evidence.remote_ref
            or intent.get("connection_generation") != config.b2_connection_generation
            or intent.get("publisher_revision") != config.preview.publisher_revision
            or intent.get("policy_sha256") != policy):
        raise DeliveryError("delivery_authority_changed")
    candidate = intent.get("candidate_sha")
    fields = _bound_fields(config=config, evidence=evidence, run_key=intent.get("run_key"),
                           before=intent.get("core_before_sha"), candidate=candidate, policy=policy)
    if intent != {**fields, "status": "started"}:
        raise DeliveryError("invalid_delivery_receipt")
    allowed = ("blocked_conflict", "no_changes_verified") if candidate is None else (
        "blocked_conflict", "published_verified", "unknown")
    status = _recorded_status(run_dir / "result.json", fields, allowed)
    reconcile_path = run_dir / "reconcile.json"
    if _recorded_status(reconcile_path, fields, ("reconciled_verified",)):
        # Missing result is possible across a crash. A known terminal
        # conflict, no-op or success is not the precursor of reconciliation.
        if candidate is None or status not in (None, "unknown"):
            raise DeliveryError("invalid_delivery_receipt")
        return _result_from(fields, "already_published_verified")
    if status == "published_verified":
        return _result_from(fields, "already_published_verified")
    if status == "no_changes_verified":
        return _result_from(fields, "already_no_changes_verified")
    if status == "blocked_conflict":
        return _result_from(fields, status)
    if candidate is None:
        return _result_from(fields, "unknown")
    runs = state / "runs"
    plan = runs / str(fields["run_key"])
    core = plan / "core"
    if any(p.is_symlink() for p in (runs, plan, core, core / ".git")) or not (core / ".git").is_dir():
        return _result_from(fields, "unknown")
    # After a possible send, only an independent fetched exact ref/tree
    # can attest a later match of this intent, not who caused it.
    try:
        verified = _readback(
            config.preview.core_url, state=state, env=env,
            before=str(fields["core_before_sha"]),
            candidate=str(candidate), local_core=core,
        )
    except (lp.PreviewError, OSError):
        verified = False
    if not verified:
        return _result_from(fields, "unknown")
    _check_current_b2(config, evidence)
    _write(reconcile_path, {**fields, "status": "reconciled_verified"})
    return _result_from(fields, "reconciled_verified")


def deliver_disposable_fixture(config: FixtureDeliveryConfig) -> DeliveryResult:
    """Opt-in, marked disposable FILE-only E2E. Never push a real endpoint.

    No credentials. No production entrypoint. Only a validated exact-SHA
    local candidate can reach the single-ref, non-force fixture push.
    """
    _validate_fixture(config)  # No state writes or Git calls before this gate.
    evidence = read_verified_b2_run(
        config.b2_state, run_id=config.b2_run_id,
        connection_generation=config.b2_connection_generation,
    )
    state = config.preview.state_dir
    lp._private_dir(state)
    lp._private_dir(state / "deliveries")
    try:
        fd = os.open(
            state / "delivery.lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600,
        )
    except OSError as exc:
        raise DeliveryError("unsafe_delivery_lock") from exc
    try:
        if os.fstat(fd).st_mode & 0o077:
            raise DeliveryError("unsafe_delivery_lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DeliveryError("delivery_busy") from exc
        with tempfile.TemporaryDirectory(
            prefix=".delivery-git-home-", dir=state
        ) as home:
            env = lp._git_env(Path(home), fixture=True)
            run_dir = state / "deliveries" / config.b2_run_id
            if run_dir.exists() or run_dir.is_symlink():
                return _reconcile_existing(
                    run_dir, config, evidence, env=env, state=state
                )
            preview = lp.prepare_local_preview(evidence, config.preview)
            before = preview.core_before_sha
            candidate = preview.candidate_sha
            if candidate is not None and preview.status not in {
                "candidate_prepared", "already_prepared"
            }:
                raise DeliveryError("invalid_preview_result")
            core = state / "runs" / preview.run_key / "core"
            source = state / "runs" / preview.run_key / "source"
            policy_file = state / "runs" / preview.run_key / "policy.toml"
            if (
                lp._candidate_sha(
                    core, before, env=env, policy_path=policy_file
                ) != candidate
            ):
                raise DeliveryError("candidate_changed")
            lp._assert_projection_converged(source, core, policy_file)
            # P1 validation may take time. Re-admit the latest B2 run and its
            # connection generation immediately before any potential write.
            _check_current_b2(config, evidence)
            if lp._policy_sha(config.preview.policy_path) != preview.policy_sha256:
                raise DeliveryError("policy_changed_before_delivery")
            fields = _bound_fields(
                config=config, evidence=evidence, run_key=preview.run_key,
                before=before, candidate=candidate, policy=preview.policy_sha256,
            )
            # Durable authority and intent are written BEFORE any write effect.
            try:
                run_dir.mkdir(mode=0o700)
            except FileExistsError as exc:
                raise DeliveryError("unreconciled_delivery") from exc
            _write(run_dir / "intent.json", {**fields, "status": "started"})
            if (
                lp._remote_head(config.preview.source_url, env=env, cwd=state)
                != evidence.remote_ref
                or lp._remote_head(config.preview.core_url, env=env, cwd=state)
                != before
            ):
                return _result_saved(run_dir, fields, "blocked_conflict")
            # Reading the two refs is not atomic with the Snapshot Job's
            # admission. Don't dispatch if a newer run is already visible.
            _check_current_b2(config, evidence)
            if candidate is None:
                return _result_saved(run_dir, fields, "no_changes_verified")
            # This is a fixture ONLY: no "+" refspec, no --force, no automatic
            # retry. The Core cloned by P1 has no remotes or write credentials.
            try:
                lp._git(
                    ["push", "--porcelain", "--no-verify",
                     config.preview.core_url, f"{candidate}:refs/heads/main"],
                    cwd=core, env=env,
                )
            except lp.PreviewError:
                # Transport failure after send may still have applied.
                pass
            try:
                verified = _readback(
                    config.preview.core_url, state=state, env=env,
                    before=before, candidate=candidate, local_core=core,
                )
            except (lp.PreviewError, OSError):
                verified = False
            return _result_saved(
                run_dir, fields,
                "published_verified" if verified else "unknown",
            )
    finally:
        os.close(fd)
