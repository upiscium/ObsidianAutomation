"""Explicit opt-in nonroot dashboard and embedded scheduler (no installer)."""
from __future__ import annotations

import argparse
import hashlib
from contextlib import nullcontext
import re
import tomllib
from pathlib import Path

from .admin_dashboard import make_server
from .snapshot_adapter import Connections, SnapshotAdapter
from .snapshot_job import SnapshotJob
from .b2_publication import receive_run
from .snapshot_setup import SetupStore
from .github_daily_job import DailyJob, DailyStageFailure
from .github_b3_observer_job import B3ObserverJob
from .b3_phase_runtime import B3PhaseRuntime
from .github_b3_watcher_bridge import collect_b3_read_only
from .github_daily_setup import DailySetup, DailySetupError
from .github_daily_runonce import run_once
from .github_daily_deterministic_writer import publish_verified_daily
from .b4_periodic_note import B4DailyPrerequisite
from .periodic_note_job import PeriodicNotesJob
from .periodic_preview import PeriodicPreview
from .recurring_job import RecurringJob
from .subscription_job import SubscriptionJob
from .github_project_watcher import GitHubClient
from .vault_format_job import FormatterJob
from .vault_format_source import FormatterSource, FormatterSourceError
from .vault_root_activation import (
    B4PublicationFence, DashboardJobFence, JobRootGuard, RootPinRefused, https_transport_factory,
)
from .vault_bindings import RoleGuard, physical_folder, record_generation, run_verified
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
        # B4 reads Project notes (P2-2) and writes the Daily note (P2-3) through
        # the mapping; its Daily body links only to GitHub, not to Project paths.
        "daily": RoleGuard(root_guard, ("project", "daily")),
        "b3": RoleGuard(root_guard, ("project",)),
        "formatter": RoleGuard(root_guard, ("system",)),
    }


def make_daily_publisher(daily_setup, daily_state, store, guard, layout, *, periodic: B4DailyPrerequisite):
    """The opted-in app requires both the #584 guard and the #596 handoff."""
    def daily_publisher(preview_receipt):
        with periodic.fence.quiesced() as busy:
            if busy is not False:
                raise DailyStageFailure("publication", "daily_note_unconfirmed")
            if daily_setup is None or not daily_setup.configured():
                raise ValueError("Daily delivery source no longer configured")
            try:
                verified = guard()
            except RootPinRefused:
                raise DailyStageFailure("publication", "vault_root_refused") from None
            return run_verified(verified, lambda: publish_verified_daily(
                preview_receipt, cas_root=daily_state / "cas", shared=store,
                layout=layout, periodic=periodic,
            ))
    return daily_publisher


def guard_snapshot_runner(guard, runner):
    """#303: refuse a Snapshot run before any Vault read when the pin fails."""
    def guarded(run_id):
        if guard is not None and guard.status() not in ("ok", "legacy_unpinned"):
            return ("failed", "sync", None)
        return runner(run_id)
    return guarded


def make_snapshot_runner(store, provisioned, *, repository_id=None, endpoint_sha256=None, settle_seconds=10):
    """Return a B2 runner, not a publisher. The optional observations never send."""
    from .b2_publication_origin import B2Origin
    from .snapshot_setup import observe_publisher_origin

    def run(run_id):
        if store is not None and repository_id is not None:
            current, generation = store.publisher_connections()
        else:
            current, generation = store.connections() if store else provisioned, None
        if current is None:
            return "failed", "sync", None
        adapter = SnapshotAdapter(current, settle_seconds=settle_seconds)
        if (repository_id is None or store is None or not generation or current.branch != "main"
                or hashlib.sha256(current.git_remote.encode()).hexdigest() != endpoint_sha256):
            return adapter(run_id)
        # Only the enrolled shared SetupStore is eligible. Snapshot runs once
        # with its original configuration even when optional provenance is missing.
        try:
            endpoint = observe_publisher_origin(store, generation=generation, repository_id=repository_id, source_sha=None)
        except Exception:
            endpoint = None  # optional evidence cannot suppress or retry the B2 run
        result = adapter(run_id)
        status, stage, sha = result
        if (endpoint is not None and status in ("saved", "no_changes") and stage == "verify" and sha
                and endpoint == endpoint_sha256):
            try:
                if observe_publisher_origin(store, generation=generation, repository_id=repository_id,
                                            source_sha=sha) == endpoint:
                    return B2Origin(run_id, status, sha, generation, repository_id, endpoint)
            except Exception:
                pass  # B2's own verified result is distinct from the optional handoff
        return result
    return run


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


