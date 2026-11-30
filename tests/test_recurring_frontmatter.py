import pytest

from obsidian_automation.recurring_frontmatter import (
    RecurringFrontmatterError,
    read_task_frontmatter,
)


def test_core_emitted_definition_and_task_values():
    data = b'''---
type: recurring-task
uid: rct_abc-123
title: "Weekly review"
enabled: true
weekdays: [1, 3, 5]
depends_on: []
created: 2026-02-01
---
'''
    result = read_task_frontmatter(data)
    assert result["type"] == "recurring-task" and result["uid"] == "rct_abc-123"
    assert result["weekdays"] == [1, 3, 5]
    assert result["created"].isoformat() == "2026-02-01"


def test_human_edited_task_type_and_block_list():
    result = read_task_frontmatter(b"---\ntype: task\nweekdays:\n  - monday\n  - friday\n---\n")
    assert result == {"type": "task", "weekdays": ["monday", "friday"]}


@pytest.mark.parametrize("data", [
    b"---\ntype: recurring\n",
    b"---\ntype: recurring\ntype: task\n---\n",
    b"---\ntype: [recurring\n---\n",
    b"---\nitems:\n  nested: value\n---\n",
    b"---\nvalue: &anchor thing\n---\n",
])
def test_malformed_or_unsupported_header_fails(data):
    with pytest.raises(RecurringFrontmatterError, match="^invalid_frontmatter$"):
        read_task_frontmatter(data)


def test_ambiguous_yaml_boolean_fails_but_non_definition_is_empty():
    assert read_task_frontmatter(b"# ordinary note\n---\n") == {}
    with pytest.raises(RecurringFrontmatterError):
        read_task_frontmatter(b"---\nenabled: yes\n---\n")


@pytest.mark.parametrize("token", ["1.5", "1e3", ".NaN", "-.inf", "01", "0x0A", "1_000", "+2",
                                   '"\\ud800"', "[1,,2]", "[1,]", "\u00a0task"])
def test_never_coerce_ambiguous_or_invalid_values_to_title_strings(token):
    with pytest.raises(RecurringFrontmatterError):
        read_task_frontmatter(f"---\ntitle: {token}\n---\n".encode())


def test_inline_comments_do_not_change_quoted_content_or_sequence_members():
    data = b'''---\r\ntype: task # edited\r\ntitle: "1.5" # literal\r\nitems: ['x, y', 'can''t # stop', "#"] # ok\r\n---'''
    assert read_task_frontmatter(data) == {"type": "task", "title": "1.5", "items": ["x, y", "can't # stop", "#"]}
