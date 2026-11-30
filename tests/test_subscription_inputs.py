from datetime import date

import pytest

from obsidian_automation.recurring_frontmatter import (
    RecurringFrontmatterError,
    read_subscription_frontmatter,
    read_task_frontmatter,
)
from obsidian_automation.subscription_plans import (
    MAX_MONTHLY_BYTES,
    REGISTRY_ROOT,
    SubscriptionMonth,
    plan_subscription_postings,
)
from obsidian_automation.subscription_rules import SubscriptionPlanError


def fm(value: str) -> bytes:
    return f"---\ntype: subscription\namount: {value}\n---\n".encode()


@pytest.mark.parametrize(("value", "expected"), [
    ("12.50", "12.50"), ("1.2e-3", "1.2e-3"), ("1e3", "1e3"), ("0", 0),
    ('"12.50"', "12.50"), ("'12.50'", "12.50"),
])
def test_subscription_amount_decimal_is_exact_or_existing_scalar(value, expected):
    assert read_subscription_frontmatter(fm(value))["amount"] == expected


@pytest.mark.parametrize("value", [
    "12.", ".5", "+1.0", "01.5", "1_000.0", "0x10", "1.2.3",
    "1e999999999999999999999999999999999999999999999999999999999999999999",
    "[12.50]", "{value: 12.50}", "12.50 trailing",
])
def test_subscription_amount_rejects_ambiguous_or_unsupported_numbers(value):
    with pytest.raises(RecurringFrontmatterError):
        read_subscription_frontmatter(fm(value))


def test_decimal_exception_is_limited_to_subscription_money_keys_and_task_reader():
    body = b"---\ntype: subscription\namount: 12.50\ntitle: 12.50\n---\n"
    with pytest.raises(RecurringFrontmatterError):
        read_subscription_frontmatter(body)
    with pytest.raises(RecurringFrontmatterError):
        read_task_frontmatter(fm("12.50"))
    assert read_task_frontmatter(fm('"12.50"'))["amount"] == "12.50"


def test_exchange_rate_decimal_is_exact():
    assert read_subscription_frontmatter(
        b"---\ntype: subscription\nexchange_rate_jpy_per_usd: 1.2e-3\n---\n"
    )["exchange_rate_jpy_per_usd"] == "1.2e-3"


@pytest.mark.parametrize("label", ["0099-12", "10000-01", "2025-00", "2025-13",
                                    "２０２５-01", "2025-1", "2025-01\n"])
def test_month_rejects_noncanonical_labels(label):
    with pytest.raises(SubscriptionPlanError, match="^invalid_target_month$"):
        SubscriptionMonth(label)


def test_month_selection_and_path_contract():
    month = SubscriptionMonth.select(today=date(2025, 2, 1), target_month="2025-01",
                                     automatic=False)
    assert month.label == "2025-01"
    assert month.path == "01-MonthlyNote/2025/2025-01.md"
    assert REGISTRY_ROOT == "96-Global/00-subscription"
    assert MAX_MONTHLY_BYTES == 2 * 1024 * 1024
    with pytest.raises(SubscriptionPlanError, match="^automatic_month_mismatch$"):
        SubscriptionMonth.select(today=date(2025, 2, 1), target_month="2025-01")


def test_month_model_is_used_by_planner_without_changing_canonical_output():
    content = (
        "---\ntype: monthly-review\ntarget_month: \"2025-01\"\n---\n"
        "# 今月の支出\n\n# 今月の収入\n"
    ).encode()
    definitions = {f"{REGISTRY_ROOT}/service.md": {
        "type": "subscription", "id": "s1", "enabled": True,
        "amount": 120, "start": "2024-09",
    }}
    plan = plan_subscription_postings(definitions, today=date(2025, 1, 15),
                                      monthly_content=content)
    assert plan.path == SubscriptionMonth("2025-01").path
    assert plan.content == (
        "---\ntype: monthly-review\ntarget_month: \"2025-01\"\n---\n"
        "# 今月の支出\n\n"
        "- [date:: 2025-01-01] [expense:: 120] [cat:: サブスク] "
        "[memo:: service] [subscription_key:: s1@2025-01]\n\n\n"
        "# 今月の収入\n"
    ).encode()
