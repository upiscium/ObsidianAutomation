"""Managed periodic settings remain bound to their qualified DAV source."""
from contextlib import closing
from dataclasses import replace
import json

import pytest

from obsidian_automation.note_mode_settings import SettingsConflict
from obsidian_automation.periodic_note_job import PeriodicNotesJob
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.vault_bindings import BINDINGS_FILE
from obsidian_automation.vault_layout import role_folder
from obsidian_automation.vault_root_activation import DashboardJobFence
from test_303_v1b2_dav_verifier import VERIFIED, oc_id
from test_303_v1d_vault_root_activation import activate
from test_periodic_job_dav import FEB29, tick_and_drain
from test_periodic_note_create import DAILY, MONTHLY, VAULT, setup, target_path
from test_periodic_preview import preview_args


def start(store, server, owner, *, qualified=True):
    return PeriodicNotesJob(
        store, owner, DashboardJobFence(store, snapshot_job=owner), managed=True,
        clock=lambda: FEB29, qualified_scope=server.qualification if qualified else None,
        transport_factory=server.factory, proof=VERIFIED,
        preview_factory=preview_args(server)["read_factory"],
    )


def setting(view, mode):
    return dict(revision=view["revision"], mode=mode,
                anchor_local_time=view["anchor_local_time"],
                interval_seconds=view["interval_seconds"])


def test_saved_on_survives_registered_owner_restart_without_relabeling_history(setup):
    store, server = setup
    with closing(SnapshotJob(store.state, None)) as owner:
        with start(store, server, owner) as job:
            view = job.schedule.read()
            saved = job.schedule.save(setting(view, "on"))
            assert saved["effective_mode"] == "on"
            assert tick_and_drain(job)
            verified = job.schedule.read()["last_verified"]
            assert verified and verified["status"] == "confirmed"
    with closing(SnapshotJob(store.state, None)) as restarted_owner:
        with start(store, server, restarted_owner) as restarted:
            view = restarted.schedule.read()
            assert view["mode"] == view["effective_mode"] == "on"
            assert view["last_verified"] == verified
            before = len(server.calls)
            assert tick_and_drain(restarted) and not restarted.tick()
            assert {m for m, _, _ in server.calls[before:]} == {"PROPFIND"}
            assert restarted.schedule.read()["last_verified"]["daily"] == "preserved"


def test_root_change_requires_explicit_off_then_new_scope_and_has_separate_history(setup):
    store, server = setup
    (store.state / BINDINGS_FILE).unlink()
    server.folder(f"{VAULT}/{role_folder('daily')}")
    with closing(SnapshotJob(store.state, None)) as owner:
        with start(store, server, owner) as job:
            enabled_a = job.schedule.save(setting(job.schedule.read(), "on"))
            assert tick_and_drain(job)
            prior = job.schedule.read()["last_verified"]
            assert prior["daily"] == prior["monthly"] == "created_verified"
            assert activate(store, server.nc, fence=job._fence, requested="Other",
                            expected_leaf_id=oc_id(server.nc.nodes["Other"][0]),
                            active_resource_id=oc_id(server.nc.nodes[VAULT][0])).status == "activated"
            calls = len(server.calls)
            assert job.schedule.read()["source_state"] == "rearm_required"
            with pytest.raises(SettingsConflict, match="stale_settings"):
                job.schedule.save(setting(enabled_a, "off"))
    server.qualification = replace(server.qualification, root_chain=(oc_id(server.nc.nodes["Other"][0]),))
    with closing(SnapshotJob(store.state, None)) as owner:
        with start(store, server, owner) as wrong:
            view = wrong.schedule.read()
            assert view["mode"] == "on" and view["effective_mode"] == "off"
            assert view["source_state"] == "rearm_required"
            assert view["last_attempted"] is view["last_verified"] is None and not wrong.tick()
            for mode in ("on", "dry_run"):
                with pytest.raises(SettingsConflict, match="rearm_required"):
                    wrong.schedule.save(setting(view, mode))
            off = wrong.schedule.save(setting(view, "off"))
            assert off["mode"] == off["effective_mode"] == "off"
            assert wrong.schedule.save(setting(off, "on"))["last_verified"] is None and len(server.calls) == calls
            for path in (f"Other/{role_folder('daily')}/{DAILY.note_path}", f"Other/01-MonthlyNote/{MONTHLY.note_path}"):
                parts = path.split("/")
                for n in range(2, len(parts)):
                    server.folder("/".join(parts[:n]))
                server.file(path, b"belongs to B")
            assert tick_and_drain(wrong)
            result_b = wrong.schedule.read()["last_verified"]
            assert result_b["daily"] == result_b["monthly"] == "preserved"
            assert {m for m, _, _ in server.calls[calls:]} == {"PROPFIND"}
            assert owner.db.execute("SELECT count(DISTINCT scope) FROM periodic_note_runs").fetchone() == (2,)


def test_unqualified_restart_is_effectively_off_but_can_save_off(setup):
    store, server = setup
    with closing(SnapshotJob(store.state, None)) as owner:
        with start(store, server, owner) as job:
            on = job.schedule.save(setting(job.schedule.read(), "on"))
            assert on["effective_mode"] == "on"
            assert tick_and_drain(job)
            verified = job.schedule.read()["last_verified"]
            before = len(server.calls)
    with closing(SnapshotJob(store.state, None)) as owner:
        with start(store, server, owner, qualified=False) as job:
            view = job.schedule.read()
            assert view["mode"] == "on" and view["effective_mode"] == "off"
            assert view["source_state"] == "available" and view["last_verified"] == verified
            with pytest.raises(SettingsConflict, match="provider_unqualified"):
                job.schedule.save(setting(view, "on"))
            assert not job.tick() and job.schedule.save(setting(view, "off"))["effective_mode"] == "off"
            assert len(server.calls) == before


def test_local_source_becoming_inconsistent_with_pin_withholds_history_and_denies_save(setup):
    store, server = setup
    with closing(SnapshotJob(store.state, None)) as owner:
        with start(store, server, owner) as job:
            on = job.schedule.save(setting(job.schedule.read(), "on"))
            assert tick_and_drain(job)
            assert store.replace_vault_folder("Other", store.nextcloud_revision()) == "replaced"
            calls = len(server.calls)
            view = job.schedule.read()
            assert view["source_state"] == "unavailable" and view["effective_mode"] == "off"
            assert view["last_attempted"] is view["last_verified"] is None
            with pytest.raises(SettingsConflict, match="stale_settings"):
                job.schedule.save(setting(on, "dry_run"))
            with pytest.raises(SettingsConflict, match="source_unavailable"):
                job.schedule.save(setting(view, "dry_run"))
            assert job.schedule.save(setting(view, "off"))["mode"] == "off" and len(server.calls) == calls
