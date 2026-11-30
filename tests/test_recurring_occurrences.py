"""The ordinary pytest suite uses only synthetic, Core-checked golden dates."""
from copy import deepcopy
from datetime import date, datetime, timezone
import json
from pathlib import Path

import pytest

from obsidian_automation.recurring_occurrences import RecurringPlanError, plan_recurring_occurrences


CASES = json.loads((Path(__file__).parent / "fixtures/recurring_occurrences.json").read_text(encoding="utf-8"))
BASE = {"type": "recurring-task", "uid": "rct_fixture", "title": "Test", "enabled": True,
        "frequency": "daily", "anchor": "2024-02-29"}


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_core_golden_dates(case):
    raw = deepcopy(case["definition"])
    today = date.fromisoformat(case["today"])
    result = plan_recurring_occurrences(raw, today=today)
    assert result == tuple(map(date.fromisoformat, case["expected"]))
    assert raw == case["definition"]
    assert plan_recurring_occurrences(raw, today=today) == result


@pytest.mark.parametrize("changes", [
    {"type": "task"}, {"uid": "missing-prefix"}, {"title": " "}, {"frequency": "cron"},
    {"anchor": "2024-02-30"}, {"anchor": "0099-12-31"}, {"interval": 0}, {"interval": 366},
    {"lookahead_days": 91}, {"lookahead_days": -1}, {"lookahead_days": 0.5},
    {"priority": "urgent"}, {"start_offset_days": -366}, {"due_offset_days": 366},
    {"weekdays": [1]}, {"frequency": "weekly", "weekdays": None},
    {"frequency": "weekly", "weekdays": []}, {"frequency": "weekly", "weekdays": [1, 1]},
    {"frequency": "weekly", "weekdays": [7, 8]}, {"frequency": "weekly", "weekdays": [True]},
    {"frequency": "weekly", "weekdays": ["2"]}, {"month_week": "last", "month_weekday": 7},
    {"frequency": "monthly", "month_week": 2}, {"frequency": "monthly", "month_weekday": 3},
    {"frequency": "monthly", "month_week": "5", "month_weekday": 1},
    {"frequency": "monthly", "month_week": 6, "month_weekday": 1},
    {"frequency": "monthly", "month_week": None, "month_weekday": None},
    {"frequency": "monthly", "month_week": "last", "month_weekday": True},
])
def test_invalid_definitions_never_fall_back_to_a_different_recurrence(changes):
    with pytest.raises(RecurringPlanError):
        plan_recurring_occurrences({**BASE, **changes}, today=date(2024, 2, 29))


def test_local_date_not_clock_and_no_clipped_window():
    with pytest.raises(RecurringPlanError):
        plan_recurring_occurrences(BASE, today=datetime(2024, 2, 29, 15, tzinfo=timezone.utc))
    with pytest.raises(RecurringPlanError):
        plan_recurring_occurrences(BASE, today=date.max)
    end = plan_recurring_occurrences({**BASE, "lookahead_days": 90}, today=date(2024, 2, 29))
    assert len(end) == 91 and end[-1] == date(2024, 5, 29)


def test_frontmatter_is_not_an_already_normalized_core_object():
    # The Core generator calls normalizeDefinition first. A camelCase key
    # in frontmatter cannot override the reviewed lookahead limit.
    raw = {**BASE, "lookaheadDays": 20000, "lookahead_days": "2", "interval": "2",
           "anchor": "2024-02-29T23:59:00", "start_offset_days": -3, "due_offset_days": 3}
    assert plan_recurring_occurrences(raw, today=date(2024, 2, 29)) == (date(2024, 2, 29), date(2024, 3, 2))
    for off in (False, None, 1, "true"):
        assert plan_recurring_occurrences({**raw, "enabled": off}, today=date(2024, 2, 29)) == ()


def test_native_date_and_empty_numeric_defaults_match_frontmatter_text():
    today = date(2024, 2, 29)
    assert plan_recurring_occurrences(
        {**BASE, "anchor": today, "lookahead_days": "", "interval": None}, today=today
    ) == plan_recurring_occurrences({**BASE, "interval": 1, "lookahead_days": 7}, today=today)
