from datetime import datetime, timedelta, timezone
from dataclasses import replace

import pytest

from obsidian_automation.github_b3_attempts import B3AttemptJournal
from obsidian_automation.github_b3_job import JobNotAvailable
from obsidian_automation.github_sync_stage_status import project_writer_pair
from obsidian_automation.webui_b3_journal_read import B3JournalReadAdapter
from test_github_b3_job import _invoke, setup_job


def test_empty_journal_is_unknown_without_side_effects(tmp_path):
    tmp_path.chmod(0o700)
    with B3AttemptJournal(tmp_path, initialize=True) as journal:
        port = B3JournalReadAdapter(journal, clock=lambda: 1000.0)
        before = journal.snapshot()
        result = project_writer_pair(
            port, now=datetime.fromtimestamp(1000, timezone.utc),
        )
        assert result == {
            "scope": "project_status_and_overview_in_vault",
            "last_pair_completed_at": None,
            "freshness": "unknown",
            "has_unconfirmed": False,
        }
        assert journal.snapshot() == before


def test_only_real_writer_pair_can_be_fresh(setup_job):
    case = setup_job
    with B3AttemptJournal(case["root"], initialize=True) as journal:
        run = _invoke(journal, case)
        assert run["decision"] == "accepted" and run["writer_readback"] == "two_fresh_gets_match_receipt_hashes"
        assert [verb for verb,_ in case["transport"].calls].count("PUT") == 2
        assert [verb for verb,_ in case["transport"].calls[-2:]] == ["GET","GET"]
        port = B3JournalReadAdapter(journal)
        prior_calls = len(case["transport"].calls)
        stamp = datetime.fromtimestamp(run["receipt"]["completed_at"], timezone.utc)
        assert project_writer_pair(port, now=datetime.now(timezone.utc)) == {
            "scope": "project_status_and_overview_in_vault",
            "last_pair_completed_at": stamp.isoformat(timespec="microseconds").replace("+00:00", "Z"),
            "freshness": "fresh",
            "has_unconfirmed": False,
        }
        assert project_writer_pair(port, now=stamp+timedelta(days=2))["freshness"] == "stale"
        assert len(case["transport"].calls) == prior_calls
        # Same desired project is now human-edited. The new attempt is unconfirmed,
        # not another verification or proof of a currently active/persistent conflict.
        case["transport"].project = case["transport"].project.replace(b"status: planning", b"status: done")
        with pytest.raises(JobNotAvailable):
            _invoke(journal, case, request=replace(case["request"], request_id="e"*32))
        before = len(case["transport"].calls)
        view = project_writer_pair(port, now=datetime.now(timezone.utc))
        assert view["has_unconfirmed"] is True
        assert view["last_pair_completed_at"] == stamp.isoformat(timespec="microseconds").replace("+00:00", "Z")
        assert len(case["transport"].calls) == before
