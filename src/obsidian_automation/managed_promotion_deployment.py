from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sys
from typing import Any, Sequence

from . import promotion_deployment as _deployment
from .core_audit_observation import CoreAuditObservation, CorePolicyMismatch, POLICY_MISMATCH_REASON, project_core_audit
from .core_ordered_observation import CoreConflictObservation, CoreOrderedObservation, audit_scope, project_ordered
from .core_ordered_witness import OrderedWitness, private_artifact_matches
from .core_live_reconciliation import ReconciliationError, _binding, _json, audit_live, parse_plan, store_artifact
from .core_promotion import promotion_plan_sha256
from .core_promotion_transport import (
    ConditionalPutReadbackConflict, HTTPResponse, PromotionTransportConflict, PromotionTransportError,
    _real_http_request, load_checkpoint,
)
from .managed_promotion_transport import execute_managed_promotion
from .webdav_create import WebDAVCreateError, _read_password


def _plan_still_bound(opts, digest, git_runner):
    plan = opts["plan"]
    return (digest == promotion_plan_sha256(plan)
            and _deployment._head_commit(opts["core_repository"], git_runner=git_runner) == plan.head_commit
            and _deployment._policy_sha256(opts["config_path"]) == plan.policy_sha256
            and private_artifact_matches(opts["core_repository"].parent / "plans",
                                         digest + ".promotion-plan.json", digest))


def _record_conflict(witness, failure, before, opts, git_runner, sink):
    """Inside the original lock. No effects, additional DAV, retries or private error text."""
    if witness is None or before is None or type(failure) is not ConditionalPutReadbackConflict:
        return "unverified"
    try:
        event = witness.conflict(failure)
        plan = opts["plan"]
        if (event is None
                or (event.base_commit, event.head_commit) != (plan.base_commit, plan.head_commit)
                or (before.source_repository, before.last_observed_core_commit, before.policy_version,
                    before.policy_sha256) != (plan.source_repository, plan.base_commit, plan.policy_version, plan.policy_sha256)
                or load_checkpoint(opts["checkpoint_path"]) != before
                or event.scope_sha256 != audit_scope(_binding(opts["base_url"], opts["username"]), plan.policy_sha256)
                or not _plan_still_bound(opts, event.plan_sha256, git_runner)):
            return "unverified"
    except Exception:
        return "unverified"  # optional telemetry must never mask the original transport conflict
    try:
        sink(event)
    except Exception:
        return "unavailable"  # may already have been renamed; do not re-execute or retry delivery
    return "recorded"


