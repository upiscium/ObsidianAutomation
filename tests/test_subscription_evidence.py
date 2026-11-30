from datetime import date
import hashlib

import pytest

from obsidian_automation.subscription_evidence import planned_entries, classify_entries
from obsidian_automation.subscription_plans import SubscriptionMonth, plan_subscription_postings
from obsidian_automation.subscription_rules import SubscriptionPlanError


def monthly():
    return '---\ntype: monthly-review\ntarget_month: "2025-01"\n---\n# 今月の支出\n\n# 今月の収入\n'.encode()


def test_readback_requires_exact_full_batch_and_permits_other_visible_text():
    month = SubscriptionMonth("2025-01")
    plan = plan_subscription_postings(
        {"96-Global/00-subscription/a.md": {
            "type": "subscription", "id": "a", "enabled": True,
            "amount": 120, "start": "2024-01",
        }},
        today=date(2025, 1, 15), monthly_content=monthly())
    entries = planned_entries(plan, month)
    assert classify_entries(plan.content, month, entries) == "matching"
    edited = plan.content.replace("# 今月の収入".encode(), "manual expense\n# 今月の収入".encode())
    assert classify_entries(edited, month, entries) == "matching"
    assert classify_entries(monthly(), month, entries) == "absent"


def test_readback_rejects_changed_or_hidden_witness():
    month = SubscriptionMonth("2025-01")
    line = b"- [date:: 2025-01-01] [expense:: 120] [cat:: \xe3\x82\xb5\xe3\x83\x96\xe3\x82\xb9\xe3\x82\xaf] [memo:: a] [subscription_key:: a@2025-01]"
    entries = ((hashlib.sha256(b"a@2025-01").hexdigest(),
                hashlib.sha256(line).hexdigest()),)
    note = monthly().replace("# 今月の収入".encode(), line + "\n# 今月の収入".encode())
    assert classify_entries(note, month, entries) == "matching"
    assert classify_entries(note.replace(b"expense:: 120", b"expense:: 121"), month, entries) == "conflict"
    with pytest.raises(SubscriptionPlanError):
        classify_entries(note.replace(line, b"<!--\n" + line), month, entries)


@pytest.mark.parametrize("prefix,suffix", [
    ("$$\n", "\n$$"), ("Another section\n====\n", ""), ("```md\n", "\n```"),
    ("<!--\n", "\n-->"), ("%%\n", "\n%%"), ("<pre>\n", "\n</pre>"),
    ("# Another section\n", ""),
])
def test_moving_an_exact_bullet_outside_visible_expenses_never_reconciles(prefix, suffix):
    month = SubscriptionMonth("2025-01")
    plan = plan_subscription_postings(
        {"96-Global/00-subscription/a.md": {"type": "subscription", "id": "a", "enabled": True,
                                            "amount": 100, "start": "2024-01"}},
        today=date(2025, 1, 15), monthly_content=monthly())
    entries = planned_entries(plan, month)
    line = next(x for x in plan.content.splitlines() if b"[subscription_key::" in x)
    moved = plan.content.replace(line, prefix.encode() + line + suffix.encode())
    try:
        observation = classify_entries(moved, month, entries)
    except SubscriptionPlanError:
        observation = "blocked"
    assert observation in ("blocked", "conflict")
