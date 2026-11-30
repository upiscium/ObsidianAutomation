"""#596 periodic scheduling and recovery over a disposable private HTTP DAV."""
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone

import pytest

from obsidian_automation.periodic_note_job import PeriodicNotesJob
from obsidian_automation.periodic_create_journal import PendingCreates
from obsidian_automation.periodic_notes import PeriodicTarget
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.snapshot_setup import SetupStore
from test_303_v1d_vault_root_activation import FakeFence
from test_periodic_note_create import (
    DAILY,
    MONTHLY,
    puts,
    rendered,
    setup as dav,
    target_path,
)


FEB29 = datetime(2024, 2, 29, 14, 59, tzinfo=timezone.utc)
MARCH1 = (PeriodicTarget("daily", date(2024, 3, 1)), PeriodicTarget("monthly", date(2024, 3, 1)))


@contextmanager
def scheduled(store, clock, server, *, enabled=True, qualified=True, fence=None):
    # SnapshotJob is a real owner, even though this test's runner is inert.
    with closing(SnapshotJob(
        store.state, lambda _: ("no_changes", "verify", None), configured=False
    )) as snapshot, PeriodicNotesJob(
        store, snapshot, fence or FakeFence(), enabled=enabled, clock=lambda: clock[0],
        transport_factory=server.factory, qualified_scope=server.qualification if qualified else None,
    ) as job:
        yield job


def tick_and_drain(job):
    dispatched = job.tick()
    if dispatched:
        job._worker.join(5)
        assert not job._worker.is_alive()
    return dispatched


def test_default_off_has_no_admission_and_no_dav_io(dav):
    store, server = dav
    with closing(SnapshotJob(store.state, lambda _: pytest.fail("B2 must not run"))) as owner:
        with PeriodicNotesJob(store, owner, FakeFence(), qualified_scope=server.qualification,
                              transport_factory=server.factory) as job:
            assert not job.tick()
            assert job.status() == {"enabled": False, "next_due": None, "last_run": None, "last_confirmed": None}
            assert not owner.db.execute("SELECT 1 FROM runs").fetchall()
            assert not server.calls


def test_scheduler_uses_jst_hour_and_leap_day_rollover_without_backfill(dav):
    store, server = dav
    clock = [FEB29]  # JST 23:59
    with scheduled(store, clock, server) as job:
        assert tick_and_drain(job)
        assert [p for p, _ in puts(server)] == [target_path(DAILY), target_path(MONTHLY)]
        assert job.status()["next_due"] == "2024-02-29T15:00:00+00:00"
        server.calls.clear()
        assert not job.tick()
        assert server.calls == []
        clock[0] += timedelta(minutes=1)  # March 1 00:00 JST
        assert tick_and_drain(job)
        assert job.status()["last_run"]["date_jst"] == "2024-03-01"
        assert [p for p, _ in puts(server)] == [target_path(t) for t in MARCH1]
        server.calls.clear()
        clock[0] += timedelta(days=5)
        assert tick_and_drain(job) and not job.tick()
        assert [p for p, _ in puts(server)] == [target_path(PeriodicTarget("daily", date(2024, 3, 6)))]
        assert job.status()["last_run"]["monthly"] == "preserved"


def test_hourly_and_same_hour_restart_preserve_both_hand_edits(dav):
    store, server = dav
    clock = [FEB29 - timedelta(hours=1)]
    with scheduled(store, clock, server) as job:
        assert tick_and_drain(job)
        for target in (DAILY, MONTHLY):
            server.file(target_path(target), b"edited " + target.title.encode())
        server.calls.clear()
        clock[0] += timedelta(hours=1)
        assert tick_and_drain(job)
        assert set(job.status()["last_run"][r] for r in ("daily", "monthly")) == {"preserved"}
        assert {m for m, _, _ in server.calls} == {"PROPFIND"}
    server.calls.clear()
    with scheduled(SetupStore(store.state), clock, server) as restarted:
        assert tick_and_drain(restarted) and not restarted.tick()
        assert {m for m, _, _ in server.calls} == {"PROPFIND"}
        for target in (DAILY, MONTHLY):
            assert server.contents[target_path(target)] == b"edited " + target.title.encode()


def test_unqualified_create_is_blocked_without_writes(dav):
    store, server = dav
    with scheduled(store, [FEB29], server, qualified=False) as job:
        assert tick_and_drain(job)
        assert set(job.status()["last_run"][k] for k in ("daily", "monthly")) == {"blocked"}
        assert not puts(server)
        assert not any(m in {"PUT", "MKCOL"} for m, _, _ in server.calls)


@pytest.mark.parametrize(("outcome", "observed", "expected"), [
    (412, "different", "conflict"),
    ("drop", "absent", "unconfirmed"),
])
@pytest.mark.parametrize("ambiguous_target", [DAILY, MONTHLY])
def test_ambiguous_create_reconciles_without_retransmitting(dav, outcome, observed, expected, ambiguous_target):
    store, server = dav
    note = target_path(ambiguous_target)
    other_role = "monthly" if ambiguous_target.role == "daily" else "daily"

    def ambiguous(s, path, body):
        if path != note:
            return None
        if observed == "different":
            s.file(path, b"concurrent edit")
        return outcome

    server.on_put = ambiguous
    clock = [FEB29 - timedelta(hours=1)]
    with scheduled(store, clock, server) as job:
        assert tick_and_drain(job)
        run = job.status()["last_run"]
        assert (run["status"], run[ambiguous_target.role], run[other_role]) == (
            "incomplete", expected, "created_verified")
        assert [p for p, _ in puts(server)] == [target_path(DAILY), target_path(MONTHLY)]
    server.calls.clear()
    with scheduled(SetupStore(store.state), clock, server) as restarted:
        assert tick_and_drain(restarted)
        assert restarted.status()["last_run"][ambiguous_target.role] == expected
        assert PendingCreates(store.state).get(ambiguous_target) is not None
        if observed == "different":
            assert server.contents[note] == b"concurrent edit"
        server.file(note, rendered(server, ambiguous_target))
        clock[0] += timedelta(hours=1)
        assert tick_and_drain(restarted)
        assert restarted.status()["last_run"][ambiguous_target.role] == "reconciled"
        assert PendingCreates(store.state).get(ambiguous_target) is None
        assert {m for m, _, _ in server.calls} <= {"GET", "PROPFIND"}