def run_promotion_cycle(*, audit_sink: Callable[[CoreAuditObservation], None] | None = None,
                        ordered_sink: Callable[[CoreOrderedObservation], None] | None = None,
                        conflict_sink: Callable[[CoreConflictObservation], None] | None = None,
                        policy_mismatch_sink: Callable[[CorePolicyMismatch], None] | None = None,
                        checkpoint_history_sink: _deployment.HistorySink | None = None, **kwargs: Any):
    """Ordered promotion, then read-only Live verification when Core is unchanged.

    A missing/modified Live file produces live_drift, never an automatic PUT.
    Repair is an explicit, digest-selected reconciliation CLI operation.
    """
    ordered = None
    ordered_delivery = "not_requested"
    git_runner = kwargs.get("git_runner", _deployment._run_git)
    observing = ordered_sink is not None or conflict_sink is not None

    def observe_ordered(**opts):
        nonlocal ordered, ordered_delivery
        # Invoked under the ordinary producer lock, *only* for a new ordered
        # plan. Use an invocation-local executor, never a module-global override
        # which could route a concurrent invocation's private receipt to this sink.
        try:
            witness = OrderedWitness(opts["plan"], opts["base_url"], opts["username"], opts["transport"] or _real_http_request)
        except (ValueError, WebDAVCreateError):
            witness = None
        before = None
        if witness is not None and conflict_sink is not None:
            try:
                before = load_checkpoint(opts["checkpoint_path"])
            except (OSError, ValueError, PromotionTransportError):
                pass  # the executor still validates its checkpoint normally
        try:
            result = execute_managed_promotion(**(dict(opts, transport=witness) if witness is not None else opts))
        except PromotionTransportConflict as exc:
            if conflict_sink is not None:
                exc.conflict_delivery = _record_conflict(witness, exc, before, opts, git_runner, conflict_sink)
            raise
        # The writer has finished. A failed observation/delivery must not
        # repeat a transaction, change its checkpoint, or undo a partial effect.
        if ordered_sink is None:
            return result
        ordered_delivery = "unverified"
        if witness is None:
            return result
        try:
            digest, path, receipt, checkpoint = result
            if load_checkpoint(opts["checkpoint_path"]) == checkpoint:
                candidate = witness.finish(receipt, digest, checkpoint)
                if candidate is not None:
                    receipt_leaf = digest + ".promotion-receipt.json"
                    if (path == opts["receipt_directory"] / receipt_leaf
                            and private_artifact_matches(opts["receipt_directory"], receipt_leaf, digest)
                            and _plan_still_bound(opts, receipt.plan_sha256, git_runner)):
                        ordered = candidate
        except (OSError, ValueError, TypeError, PromotionTransportError, _deployment.PromotionDeploymentError):
            ordered = None
        if ordered is not None:
            try:
                ordered_sink(ordered)
                ordered_delivery = "recorded"
            except Exception:
                ordered_delivery = "unavailable"  # no retry, including on post-rename fsync failure
        return result

    result = _deployment.run_promotion_cycle(_executor=observe_ordered if observing else execute_managed_promotion,
                                             _policy_mismatch_sink=policy_mismatch_sink,
                                             _checkpoint_history_sink=checkpoint_history_sink, **kwargs)
    if result.result != "up_to_date":
        return replace(result, ordered_observation=ordered, ordered_delivery=ordered_delivery)
    root = Path(kwargs["state_root"])
    config = Path(kwargs["config_path"])
    # The ordinary transport released this same lock. Revalidate the local
    # fetched HEAD/checkpoint before observing Live so another promotion cannot
    # silently advance the desired state between those two critical sections.
    with _deployment._production_lock(root / "promotion.lock"):
        checkpoint = load_checkpoint(root / "checkpoint.json")
        current = _deployment._head_commit(root / "ObsidianCore", git_runner=git_runner)
        if (current != result.head_commit or checkpoint.last_observed_core_commit != current
            or checkpoint.source_repository != _deployment.CORE_REPOSITORY
                or checkpoint.policy_version != _deployment.PROMOTION_POLICY_VERSION):
            raise ReconciliationError("promotion_state_changed_before_live_audit")
        try:
            _deployment._check_policy_digest(checkpoint, _deployment._policy_sha256(config), current, policy_mismatch_sink)
        except _deployment.CheckpointPolicyMismatch:
            if policy_mismatch_sink is None:
                raise ReconciliationError("promotion_state_changed_before_live_audit") from None
            raise
        started_at = datetime.now(timezone.utc)
        reads = 0
        complete = True
        request = kwargs.get("http_transport") or _real_http_request

        def counted_get(**options):
            nonlocal reads, complete
            if options["method"] != "GET":
                raise ReconciliationError("unexpected_audit_method")
            response = request(**options)
            reads += 1
            if type(response) is not HTTPResponse or not (
                response.status == 404 or (response.status == 200 and response.complete_get is True)
            ):
                complete = False
            return response

        plan = audit_live(
            core_repository=root / "ObsidianCore", core_commit=current, config_path=config,
            base_url=kwargs["base_url"], username=kwargs["username"],
            password=_read_password(Path(kwargs["password_file"])),
            timeout=kwargs.get("timeout", 30.0), transport=counted_get,
        )
        # Mint this observation only from the completed, scoped live audit,
        # never from an ordered promotion's `up_to_date` return alone. Bind
        # its bytes to the independently observed policy, revision and account.
        data = _json(plan)
        digest = sha256(data).hexdigest()
        plan = parse_plan(data, digest)
        if (plan["core_commit"] != current or plan["policy_sha256"] != checkpoint.policy_sha256
                or plan["target_binding"] != _binding(kwargs["base_url"], kwargs["username"])
                or checkpoint != load_checkpoint(root / "checkpoint.json")
                or _deployment._head_commit(root / "ObsidianCore", git_runner=git_runner) != current
                or _deployment._policy_sha256(config) != checkpoint.policy_sha256):
            raise ReconciliationError("promotion_state_changed_during_live_audit")
        if not complete or reads != plan["audited_files"]:
            return replace(result, result="audit_unverified", audit_delivery="unverified")
        if plan["observations"]:
            digest, path = store_artifact(root / "drift/plans", plan, "live-drift-plan")
            result = replace(result, result="live_drift", plan_sha256=digest, plan_path=path)
        # Do not silently upgrade the established v1 handoff for an installation
        # which enabled only --core-audit-status and still runs a v1 reader.
        scope_tag = audit_scope(plan["target_binding"], checkpoint.policy_sha256) if observing else None
        audit = CoreAuditObservation(started_at, current, digest, plan["audited_files"], len(plan["observations"]), scope_tag)
        delivery = "not_requested"
        if audit_sink is not None:
            try:
                audit_sink(audit)  # inside the existing lock; no effect/replay on failure
                delivery = "recorded"
            except (KeyError, OSError, ValueError, TypeError, RecursionError):
                delivery = "unavailable"
        return replace(result, live_audit=audit, audit_delivery=delivery)