def guard_formatter_runner(guard, source):
    def guarded():
        try:
            verified = guard()
        except RootPinRefused:
            raise FormatterSourceError("formatter_root_pin_refused") from None
        return run_verified(verified, source)
    return guarded


def main() -> int:
    parser = argparse.ArgumentParser(description="Nonroot snapshot dashboard; opt-in deployment only")
    parser.add_argument("--config", type=Path, help="Legacy provisioned connection file")
    parser.add_argument("--state", type=Path, help="Fresh service-owned state directory")
    parser.add_argument("--publisher-origin-repository-id", type=int, metavar="ID",
                        help="Record private B2 run provenance for the pinned Gitea repository; never start a Publisher")
    parser.add_argument("--publisher-origin-endpoint-sha256", help="Pin the exact private HTTPS clone URL by its SHA-256")
    parser.add_argument("--publisher-handoff-state", type=Path, help="Notify a preprovisioned private Publisher "
                        "directory after B2 commits (ID only; never run a validator or push)")
    parser.add_argument("--port", type=int, default=8370)
    parser.add_argument("--github-publication-status", action="store_true",
                        help="Opt in to reading the local GitHub publication history projection.")
    parser.add_argument("--github-status-request-history", action="store_true",
                        help="Opt in to reading recorded Project Status Writer request history.")
    parser.add_argument("--bind", default="127.0.0.1",
                        help="Explicit RFC1918/LAN IPv4 for a trusted private dashboard; "
                             "default is loopback")
    parser.add_argument(
        "--daily-publish", action="store_true",
        help="Explicitly opt into B4 canonical Daily Note delivery after verified Preview; "
             "normal/default service starts remain Preview-only",
    )
    periodic_schedule = parser.add_mutually_exclusive_group()
    periodic_schedule.add_argument("--periodic-notes", action="store_true",
        help="Reconcile today's Daily and this month's Monthly at startup and hourly in Asia/Tokyo. Default OFF.")
    periodic_schedule.add_argument("--periodic-schedule-ui", action="store_true",
        help="Use the saved, initially Off, JST Periodic Notes schedule in Global System Settings.")
    parser.add_argument("--periodic-dry-run", action="store_true", help="Expose read-only JST Daily/Monthly planning.")
    parser.add_argument("--periodic-run-once", action="store_true", help="Expose explicit current JST Daily/Monthly checks.")
    subscription_schedule = parser.add_mutually_exclusive_group()
    subscription_schedule.add_argument("--subscriptions", action="store_true", help="Reconcile current-month Subscriptions; default OFF.")
    subscription_schedule.add_argument("--subscription-schedule-ui", action="store_true", help="Manage saved JST Subscription schedule.")
    parser.add_argument("--subscription-run-once", action="store_true", help="Expose explicit Subscription Sync.")
    recurring_schedule = parser.add_mutually_exclusive_group()
    recurring_schedule.add_argument("--recurring-tasks", action="store_true", help="Check Recurring definitions; default OFF.")
    recurring_schedule.add_argument("--recurring-schedule-ui", action="store_true", help="Manage saved JST Recurring schedule.")
    parser.add_argument("--recurring-run-once", action="store_true", help="Expose manual Recurring Run Once.")
    parser.add_argument(
        "--vault-root-ui", action="store_true",
        help="#303: enable the WebUI to confirm the Nextcloud account, preview and "
             "explicitly switch the Vault root (restricted contract); default OFF",
    )
    parser.add_argument(
        "--vault-bindings-ui", action="store_true",
        help="#584: enable the WebUI to preview, save, reset and roll back the "
             "role folder mapping (daily, project, system); default OFF",
    )
    args = parser.parse_args()
    capture = args.publisher_origin_repository_id is not None
    if (capture != (args.publisher_origin_endpoint_sha256 is not None)
            or capture and (args.state is None or not 0 < args.publisher_origin_repository_id < 2**63
                            or not re.fullmatch(r"[0-9a-f]{64}", args.publisher_origin_endpoint_sha256))):
        parser.error("publisher origin capture requires --state, a positive repository ID and an exact endpoint digest")
    inbox = args.publisher_handoff_state
    if inbox is not None and (not capture or not inbox.is_absolute()
                              or inbox.resolve().is_relative_to(args.state.resolve())
                              or args.state.resolve().is_relative_to(inbox.resolve())):
        parser.error("publisher handoff requires pinned capture and a separate absolute Publisher state directory")
    if args.vault_root_ui and args.state is None:
        parser.error("--vault-root-ui requires the fresh shared --state app")
    if args.vault_bindings_ui and args.state is None:
        parser.error("--vault-bindings-ui requires the fresh shared --state app")
    if (args.config is None) == (args.state is None):
        parser.error("select exactly one of --config and --state")
    if args.daily_publish and args.state is None:
        parser.error("--daily-publish requires the fresh shared --state app")
    for flag in ("periodic_notes", "periodic_schedule_ui", "periodic_dry_run", "periodic_run_once",
                 "subscriptions", "subscription_schedule_ui", "subscription_run_once",
                 "recurring_tasks", "recurring_schedule_ui", "recurring_run_once"):
        if getattr(args, flag) and args.state is None:
            parser.error(f"--{flag.replace('_', '-')} requires the fresh shared --state app")
    store = None
    if args.state is not None:
        if not args.state.is_absolute():
            parser.error("state must be absolute")
        store = SetupStore(args.state)
        c = store.connections()
        state = args.state
    else:
        with args.config.open("rb") as stream:
            data = tomllib.load(stream)
        if set(data) != {"state", "rclone_remote", "git_remote", "branch", "policy", "rclone_config"}:
            parser.error("expected six provisioned connection keys")
        c = Connections(state=Path(data["state"]), rclone_remote=data["rclone_remote"],
                        git_remote=data["git_remote"], branch=data["branch"],
                        policy=Path(data["policy"]), rclone_config=Path(data["rclone_config"]))
        c.validate()
        state = c.state
    # #303 V1/D: every Job checks the pinned Vault root before it reads or
    # writes. With no activation ever made this allows without provider I/O.
    root_guard = (JobRootGuard(store, transport_factory=https_transport_factory)
                  if store is not None else None)

    unguarded_runner = make_snapshot_runner(store, c, repository_id=args.publisher_origin_repository_id,
                                            endpoint_sha256=args.publisher_origin_endpoint_sha256)
    runner = guard_snapshot_runner(root_guard, unguarded_runner)
    origin_sink = (make_origin_sink(state, inbox, args.publisher_origin_repository_id, args.publisher_origin_endpoint_sha256)
                   if inbox is not None else None)

    # The fresh one-user app owns both B2 and B4. B4 is opt-in and Off until
    # GitHub credentials and a pull-only local Project mirror are configured.
    daily_state = state / "github-daily" if store else None

    layout = (lambda role: physical_folder(store.state, role)) if store is not None else None
    layout_generation = (lambda: record_generation(store.state)) if store is not None else None
    daily_setup = (DailySetup(daily_state, store, layout=layout,
                              layout_generation=layout_generation)
                   if store is not None else None)

    def unguarded_daily_runner():
        # Still uses the same B2 read-only Nextcloud mirror and GitHub GET
        # collection; only bounded diagnosis of failure stages is new.
        return collect_b4_preview(daily_setup, daily_state)

    guards = job_guards(root_guard) if root_guard is not None else {}
    daily_guard = guards.get("daily")
    project_guard = guards.get("b3")
    system_guard = guards.get("formatter")
    daily_runner = guard_daily_runner(daily_guard, unguarded_daily_runner)

    # B2/B4 and Formatter share one timer thread. No Writer is injected:
    # Source-side deployment is always read-only, irrespective of UI state.
    formatter_state = state / "vault-formatter" if store else None
    formatter_source = (FormatterSource(formatter_state, store, layout=layout,
                                        layout_generation=layout_generation)
                        if store else None)

    formatter_runner = (guard_formatter_runner(system_guard, formatter_source)
                        if formatter_source is not None else None)
    formatter_context = (
        FormatterJob(formatter_state, formatter_runner,
                     configured=formatter_source.configured,
                     source_generation=formatter_source.generation)
        if formatter_source is not None else nullcontext(None)
    )

    # The single in-app scheduler ticks B4. Publication requires explicit
    # --daily-publish regardless of whether --bind exposes a private LAN UI.
    daily_context = (
        DailyJob(daily_state, daily_runner, configured=daily_setup.configured)
        if daily_setup is not None else nullcontext(None)
    )

    # B3 uses B4's configured read-only Project source. There is NO B3
    # canonical Writer, Promotion, or publishing callback. OFF by default;
    # its independent observer Job is ticked only by the existing scheduler.
    b3_state = state / "github-b3" if store is not None else None
    b3_context = (
        B3ObserverJob(
            b3_state,
            project_guard.wrap(
                lambda: collect_b3_read_only(daily_setup, state_root=b3_state)),
            configured=daily_setup.configured,
            generation=daily_setup.source_fingerprint,
            phase_generation=daily_setup.phase_source_fingerprint,
            phase_collector=project_guard.wrap(lambda expected: collect_b3_read_only(
                daily_setup, state_root=b3_state,
                expected_generation=expected,
            )),
            source_lock=daily_setup.phase_receipt_guard,
        )
        if daily_setup is not None else nullcontext(None)
    )
    publication_observer = lambda: None
    if args.github_publication_status:
        from .github_publication_status_file import read_publication_history
        publication_observer = read_publication_history
    request_history_observer = lambda: None
    if args.github_status_request_history:
        from .github_status_request_file import read_request_history
        request_history_observer = read_request_history
    with make_server(port=args.port, bind_address=args.bind,
                     publication_observer=publication_observer,
                     request_history_observer=request_history_observer,
                     snapshot_setup=store) as server, _job_context(
            state, runner, configured=c is not None,
            connection_generation=store.generation() if store else None,
            origin_sink=origin_sink) as job, daily_context as daily_job, formatter_context as formatter_job, b3_context as b3_job:
        server.snapshot_job = job
        server.daily_job = daily_job
        server.daily_setup = daily_setup
        server.formatter_job = formatter_job
        server.b3_observer_job = b3_job
        if args.vault_root_ui:
            # Opt-in only. Without the flag the routes stay 404/405.
            server.vault_root_selection = build_vault_root_ui(store, server)
        if args.vault_bindings_ui:
            # Opt-in only (#584 P2-4). Without the flag the routes stay 404/405.
            server.vault_bindings_editor = build_vault_bindings_ui(store, server)
        # Phase scheduling is an independent, durable, OFF-by-default B3
        # observer-only admission. There is deliberately no public control
        # route or UI activation in this source slice.
        if args.daily_publish:
            fence = B4PublicationFence(store, snapshot_job=job, daily_job=daily_job,
                                       formatter_job=formatter_job, b3_observer_job=b3_job)
            daily_job.publisher = make_daily_publisher(
                daily_setup, daily_state, store, daily_guard, layout,
                periodic=B4DailyPrerequisite(fence))
        phase_job = B3PhaseRuntime(b3_job) if b3_job is not None else None
        hooks = tuple(item.tick for item in (daily_job, formatter_job, b3_job, phase_job)
                      if item is not None)
        dashboard_fence = (DashboardJobFence(store, snapshot_job=job, daily_job=daily_job,
                                             formatter_job=formatter_job, b3_observer_job=b3_job)
                           if store is not None else None)
        periodic_context = (PeriodicNotesJob(store, job, dashboard_fence, enabled=args.periodic_notes,
                                              manual_enabled=args.periodic_run_once, managed=args.periodic_schedule_ui)
                            if store is not None else nullcontext(None))
        subscription_context = (SubscriptionJob(store, job, dashboard_fence, enabled=args.subscriptions,
                                                manual_enabled=args.subscription_run_once, managed=args.subscription_schedule_ui)
                               if store is not None else nullcontext(None))
        recurring_context = (RecurringJob(store, job, dashboard_fence, enabled=args.recurring_tasks,
                                          managed=args.recurring_schedule_ui, manual_enabled=args.recurring_run_once)
                             if store is not None else nullcontext(None))
        with periodic_context as periodic, subscription_context as subscriptions, recurring_context as recurring:
            if args.periodic_schedule_ui: server.periodic_settings = periodic.schedule
            if args.recurring_schedule_ui: server.recurring_settings = recurring.schedule
            if args.subscription_schedule_ui: server.subscription_settings = subscriptions.schedule
            if args.periodic_dry_run: server.periodic_preview = PeriodicPreview(store, dashboard_fence)
            if args.periodic_run_once: server.periodic_run_once = periodic
            if args.subscription_run_once: server.subscription_run_once = subscriptions
            if args.recurring_run_once: server.recurring_run_once = recurring
            hooks += tuple(owner.tick for owner, enabled in (
                (periodic, args.periodic_notes or args.periodic_schedule_ui),
                (subscriptions, args.subscriptions or args.subscription_schedule_ui),
                (recurring, args.recurring_tasks or args.recurring_schedule_ui)) if enabled)
            job.start_scheduler(tick_hooks=hooks)
            try:
                server.serve_forever(poll_interval=0.25)
            finally:
                job.stop_scheduler()
    return 0


def make_origin_sink(state: Path, inbox: Path, repository_id: int, endpoint_sha256: str):
    def receive(run_id):
        receive_run(state, inbox, run_id=run_id, repository_id=repository_id, endpoint_sha256=endpoint_sha256)
    return receive


class _job_context:
    def __init__(self, state, runner, configured=True, connection_generation=None, origin_sink=None):
        self.job = SnapshotJob(state, runner, configured=configured, connection_generation=connection_generation,
                               origin_sink=origin_sink)

    def __enter__(self):
        return self.job

    def __exit__(self, *_):
        self.job.close()


if __name__ == "__main__":
    raise SystemExit(main())
