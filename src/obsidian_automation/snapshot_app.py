"""Explicit opt-in nonroot dashboard and embedded scheduler (no installer)."""
from __future__ import annotations

import argparse
from pathlib import Path

from .three_services_server import make_server
from .snapshot_adapter import SnapshotAdapter
from .snapshot_job import SnapshotJob
from .snapshot_setup import SetupStore
from .github_daily_job import DailyJob, DailyStageFailure
from .github_daily_setup import DailySetup, DailySetupError
from .github_daily_runonce import run_once
from .github_daily_deterministic_writer import publish_verified_daily
from .github_project_watcher import GitHubClient
from .core_promotion_job import CorePromotionJob
from .core_promotion_runtime import CorePromotionRuntime
from .vault_root_activation import (
    JobRootGuard, RootPinRefused, https_transport_factory,
)
from .vault_bindings import RoleGuard, physical_folder, record_generation, run_verified
from .chat_import_service import ChatImportService
from .knowledge_service import KnowledgeConfig, KnowledgeService
from .knowledge_proposal import MAX_SOURCE_BYTES
from .project_status_service import ProjectStatusConfig, ProjectStatusService
from .vault_root_webui import build_vault_bindings_ui, build_vault_root_ui


# Only trusted static source errors may appear in B4 durable diagnostics.
_B4_SOURCE_ERRORS = {
    "github_daily_not_configured": ("source_admission", "not_configured"),
    "project_mirror_pull_failed": ("source_pull", "pull_failed"),
    "no_watched_github_projects": ("project_selection", "no_watched_projects"),
    "source_connections_changed": ("source_verification", "source_changed"),
}


def collect_b4_preview(daily_setup: DailySetup, daily_state: Path) -> dict:
    """Project mirror plus GitHub Preview, with bounded error stage markers.

    GitHub observations and local Preview/CAS processing are both owned by
    run_once. They cannot reliably be separated here, so the stage name
    intentionally describes both rather than claiming a specific cause.
    """
    try:
        with daily_setup.project_source() as (config, token):
            try:
                client = GitHubClient(
                    token=token, timeout_seconds=config.request_timeout_seconds,
                )
                result = run_once(
                    config, client, cas_root=daily_state / "cas",
                    preview_root=daily_state / "preview",
                )
            except Exception:
                raise DailyStageFailure(
                    "collection_preview", "collection_or_preview_failed",
                ) from None
        return result
    except DailyStageFailure:
        raise
    except DailySetupError as exc:
        reason = exc.args[0] if len(exc.args) == 1 and type(exc.args[0]) is str else None
        stage, code = _B4_SOURCE_ERRORS.get(
            reason, ("source_admission", "source_unavailable"),
        )
        raise DailyStageFailure(stage, code) from None
    except Exception:
        raise DailyStageFailure("source_admission", "source_unavailable") from None


def job_guards(root_guard) -> dict:
    """#584: each Job also pins the role folders it uses (P2-2, P2-3).

    B3 and the Formatter only read on this host. B4 reads Project notes and
    writes the Daily note, both through the mapping; its publisher runs the
    same guard again right before the PUT (``make_daily_publisher``).
    """
    return {
        "daily": RoleGuard(root_guard, ("project", "daily")),
        "promotion": RoleGuard(root_guard, ("system",)),
    }


def make_daily_publisher(daily_setup, daily_state, store, guard, layout):
    """B4 publisher. #584: re-check the root and role pins right before the
    PUT and write to the Daily folder that check verified. A refusal there is
    reported as "nothing sent", not as an unconfirmed outcome."""
    def daily_publisher(preview_receipt):
        if daily_setup is None or not daily_setup.configured():
            raise ValueError("Daily delivery source no longer configured")
        try:
            verified = guard()
        except RootPinRefused:
            raise DailyStageFailure("publication", "vault_root_refused") from None
        return run_verified(verified, lambda: publish_verified_daily(
            preview_receipt, cas_root=daily_state / "cas", shared=store,
            layout=layout,
        ))
    return daily_publisher


def guard_snapshot_runner(guard, runner):
    """#303: refuse a Snapshot run before any Vault read when the pin fails."""
    def guarded(run_id):
        if guard is not None and guard.status() not in ("ok", "legacy_unpinned"):
            return ("failed", "sync", None)
        return runner(run_id)
    return guarded


def guard_daily_runner(guard, runner):
    """B4 Preview and its publication (same run) are both behind this check."""
    def guarded():
        try:
            verified = guard()
        except RootPinRefused:
            raise DailyStageFailure("source_admission", "source_unavailable") from None
        # Only a RoleGuard returns the mapping it checked; a plain root guard
        # returns None and the pull then reads the record itself.
        return run_verified(verified, runner)
    return guarded


