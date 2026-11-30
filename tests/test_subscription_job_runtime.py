"""Subscription scheduler has an independent opt-in receipt and bounded lifecycle."""
from contextlib import closing
from datetime import date, datetime, timedelta, timezone

from obsidian_automation.subscription_job import SubscriptionJob
from obsidian_automation.subscription_sync import SubscriptionSyncResult
from obsidian_automation.subscription_posting import SubscriptionPostingResult
from obsidian_automation.snapshot_job import SnapshotJob
from test_303_v1d_vault_root_activation import FakeFence
from test_periodic_note_create import setup


def drain(job):
    with job._owner._lock:
        worker = job._worker
    if worker:
        worker.join(5)
        assert not worker.is_alive()


def test_subscription_job_persists_independent_fixed_receipt(setup):
    store, _ = setup
    today = date(2024, 2, 29)
    observed = []

    def sync(store, fence, **kwargs):
        observed.append(kwargs)
        return SubscriptionSyncResult("created_verified",
                                     SubscriptionPostingResult("posted_verified", "matching_readback", 2, 204))

    with closing(SnapshotJob(store.state, None)) as owner:
        job = SubscriptionJob(store, owner, FakeFence(), enabled=True,
                              clock=lambda: datetime(2024, 2, 29, 12, tzinfo=timezone.utc),
                              sync=sync)
        assert job.tick()
        drain(job)
        receipt = job.status()["last_run"]
        assert receipt["status"] == "confirmed"
        assert (receipt["monthly"], receipt["posting"], receipt["verified_count"]) == (
            "created_verified", "posted_verified", 2)
        assert observed[0]["today"] == today and observed[0]["enabled"] is True
        assert not owner.db.execute("SELECT 1 FROM runs").fetchone()
        job.close()


def test_subscription_busy_defers_and_failure_does_not_replace_confirmed(setup):
    store, _ = setup
    clock = [datetime(2024, 2, 29, 12, tzinfo=timezone.utc)]
    result = [SubscriptionSyncResult("preserved",
             SubscriptionPostingResult("reconciled", "matching_readback", 1))]

    def sync(*_args, **_kwargs):
        if isinstance(result[0], Exception):
            raise result[0]
        return result[0]

    with closing(SnapshotJob(store.state, None)) as owner:
        fence = FakeFence(busy=True)
        job = SubscriptionJob(store, owner, fence, enabled=True, clock=lambda: clock[0], sync=sync)
        # busy runs are local deferrals and do not poison other job tables.
        assert job.tick()
        drain(job)
        assert job.status()["last_run"]["status"] == "deferred_busy"
        fence.busy = False
        clock[0] += timedelta(minutes=5)
        assert job.tick()
        drain(job)
        assert job.status()["last_run"]["status"] == "confirmed"
        historical = job.status()["last_confirmed"]
        result[0] = RuntimeError("sensitive message must not persist")
        clock[0] += timedelta(hours=1)
        assert job.tick()
        drain(job)
        receipt = job.status()["last_run"]
        assert receipt["status"] == "incomplete"
        assert receipt["posting"] == "unconfirmed"
        assert "sensitive" not in repr(receipt)
        assert job.status()["last_confirmed"] == historical
        job.close()