def main(argv: Sequence[str] | None = None) -> int:
    """Production CLI: exit 3 on detected drift; never repair from a timer."""
    from .core_audit_status_file import (
        record_checkpoint_history, record_last_audit, record_last_conflict, record_last_ordered,
        record_last_policy_mismatch,
    )
    parser = _deployment._parser()
    parser.add_argument("--core-audit-status", action="store_true",
                        help="Record the last completed managed-path audit in the fixed status directory.")
    parser.add_argument("--core-ordered-status", action="store_true",
                        help="Also record ordered results, conflicts, local policy stops and checkpoint history (not Live convergence).")
    args = parser.parse_args(argv)
    if args.core_ordered_status and not args.core_audit_status:
        parser.error("--core-ordered-status requires --core-audit-status")
    try:
        result = run_promotion_cycle(
            state_root=args.state_root, config_path=args.config,
            base_url=args.base_url or "", username=args.username or "",
            password_file=args.password_file, timeout=args.timeout,
            audit_sink=record_last_audit if args.core_audit_status else None,
            ordered_sink=record_last_ordered if args.core_ordered_status else None,
            conflict_sink=record_last_conflict if args.core_ordered_status else None,
            policy_mismatch_sink=record_last_policy_mismatch if args.core_ordered_status else None,
            checkpoint_history_sink=record_checkpoint_history if args.core_ordered_status else None,
        )
    except PromotionTransportConflict as exc:
        message = "conflict: promotion transport conflict"
        if args.core_ordered_status:
            message += "; conflict_delivery=" + exc.conflict_delivery
        print(message, file=sys.stderr)
        return 3
    except (OSError, WebDAVCreateError, _deployment.PromotionDeploymentError, PromotionTransportError) as exc:
        if args.core_ordered_status and isinstance(exc, _deployment.CheckpointPolicyMismatch):
            print(f"error: {POLICY_MISMATCH_REASON}; policy_mismatch_delivery={exc.delivery}", file=sys.stderr)
        elif args.core_ordered_status and isinstance(exc, _deployment.CheckpointHistoryRefusal):
            print(f"error: checkpoint_history={exc.relation}; history_delivery={exc.delivery}", file=sys.stderr)
        else:
            print("error: promotion or Live audit failed; no convergence claimed", file=sys.stderr)
        return 2
    print(json.dumps({
        "result": result.result, "base_commit": result.base_commit,
        "head_commit": result.head_commit, "plan_sha256": result.plan_sha256,
        "plan_path": None if result.plan_path is None else str(result.plan_path),
        "receipt_sha256": result.receipt_sha256,
        "receipt_path": None if result.receipt_path is None else str(result.receipt_path),
        "core_promotion": project_core_audit(result.live_audit, checkpoint_history=result.checkpoint_history),
        **({"history_delivery": result.history_delivery} if args.core_ordered_status else {}),
        "audit_delivery": result.audit_delivery,
        "ordered_delivery": result.ordered_delivery,
        "ordered_this_run": project_ordered(result.ordered_observation, now=datetime.now(timezone.utc)),
        "audit_scope": "core_tracked_managed_paths" if result.result in {"up_to_date", "live_drift", "audit_unverified"} else "ordered_core_changes",
    }, ensure_ascii=False, sort_keys=True))
    if result.result == "audit_unverified":
        return 2
    return 3 if result.result == "live_drift" else 0
