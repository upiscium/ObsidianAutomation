"""A prerequisite may share the *current publish stage*, not skip Job exclusion."""
import threading
import uuid

import pytest

from obsidian_automation.github_daily_job import DailyJob, DailyStageFailure
from obsidian_automation.vault_root_activation import B4PublicationFence, DashboardJobFence
from test_303_v1d_vault_root_activation import _Job, _Formatter
from test_b4_failure_stage_receipts import preview


def is_busy(fence):
    with fence.quiesced() as busy:
        return busy


@pytest.mark.parametrize("busy_job", [None, "snapshot_job", "formatter_job", "b3_observer_job", "other_daily"])
def test_real_job_only_exempts_its_own_publisher(tmp_path, busy_job):
    in_publisher, resume = threading.Event(), threading.Event()
    observed = {}

    def runner():
        observed["preview"] = is_busy(fence)
        return preview()

    def publish(_receipt):
        in_publisher.set()
        if not resume.wait(5):
            raise AssertionError("missing test release")
        observed["ordinary"] = is_busy(ordinary)
        observed["publish"] = is_busy(fence)
        raise DailyStageFailure("publication", "daily_note_unconfirmed")

    with DailyJob(tmp_path, runner, configured=lambda: True, publisher=publish) as daily:
        jobs = dict(daily_job=daily, snapshot_job=_Job(busy_job == "snapshot_job"),
                    formatter_job=_Formatter(busy_job == "formatter_job"),
                    b3_observer_job=_Job(busy_job == "b3_observer_job"))
        fence = B4PublicationFence(None, **jobs)
        ordinary = DashboardJobFence(None, **jobs)
        assert is_busy(fence) and not hasattr(fence, "after_change")
        _, row = daily.submit(uuid.uuid4().hex)
        try:
            assert in_publisher.wait(5)
            assert is_busy(fence)  # same run is live, but caller is the wrong thread
            if busy_job == "other_daily":
                with daily._lock, daily.db:
                    daily.db.execute("INSERT INTO runs (run_id,request_id,trigger,status,created) "
                                     "VALUES ('another','another','manual','queued',0)")
        finally:
            resume.set()
        daily._worker.join(5)
        assert not daily._worker.is_alive()
        assert observed == {"preview": True, "ordinary": True, "publish": busy_job is not None}
        assert daily.run(row["run_id"])["failure_code"] == "daily_note_unconfirmed"
        assert is_busy(fence)
