from datetime import date, datetime
from hashlib import sha1, sha256
import json
from pathlib import Path

import pytest

from obsidian_automation import periodic_notes as periodic


def templates():
    rows = json.loads((Path(__file__).parent / "fixtures/periodic_core_templates.json").read_text(encoding="utf-8"))
    return {role: "\n".join(lines).encode("utf-8") for role, lines in rows.items()}


def test_fixture_is_byte_exact_pinned_public_core_blobs():
    expected = {"daily": "4bfeaaead6075974e6d1f6c929339c11b80bfe2f",
                "monthly": "49ef10e52ef15dda59ff4689a0a71d6bcb08b856"}
    for role, raw in templates().items():
        assert sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest() == expected[role]


@pytest.mark.parametrize(("instant", "today", "month", "yesterday"), [
    ("2024-02-29T14:59:59Z", "2024/02/2024-02-29", "2024/2024-02", "2024/02/2024-02-28"),
    ("2024-02-29T15:00:00Z", "2024/03/2024-03-01", "2024/2024-03", "2024/02/2024-02-29"),
    ("2025-12-31T07:00:00-08:00", "2026/01/2026-01-01", "2026/2026-01", "2025/12/2025-12-31"),
])
def test_jst_current_month_and_bounded_b4_yesterday(instant, today, month, yesterday):
    clock = datetime.fromisoformat(instant)
    ordinary = periodic.periodic_targets(clock)
    with_b4 = periodic.periodic_targets(clock, b4_previous_day=True)
    assert ordinary == with_b4[:2]
    assert [t.note_path for t in with_b4] == [p + ".md" for p in (today, month, yesterday)]
    assert [t.role for t in with_b4] == ["daily", "monthly", "daily"]


def test_pinned_render_only_changes_the_core_date_expressions():
    source = templates()
    daily, monthly = periodic.periodic_targets(datetime.fromisoformat("2024-02-29T00:00:00+09:00"))
    for target in (daily, monthly):
        raw = source[target.role]

        def read(relative):
            assert relative == f"03-template/01-note/{target.role}-note-template.md"
            return raw

        plan = periodic.plan_periodic_note(target, observed_kind="absent", read_system_template=read)
        # Golden whole-note expectations, not just "contains the date".
        if target.role == "daily":
            expected = b"\n".join(
                b'  link: "[[01-MonthlyNote/2024/2024-02]]"' if line.startswith(b"  link: ") else line
                for line in raw.split(b"\n")
            )
        else:
            expected = b"\n".join(b'target_month: "2024-02"' if line.startswith(b"target_month:") else line
                                  for line in raw.split(b"\n"))
        assert plan.content == expected
        assert plan.preview() == {
            "action": "create_if_absent", "role": target.role, "relative_path": target.note_path,
            "content_sha256": sha256(expected).hexdigest(),
            "template_sha256": sha256(raw).hexdigest(), "template_revision": periodic.CORE_REVISION,
        }
        assert periodic.plan_periodic_note(target, observed_kind="absent", read_system_template=read) == plan
        assert "meta-bind" not in repr(plan)


def test_existing_note_never_reads_template_or_plans_a_rewrite():
    target = periodic.PeriodicTarget("daily", date(2024, 2, 29))
    no_read = lambda _: pytest.fail("no template required for existing or uncertain target")
    plan = periodic.plan_periodic_note(target, observed_kind="file", read_system_template=no_read)
    assert plan.action == "preserve" and plan.content is None and plan.preview()["content_sha256"] is None
    for ambiguous in ("directory", "forbidden", "unknown", "conflict", "absent?"):
        with pytest.raises(periodic.PeriodicNoteError, match="not_confirmed_absent"):
            periodic.plan_periodic_note(target, observed_kind=ambiguous, read_system_template=no_read)


def test_unknown_or_cross_kind_template_is_never_copied_or_evaluated():
    target = periodic.PeriodicTarget("daily", date(2024, 2, 29))
    originals = templates()
    for raw in (originals["monthly"], originals["daily"] + b"<%* tp.user.other() %>", b"X" * 65537):
        with pytest.raises(periodic.PeriodicNoteError):
            periodic.plan_periodic_note(target, observed_kind="absent", read_system_template=lambda _: raw)
    with pytest.raises(periodic.PeriodicNoteError):
        periodic.periodic_targets(datetime(2024, 2, 29))
    with pytest.raises(periodic.PeriodicNoteError):
        periodic.PeriodicTarget("monthly", date(2024, 2, 29))
