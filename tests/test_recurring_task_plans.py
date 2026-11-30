"""Synthetic Task v3 snapshots only: no clock, scheduler, filesystem writer or provider."""
from copy import deepcopy
from datetime import date, datetime
from hashlib import sha1
import json
from pathlib import Path

import pytest

from obsidian_automation.recurring_task_plans import plan_recurring_tasks
from obsidian_automation.recurring_occurrences import RecurringPlanError


FIXTURES = Path(__file__).parent / "fixtures"
TEMPLATE = (FIXTURES / "recurring_core_task_template.md").read_bytes()
BATCH = json.loads((FIXTURES / "recurring_task_batch.json").read_text(encoding="utf-8"))
TODAY = date.fromisoformat(BATCH["today"])
A = "02-Task/Recurring/Review/原本 名.md"
B = "02-Task/Recurring/Other.md"
BASE = BATCH["definitions"][A]


def plan(raw, *, template=TEMPLATE, today=TODAY):
    return plan_recurring_tasks(raw, today=today, task_template=template)


def test_snapshot_is_exact_pinned_template_blob():
    assert sha1(f"blob {len(TEMPLATE)}\0".encode() + TEMPLATE).hexdigest() == "d9803b7a161eb8a4b9ab5621e5267e89a823f83b"


def test_multi_definition_plan_is_stable_and_byte_exact():
    raw = deepcopy(BATCH["definitions"])
    result = plan(raw)
    assert plan(dict(reversed(raw.items()))) == result
    assert raw == BATCH["definitions"]
    first, second, month = result
    assert [t.path for t in result] == [
        "02-Task/2024/02/20240229-R-rct_leap-1.md", "02-Task/2024/03/20240302-R-rct_leap-1.md",
        "02-Task/2024/03/20240331-R-rct_month-end.md",
    ]
    assert first.source_path == A and first.uid == "rct_leap-1"
    assert (first.created, first.occurrence, first.start, first.due) == (
        TODAY, date(2024, 2, 29), date(2024, 2, 27), date(2024, 3, 1))
    assert (second.start, second.due) == (date(2024, 2, 29), date(2024, 3, 3))
    assert (month.created, month.start, month.due) == (TODAY, None, date(2024, 4, 1))
    expected_header = "\n".join((
        "---", "type: task", r'title: "支出 \"仮\" \\ $5"', 'source: "[[02-Task/Recurring/Review/原本 名|原本 名]]"',
        "created: 2024-02-28", "completed:", "start: 2024-02-27", "due: 2024-03-01",
        'workspace: "[[03-Workspace/研究|研究]]"', 'project: "[[10-Project/試行|試行]]"',
        "status: todo", "priority: medium", "triaged: true", "backlog: false", "depends_on: []", "---", "",
    ))
    expected_body = TEMPLATE.split(b"\n---\n", 1)[1].replace(b"__TITLE__", '支出 "仮" \\ $5'.encode())
    assert first.content == expected_header.encode() + expected_body
    assert b"start: \ndue: 2024-04-01\nworkspace: \nproject: \nstatus: todo\npriority: \n" in month.content
    assert "meta-bind" not in repr(first)


@pytest.mark.parametrize("other", [
    {}, {"uid": "rct_leap-1"}, {"enabled": False}, {"anchor": "2030-01-01"},
    {"uid": "rct_LEAP-1"},
])
def test_duplicates_recognized_even_if_no_destination_would_overlap(other):
    definitions = {A: BASE, B: {**BASE, **other}}
    for ordered in (definitions, dict(reversed(definitions.items()))):
        # Conflict takes precedence over template processing. No "first wins".
        with pytest.raises(RecurringPlanError, match="^duplicate_recurring_uid$"):
            plan(ordered, template=b"not a template")


def test_same_title_and_date_are_not_identity_and_disabled_uids_still_count():
    inactive = {**BASE, "enabled": False}
    with pytest.raises(RecurringPlanError, match="duplicate_recurring_uid"):
        plan({B: inactive, A: inactive})
    same_day = {**BASE, "anchor": TODAY, "lookahead_days": 0}
    tasks = plan({B: {**same_day, "uid": "rct_other"}, A: same_day})
    assert [task.uid for task in tasks] == ["rct_leap-1", "rct_other"]
    assert tasks[0].occurrence == tasks[1].occurrence == TODAY
    assert tasks[0].path != tasks[1].path


