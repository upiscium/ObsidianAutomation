"""A past success only belongs to its admitted source; local status never re-runs a writer."""
from contextlib import closing
from datetime import timedelta
import json

import pytest

from obsidian_automation.periodic_note_job import PeriodicNotesJob
from obsidian_automation.note_requests import RequestsUnavailable
from obsidian_automation.recurring_job import RecurringJob
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.subscription_job import SubscriptionJob
from obsidian_automation.vault_bindings import BINDINGS_FILE
from obsidian_automation.vault_layout import role_folder
from obsidian_automation.vault_root_activation import BINDING_FILE, DashboardJobFence
from test_303_v1b2_dav_verifier import oc_id
from test_303_v1d_vault_root_activation import activate
from test_periodic_job_dav import FEB29, tick_and_drain
from test_periodic_note_create import DAILY, MONTHLY, VAULT, setup, template_path
from test_recurring_inventory import fixture
from test_recurring_job_runtime import NOW, options as task_options
from test_subscription_job_dav import NOW as BILLING_DAY, options as subscription_options
from test_subscription_posting import vault


@pytest.mark.parametrize(("cls", "dataset"), [(PeriodicNotesJob,"setup"), (RecurringJob,"fixture"), (SubscriptionJob,"vault")])
def test_change_without_restart_or_after_rearm_cannot_show_another_sources_success(request, cls, dataset):
    store, s = request.getfixturevalue(dataset)
    args, now = (({"qualified_scope":s.qualification, "transport_factory":s.factory}, FEB29) if cls is PeriodicNotesJob
                 else (task_options(s), NOW) if cls is RecurringJob else (subscription_options(s), BILLING_DAY))
    mapping = store.state / BINDINGS_FILE
    old_mapping = mapping.read_bytes()
    with closing(SnapshotJob(store.state, None)) as owner:
        def job(enabled=True):
            return cls(store, owner, DashboardJobFence(store, snapshot_job=owner), enabled=enabled, clock=lambda: now, **args)

        with job() as active:
            assert tick_and_drain(active)
            first = active.status()["last_run"]
            assert first["status"] in ("complete", "confirmed")
            calls = len(s.calls)
            mapping.unlink()  # defaults refer to a different physical Daily folder
            assert active.status()["last_run"] is None, "old success visible immediately after role mapping change"
            assert active.status()["last_confirmed"] is None
        with job() as stale:
            assert stale.status()["last_run"] is None and stale.status()["last_confirmed"] is None
            assert tick_and_drain(stale)
            assert stale.status()["last_run"] == {"status": "source_unavailable"}  # local refusal, no old details
            assert stale.status()["last_confirmed"] is None
        with job(False):
            pass  # Off releases launch binding, not history
        with job() as rebound:
            assert rebound.status()["last_run"] is None and rebound.status()["last_confirmed"] is None
        with job(False):
            pass
        mapping.write_bytes(old_mapping)
        mapping.chmod(0o600)
        with job() as original:
            assert original.status()["last_confirmed"] == first  # no deletion or retroactive reassignment
            assert len(s.calls) == calls


def test_unscoped_legacy_periodic_rows_are_left_unattributed_even_with_a_matching_launch_binding(setup):
    store, s = setup
    old = (71, FEB29.isoformat(), "2024-02-29", "confirmed", "created_verified", "preserved")
    with closing(SnapshotJob(store.state, None)) as owner:
        with owner.db as db:
            db.execute("CREATE TABLE periodic_note_runs (id INTEGER PRIMARY KEY, admitted_at TEXT NOT NULL, "
                       "date_jst TEXT NOT NULL, status TEXT NOT NULL, daily TEXT NOT NULL, monthly TEXT NOT NULL)")
            db.execute("INSERT INTO periodic_note_runs VALUES (?,?,?,?,?,?)", old)
        fence = DashboardJobFence(store, snapshot_job=owner)
        def launch():
            return PeriodicNotesJob(store, owner, fence, enabled=True, clock=lambda: FEB29,
                                    qualified_scope=s.qualification, transport_factory=s.factory)
        # An existing schedule binding matches today's source. Even that doesn't tell
        # us where a particular legacy run was executed.
        from obsidian_automation.note_job_schedule import _source
        with owner.db as db:
            db.execute("CREATE TABLE periodic_note_schedule_binding (id INTEGER PRIMARY KEY CHECK(id=1), scope TEXT)")
            db.execute("INSERT INTO periodic_note_schedule_binding VALUES (1,?)", (_source(store)[1],))
        with launch() as current:
            assert current.status()["last_run"] is None, "current enrollment cannot backfill a legacy receipt's source"
            assert current.status()["last_confirmed"] is None and not s.calls
            assert tick_and_drain(current)
            confirmed = current.status()["last_confirmed"]
            assert confirmed["status"] == "confirmed" and confirmed["id"] == 72 and confirmed["confirmed_at"] == FEB29.isoformat()
        with launch() as reopened:
            assert reopened.status()["last_run"] == reopened.status()["last_confirmed"] == confirmed
            with owner.db as db:
                assert db.execute("SELECT id,admitted_at,date_jst,status,daily,monthly,scope,confirmed_at "
                                  "FROM periodic_note_runs WHERE id=71").fetchone() == (*old, None, None)


