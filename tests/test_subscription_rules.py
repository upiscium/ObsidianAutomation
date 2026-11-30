from datetime import date

import pytest

from obsidian_automation.subscription_rules import (
    SubscriptionPlanError, normalize_subscription, parse_quote,
)


def raw(**extra):
    return {"type": "subscription", "id": "月額費", "name": "月額費", "enabled": True,
            "currency": "USD", "amount": "12.00",
            "start": "2024-01", "exchange_rate_mode": "manual",
            "exchange_rate_jpy_per_usd": "150.25", **extra}


def test_manual_usd_exact_inline_contract_and_rounding():
    sub = normalize_subscription(raw(), file_stem="x")
    line = sub.expense_line(due=date(2024, 1, 1), quote=None)
    assert line == ("- [date:: 2024-01-01] [expense:: 1803] [cat:: サブスク] "
                    "[memo:: 月額費] [subscription_key:: 月額費@2024-01] "
                    "[original_amount:: 12] [original_currency:: USD] "
                    "[exchange_rate_jpy_per_usd:: 150.25] "
                    "[exchange_rate_basis:: manual_estimate]")


@pytest.mark.parametrize(("amount", "expected"), [("1.00", 152), ("1.01", 153)])
def test_auto_quote_uses_decimal_ceil(amount, expected):
    sub = normalize_subscription(raw(amount=amount, exchange_rate_mode="auto"),
                                 file_stem="x")
    quote = parse_quote({"base": "USD", "quote": "JPY", "rate": 151.2,
                         "date": "2025-01-01"}, today=date(2025, 1, 1))
    assert f"[expense:: {expected}]" in sub.expense_line(
        due=date(2025, 1, 1), quote=quote)


def test_default_name_and_blank_invalid():
    assert normalize_subscription(raw(name=None), file_stem="file").name == "file"
    with pytest.raises(SubscriptionPlanError, match="invalid_name"):
        normalize_subscription(raw(name=""), file_stem="file")


def test_disabled_identity_only_and_enabled_string():
    sub = normalize_subscription({"type": "subscription", "id": "日本語",
                                  "enabled": False}, file_stem="x")
    assert sub.billing_date(date(2025, 1, 1)) is None
    with pytest.raises(SubscriptionPlanError, match="invalid_id"):
        normalize_subscription({"type": "subscription", "id": "bad@id",
                                "enabled": False}, file_stem="x")
    assert normalize_subscription(raw(enabled="true"), file_stem="x").enabled


@pytest.mark.parametrize(("cycle", "month", "expected"), [
    ("monthly", date(2024, 2, 1), date(2024, 2, 29)),
    ("yearly", date(2025, 2, 1), date(2025, 2, 28)),
    ("yearly", date(2024, 1, 1), None),
    ("interval", date(2024, 3, 1), None),
    ("interval", date(2024, 4, 1), date(2024, 4, 30)),
])
def test_billing_cycles(cycle, month, expected):
    extra = {"cycle": cycle, "billing_day": 31}
    if cycle == "yearly":
        extra["payment_month"] = 2
    if cycle == "interval":
        extra["interval_months"] = 3
    sub = normalize_subscription(raw(**extra), file_stem="x")
    assert sub.billing_date(month) == expected


@pytest.mark.parametrize(("quote_date", "today", "reason"), [
    ("2025-01-02", "2025-01-01", "future_fx_quote"),
    ("2024-12-24", "2025-01-01", "stale_fx_quote"),
])
def test_quote_date_bounds(quote_date, today, reason):
    with pytest.raises(SubscriptionPlanError, match=reason):
        parse_quote({"base": "USD", "quote": "JPY", "rate": 150,
                     "date": quote_date}, today=date.fromisoformat(today))


def test_quote_pair_and_rate_type():
    with pytest.raises(SubscriptionPlanError, match="invalid_fx_pair"):
        parse_quote({"base": "JPY", "quote": "USD", "rate": 150,
                     "date": "2025-01-01"}, today=date(2025, 1, 1))
    with pytest.raises(SubscriptionPlanError, match="invalid_fx_rate"):
        parse_quote({"base": "USD", "quote": "JPY", "rate": "150",
                     "date": "2025-01-01"}, today=date(2025, 1, 1))


@pytest.mark.parametrize("change", [
    {"currency": ""}, {"billing_day": None}, {"cycle": ""}, {"start": None},
    {"amount": "0.001"}, {"amount": "90071992547409.92"}, {"amount": True},
    {"exchange_rate_jpy_per_usd": 0}, {"exchange_rate_jpy_per_usd": "1e-24"},
    {"amount": "0.10000000000000001"}, {"currency": "JPY", "exchange_rate_mode": "auto"},
    {"name": "[subscription_key:: nested]"}, {"enabled": True, "id": "invalid]"},
])
def test_never_substitute_defaults_or_round_an_invalid_enabled_definition(change):
    with pytest.raises(SubscriptionPlanError):
        normalize_subscription(raw(**change), file_stem="ok")


def test_jpy_fraction_is_not_truncated_and_small_number_format_matches_core():
    sub = normalize_subscription(raw(currency="JPY", amount="0.0000001"), file_stem="ok")
    assert "[expense:: 1e-7]" in sub.expense_line(due=date(2024, 1, 1), quote=None)