def main() -> int:
    parser = argparse.ArgumentParser(description="Nonroot Snapshot / Core Promotion / GitHub Daily manager")
    parser.add_argument("--state", type=Path, required=True,
                        help="Absolute service-owned shared state directory")
    parser.add_argument("--port", type=int, default=8370)
    parser.add_argument("--bind", default="127.0.0.1",
                        help="Explicit RFC1918/LAN IPv4 for a trusted private dashboard; "
                             "default is loopback")
    parser.add_argument(
        "--allowed-host", action="append", default=[], metavar="NAME",
        help="Host name served by a TLS proxy in front (repeatable). The proxy must pass Host "
             "and Origin unchanged; the bound address keeps working without it",
    )
    parser.add_argument(
        "--webdav-admin-link", action="store_true",
        help="Show a link to /admin/webdav/ (the WebDAV account page, which the proxy must serve "
             "under the same name); off by default",
    )
    parser.add_argument(
        "--daily-publish", action="store_true",
        help="Explicitly opt into B4 canonical Daily Note delivery after verified Preview; "
             "normal/default service starts remain Preview-only",
    )
    parser.add_argument(
        "--chat-import-ui", action="store_true",
        help="Opt into the manual ChatGPT/Claude export ZIP import panel (private "
             "inventory only: no Vault write, no schedule); off by default",
    )
    parser.add_argument(
        "--knowledge-ui", action="store_true",
        help="Opt into the knowledge-proposal panel (local LLM -> 04-AI/Proposals/, create-only) "
             "with an opt-in schedule; needs --knowledge-llm-url and --knowledge-model; off by default",
    )
    parser.add_argument("--knowledge-llm-url", help="OpenAI-compatible base URL of the local LLM")
    parser.add_argument("--knowledge-model", help="Model name sent to the local LLM")
    parser.add_argument("--knowledge-api-key-file", type=Path,
                        help="File holding the LLM API key (optional)")
    parser.add_argument("--knowledge-max-source-bytes", type=int, default=MAX_SOURCE_BYTES,
                        help="Largest conversation sent to the LLM; lower it for a small-context "
                             "model (default %d, minimum 1024)" % MAX_SOURCE_BYTES)
    parser.add_argument("--knowledge-no-structured-output", action="store_true",
                        help="Do not send response_format to the LLM (TSUMGI rejects it); the "
                             "schema goes into the prompt and the reply is parsed strictly")
    parser.add_argument("--knowledge-interval-seconds", type=int, default=3600,
                        help="Scheduled run interval, at least 3600 (default 3600)")
    parser.add_argument("--knowledge-max-per-day", type=int, default=3,
                        help="Scheduled proposals per Japan-time day (default 3)")
    parser.add_argument("--knowledge-max-pending", type=int, default=10,
                        help="Stop scheduled generation at this many unreviewed proposals (default 10)")
    parser.add_argument(
        "--project-status-ui", action="store_true",
        help="Opt into the Project status panel (changes the status line of Project notes from GitHub "
             "activity, with an opt-in schedule); off by default",
    )
    parser.add_argument("--project-status-interval-seconds", type=int, default=6 * 3600,
                        help="Scheduled run interval, at least 3600 (default 21600)")
    parser.add_argument("--project-status-max-changes", type=int, default=10,
                        help="Most status changes written per run (default 10)")
    parser.add_argument(
        "--keep-runs", type=int, default=None, metavar="N",
        help="Opt into deleting old Snapshot run directories after each run, keeping "
             "the newest N (>= 2); off by default",
    )
    args = parser.parse_args()
    if not args.state.is_absolute():
        parser.error("state must be absolute")
    if args.keep_runs is not None and args.keep_runs < 2:
        parser.error("keep-runs must be at least 2")
    knowledge_config = None
    if args.knowledge_ui:
        if not args.knowledge_llm_url or not args.knowledge_model:
            parser.error("--knowledge-ui needs --knowledge-llm-url and --knowledge-model")
        try:
            knowledge_config = KnowledgeConfig(
                llm_url=args.knowledge_llm_url, model=args.knowledge_model,
                api_key_file=args.knowledge_api_key_file,
                interval_seconds=args.knowledge_interval_seconds,
                max_per_day=args.knowledge_max_per_day,
                max_pending=args.knowledge_max_pending,
                structured_output=not args.knowledge_no_structured_output,
                max_source_bytes=args.knowledge_max_source_bytes)
        except ValueError as exc:
            parser.error(str(exc))
    project_status_config = None
    if args.project_status_ui:
        try:
            project_status_config = ProjectStatusConfig(
                interval_seconds=args.project_status_interval_seconds,
                max_changes=args.project_status_max_changes)
        except ValueError as exc:
            parser.error(str(exc))
    state = args.state
    store = SetupStore(state)
    c = store.connections()
    # Every source/Writer action verifies the previously pinned Vault root.
    root_guard = JobRootGuard(store, transport_factory=https_transport_factory)

    def unguarded_runner(run_id):
        current = store.connections()
        return SnapshotAdapter(current, settle_seconds=10)(run_id) if current else ("failed", "sync", None)

    runner = guard_snapshot_runner(root_guard, unguarded_runner)

    # The fresh one-user app owns both B2 and B4. B4 is opt-in and Off until
    # GitHub credentials and a pull-only local Project mirror are configured.
    daily_state = state / "github-daily"

    layout = lambda role: physical_folder(store.state, role)
    layout_generation = lambda: record_generation(store.state)
    daily_setup = DailySetup(daily_state, store, layout=layout,
                             layout_generation=layout_generation)

    def unguarded_daily_runner():
        # Still uses the same B2 read-only Nextcloud mirror and GitHub GET
        # collection; only bounded diagnosis of failure stages is new.
        return collect_b4_preview(daily_setup, daily_state)

    guards = job_guards(root_guard)
    daily_guard = guards.get("daily")
    promotion_guard = guards.get("promotion")
    daily_runner = guard_daily_runner(daily_guard, unguarded_daily_runner)
    daily_publisher = make_daily_publisher(
        daily_setup, daily_state, store, daily_guard, layout,
    )
    # Only these three independent Jobs are scheduled. Retired B3, Formatter,
    # AI and External Import have no active tick hook or public action route.
    daily_context = DailyJob(
        daily_state, daily_runner, configured=daily_setup.configured,
        source_generation=daily_setup.source_fingerprint,
        publisher=daily_publisher if args.daily_publish else None,
    )
    promotion_runtime = CorePromotionRuntime(state, store, promotion_guard)
    promotion_context = CorePromotionJob(
        state / "core-promotion-job", promotion_runtime.run,
        configured=promotion_runtime.configured,
        source_generation=promotion_runtime.source_generation,
    )
    with make_server(
        port=args.port, bind_address=args.bind, snapshot_setup=store,
        minimal_mode=True, allowed_hosts=args.allowed_host,
        webdav_admin_link=args.webdav_admin_link,
    ) as server, _job_context(
        state, runner, configured=c is not None,
        connection_generation=store.generation(),
        retention_keep=args.keep_runs,
    ) as job, daily_context as daily_job, promotion_context as promotion_job:
        server.snapshot_job = job
        server.daily_job = daily_job
        server.daily_setup = daily_setup
        server.core_promotion_job = promotion_job
        server.core_promotion_runtime = promotion_runtime
        # Vault Settings are common configuration, not a fourth Job.
        # Existing verified source/pin/role editors are gated with *all*
        # three Job locks and the Core Promotion effect gate.
        server.vault_root_selection = build_vault_root_ui(store, server)
        server.vault_bindings_editor = build_vault_bindings_ui(store, server)
        if args.chat_import_ui:
            server.chat_import = ChatImportService(state)
        extra = ()
        knowledge = None
        if knowledge_config is not None:
            knowledge = KnowledgeService(
                state, shared=store, guard=root_guard, config=knowledge_config)
            server.knowledge = knowledge
            extra = (knowledge.tick,)
        project_status = None
        if project_status_config is not None:
            project_status = ProjectStatusService(
                state, shared=store, guard=root_guard, config=project_status_config)
            server.project_status = project_status
            extra = extra + (project_status.tick,)
        hooks = tuple(item.tick for item in (daily_job, promotion_job)
                      if item is not None) + extra
        job.start_scheduler(tick_hooks=hooks)
        try:
            server.serve_forever(poll_interval=0.25)
        finally:
            if knowledge is not None:
                knowledge.close()
            if project_status is not None:
                project_status.close()
    return 0


class _job_context:
    def __init__(self, state, runner, configured=True, connection_generation=None,
                 retention_keep=None):
        self.job = SnapshotJob(state, runner, configured=configured,
                               connection_generation=connection_generation,
                               retention_keep=retention_keep)

    def __enter__(self):
        return self.job

    def __exit__(self, *_):
        self.job.close()


if __name__ == "__main__":
    raise SystemExit(main())