def test_partial_pair_never_refreshes_earlier_periodic_confirmation(setup):
    store, s = setup
    now = [FEB29]
    with closing(SnapshotJob(store.state, None)) as owner, PeriodicNotesJob(
        store, owner, DashboardJobFence(store, snapshot_job=owner), enabled=True, clock=lambda: now[0],
        qualified_scope=s.qualification, transport_factory=s.factory
    ) as job:
        assert tick_and_drain(job)
        historical = job.status()["last_confirmed"]
        assert historical == job.status()["last_run"] and historical["confirmed_at"] == FEB29.isoformat()
        now[0] += timedelta(minutes=1)
        s.file(template_path(DAILY), b"template no longer matches its approved revision")
        assert tick_and_drain(job)
        status = job.status()
        assert (status["last_run"]["status"], status["last_run"]["daily"], status["last_run"]["monthly"]) == (
            "incomplete", "blocked", "created_verified")
        assert status["last_run"]["confirmed_at"] is None and status["last_confirmed"] == historical


def test_pinned_root_switch_does_not_relabel_a_confirmed_pair(setup):
    store, s = setup
    # Keep the *same* default role mapping on both Vaults. Only the actual #303
    # root pin and selected Vault change; the DB, enrolled account and JST day stay.
    (store.state / BINDINGS_FILE).unlink()
    s.folder(f"{VAULT}/{role_folder('daily')}")
    with closing(SnapshotJob(store.state, None)) as owner:
        fence = DashboardJobFence(store, snapshot_job=owner)
        def start(enabled=True):
            return PeriodicNotesJob(store, owner, fence, enabled=enabled, clock=lambda: FEB29,
                                    qualified_scope=s.qualification, transport_factory=s.factory)

        with start() as first:
            assert tick_and_drain(first)
            a = first.status()["last_confirmed"]
            assert a["daily"] == a["monthly"] == "created_verified"
            assert activate(store, s.nc, fence=fence, requested="Other", expected_leaf_id=oc_id(s.nc.nodes["Other"][0]),
                            active_resource_id=oc_id(s.nc.nodes[VAULT][0])).status == "activated"
            assert store.load_nextcloud()["vault_folder"] == "Other"
            before = (len(s.calls), len(s.nc.calls))
            assert first.status()["last_run"] is None and first.status()["last_confirmed"] is None
        with start() as stale:
            assert not stale.status()["last_confirmed"]
        with start(False):
            pass
        with start() as second:
            assert second.status()["last_confirmed"] is None and second.status()["last_run"] is None
            assert (len(s.calls), len(s.nc.calls)) == before
            # B already contains both notes: unlike A, no fresh create or even note GET is warranted.
            for folder, target in ((role_folder("daily"), DAILY), ("01-MonthlyNote", MONTHLY)):
                parts = f"Other/{folder}/{target.note_path}".split("/")
                for i in range(2, len(parts)):
                    s.folder("/".join(parts[:i]))
                s.file("/".join(parts), b"human-authored")
            assert tick_and_drain(second)
            b = second.status()["last_confirmed"]
            assert b["daily"] == b["monthly"] == "preserved" and b["id"] != a["id"]
            assert {m for m,p,h in s.calls[before[0]:]} == {"PROPFIND"}
            assert owner.db.execute("SELECT count(DISTINCT scope) FROM periodic_note_runs WHERE status='confirmed'").fetchone() == (2,)
            print(json.dumps({"root_A": [a["daily"], a["monthly"]], "root_B_before_tick": None,
                              "root_B_after_tick": [b["daily"], b["monthly"]], "confirmed_scopes_retained": 2}))


def test_source_becoming_invalid_during_local_status_read_withholds_the_entire_pair(setup):
    store, s = setup
    with closing(SnapshotJob(store.state, None)) as owner, PeriodicNotesJob(
        store, owner, DashboardJobFence(store, snapshot_job=owner), enabled=True, clock=lambda: FEB29,
        qualified_scope=s.qualification, transport_factory=s.factory
    ) as job:
        assert tick_and_drain(job) and job.status()["last_confirmed"]["daily"] == "created_verified"
        before = len(s.calls)
        def change_mapping(sql):
            if sql.startswith("SELECT id,admitted_at") and "periodic_note_runs" in sql:
                (store.state / BINDINGS_FILE).write_bytes(b"bad role mapping")
        owner.db.set_trace_callback(change_mapping)
        try:
            status = job.status()
            assert status["last_run"] is None and status["last_confirmed"] is None
        finally:
            owner.db.set_trace_callback(None)
        assert len(s.calls) == before


@pytest.mark.parametrize("split", ["saved_folder", "pin_instance", "activation_account"])
def test_restart_cannot_reuse_a_stale_pin_whose_path_and_chain_still_hash_to_the_old_digest(setup, split):
    store, s = setup
    rid = "1" * 32
    with closing(SnapshotJob(store.state, None)) as owner:
        def start():
            return PeriodicNotesJob(store, owner, DashboardJobFence(store, snapshot_job=owner), enabled=True,
                                    manual_enabled=True, clock=lambda: FEB29, qualified_scope=s.qualification,
                                    transport_factory=s.factory)
        with start() as current:
            assert tick_and_drain(current) and current.status()["last_confirmed"]["status"] == "confirmed"
            current.submit_manual(rid)
            current._worker.join(5)
            assert current.lookup_manual(rid)["status"] == "confirmed"
        if split == "saved_folder":
            # Simulate restored/diverged local state: changed saved Vault, NO matching activation.
            assert store.replace_vault_folder("Other", store.nextcloud_revision()) == "replaced"
        else:
            path = store.state / BINDING_FILE
            saved = json.loads(path.read_bytes())
            if split == "pin_instance":
                saved["current"]["instance_id"] = "differentinstance"
            else:
                saved["source_sha256"] = "0" * 64
            path.write_text(json.dumps(saved))
        calls = len(s.calls)
        with start() as stale:
            assert stale.status()["last_run"] is None and stale.status()["last_confirmed"] is None
            with pytest.raises(RequestsUnavailable):
                stale.lookup_manual(rid)
            with pytest.raises(RequestsUnavailable):
                stale.submit_manual(rid)
            assert stale._worker is None and len(s.calls) == calls