@pytest.mark.parametrize("path", [
    "/02-Task/Recurring/F.md", "02-Task/RecurringX/F.md", "02-Task/Recurring/../F.md",
    "02-Task/Recurring//F.md", "02-Task/Recurring/F.txt", "02-Task/Recurring/.md",
    "02-Task/Recurring/F|other.md", "02-Task/Recurring/F#heading.md", "02-Task/Recurring/F\\G.md",
    "02-Task/Recurring/F]]\nmore.md", "02-Task/Recurring/F\ud800.md",
])
def test_definition_must_have_an_unambiguous_logical_source(path):
    with pytest.raises(RecurringPlanError, match="invalid_definition_path"):
        plan({path: BASE})


def test_ambiguous_definition_paths_are_not_distinct_sources():
    with pytest.raises(RecurringPlanError, match="ambiguous_definition_path"):
        plan({B: BASE, B.replace("Other", "other"): {**BASE, "uid": "rct_different"}})


def test_offsets_are_from_occurrence_not_created_and_start_cannot_exceed_due():
    day = date(2025, 12, 30)
    raw = {**BASE, "frequency": "daily", "anchor": "2026-01-01", "lookahead_days": 2,
           "start_offset_days": -1, "due_offset_days": -1}
    task, = plan({B: raw}, today=day)
    assert task.created == day and task.start == task.due == date(2025, 12, 31)
    with pytest.raises(RecurringPlanError, match="start_after_due"):
        plan({B: {**raw, "start_offset_days": 0}}, today=day)
    task, = plan({B: {**raw, "start_offset_days": 0, "due_offset_days": None}}, today=day)
    assert task.start == task.due == task.occurrence == date(2026, 1, 1)


@pytest.mark.parametrize("template", [b"", TEMPLATE + b"\n", TEMPLATE.replace(b"__TITLE__", b"other")])
def test_unreviewed_template_never_yields_planned_bytes(template):
    with pytest.raises(RecurringPlanError, match="task_template_revision_mismatch"):
        plan({A: BASE}, template=template)


def test_disabled_and_outside_window_do_not_need_a_template():
    assert plan({A: {**BASE, "enabled": False}, B: {**BASE, "uid": "rct_future", "anchor": "2030-01-01"}},
                template=b"") == ()


def test_unsupported_input_fails_entire_batch():
    for invalid in ({"uid": "rct_../outside"}, {"workspace": ["not", "a scalar"]}, {"project": False},
                    {"uid": "rct_" + "s" * 250}, {"title": "\udc00"}):
        with pytest.raises(RecurringPlanError):
            plan({A: BASE, B: {**BASE, "uid": "rct_invalid", **invalid}})
    with pytest.raises(RecurringPlanError, match="invalid_today"):
        plan({}, today=datetime(2026, 1, 1))
    with pytest.raises(RecurringPlanError, match="unsupported_task_date"):
        plan({A: {**BASE, "anchor": "9999-12-31", "lookahead_days": 0}}, today=date.max)


def test_batch_limits_refuse_rather_than_truncate():
    def definitions(n):
        return {f"02-Task/Recurring/{i}.md": {**BASE, "uid": f"rct_{i}", "interval": 1, "lookahead_days": 90}
                for i in range(n)}
    with pytest.raises(RecurringPlanError, match="invalid_recurring_batch"):
        plan(definitions(513))
    with pytest.raises(RecurringPlanError, match="recurring_plan_too_large"):
        plan(definitions(24))
    # The pinned JS substitution $' repeats the fixed part after __TITLE__.
    # Count actual rendered bytes, not just the source title length.
    with pytest.raises(RecurringPlanError, match="recurring_plan_too_large"):
        plan({A: {**BASE, "title": "$'" * 1500, "interval": 1, "lookahead_days": 90}})
