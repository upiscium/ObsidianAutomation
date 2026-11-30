from datetime import date
import json
from pathlib import Path

import pytest

from obsidian_automation.subscription_plans import plan_subscription_postings
from obsidian_automation.subscription_rules import SubscriptionPlanError

ROOT = "96-Global/00-subscription/"
DEF = {"type": "subscription", "id": "s1", "enabled": True, "amount": 120, "start": "2024-09"}
JAN = date(2025, 1, 15)
HEAD = "# 今月の支出".encode()


def note(month="2025-01", newline="\n"):
    return newline.join([
        "---", "type: monthly-review", f'target_month: "{month}"', "---",
        "# 今月の支出", "", "# 今月の収入", "",
    ]).encode()


def test_empty_automatic_batch_preserves_exact_bytes():
    original = note(newline="\r\n")
    plan = plan_subscription_postings({}, today=date(2025, 1, 31),
                                      monthly_content=original)
    assert plan.content == original
    assert plan.keys == ()


@pytest.mark.parametrize("content", [
    note().replace(b"monthly-review", b"daily-review"),
    note().replace(b'"2025-01"', b'"2025-01'),
    note().replace(b"monthly-review", b"monthly-review\ntype: daily-review"),
    note().replace(HEAD, b"```md\n" + HEAD + b"\n```"),
    note().replace(HEAD, HEAD + b"\n" + HEAD),
    note().replace(HEAD, HEAD + b"\n````\n```\n# Example\n````"),
    note().replace(HEAD, b"<!--\n" + HEAD + b"\n-->"),
    note().replace(HEAD, b"$$\n" + HEAD + b"\n$$"),
    note().replace(HEAD, HEAD + b"\nOther section\n===="),
    note().replace(HEAD, HEAD + b"\n```\nnot closed"),
    note().replace(HEAD, HEAD + b"\r"),
    note().replace(HEAD, HEAD + b"\r\nmixed"),
    note().replace(HEAD, HEAD + b"\n[subscription_key:: s1@2025-01"),
    note().replace(HEAD, HEAD + b"\n[subscription_key:: s1@2025-01]" * 2),
])
def test_refuses_mistyped_or_ambiguous_monthly(content):
    with pytest.raises(SubscriptionPlanError):
        plan_subscription_postings({ROOT + "service.md": DEF}, today=JAN,
                                   monthly_content=content)


def test_manual_month_is_explicit_and_must_match_note():
    with pytest.raises(SubscriptionPlanError):
        plan_subscription_postings({}, today=date(2025, 1, 1),
                                   monthly_content=note(), automatic=False)
    with pytest.raises(SubscriptionPlanError):
        plan_subscription_postings({}, today=date(2025, 1, 1),
                                   monthly_content=note(), automatic=False,
                                   target_month="2024-12")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_inserts_only_one_expense_block_in_rendered_core_monthly(newline):
    fixture = Path(__file__).parent / "fixtures/periodic_core_templates.json"
    actual = newline.join(json.loads(fixture.read_bytes())["monthly"]).replace("<% tp.file.title %>", "2025-01")
    actual = actual.replace("# 今月の支出", f"# 今月の支出{newline}personal  ")
    opts = dict(definitions={ROOT + "service.md": DEF}, today=JAN)
    plan = plan_subscription_postings(**opts, monthly_content=actual.encode())
    bullet = "- [date:: 2025-01-01] [expense:: 120] [cat:: サブスク] [memo:: service] [subscription_key:: s1@2025-01]"
    expected = actual.replace("personal  ", f"personal  {newline}{newline}{bullet}{newline}")
    assert (plan.path, plan.keys, plan.content) == ("01-MonthlyNote/2025/2025-01.md", ("s1@2025-01",), expected.encode())
    rerun = plan_subscription_postings(**opts, monthly_content=plan.content)
    assert rerun.content == plan.content and rerun.keys == ()


_BATCHES = json.loads((Path(__file__).parent / "fixtures/subscription_core_batches.json").read_bytes())["batches"]


@pytest.mark.parametrize("batch", _BATCHES, ids=[b["name"] for b in _BATCHES])
def test_pinned_contract_batches_and_restart_without_history(batch):
    opts = dict(definitions=batch["definitions"], today=date.fromisoformat(batch["today"]),
                automatic=batch["automatic"], quote=batch["quote"], target_month=batch["target_month"])
    expected = batch["expect"]
    original = batch["monthly_content"].encode()
    if "error" in expected:
        with pytest.raises(SubscriptionPlanError, match=f"^{expected['error']}$"):
            plan_subscription_postings(**opts, monthly_content=original)
        return
    plan = plan_subscription_postings(**opts, monthly_content=original)
    assert plan.keys == tuple(expected["keys"])
    if not plan.keys:
        assert plan.content == original
    # The only record of success is the supplied Monthly. Do not need or
    # reapply a fresh FX quote, even on a brand-new process.
    opts["quote"] = None
    rerun = plan_subscription_postings(**opts, monthly_content=plan.content)
    assert rerun.keys == () and rerun.content == plan.content


@pytest.mark.parametrize("definitions", [
    {"02-Task/Recurring/confused.md": DEF},
    {ROOT + "a.md": DEF, ROOT + "A.md": {**DEF, "id": "another"}},
    {ROOT + "a.md": DEF, 2: DEF},
    {ROOT + "a.md": DEF, ROOT + "b.md": {**DEF, "id": "invalid", "currency": "EUR", "start": "2099-01"}},
])
def test_ambiguous_or_invalid_batch_never_returns_a_partial_plan(definitions):
    with pytest.raises(SubscriptionPlanError):
        plan_subscription_postings(definitions, today=JAN, monthly_content=note())


def test_maximum_id_round_trips_as_a_full_monthly_key():
    ident = "例" * 256
    opts = dict(definitions={ROOT + "sample.md": {**DEF, "id": ident}}, today=JAN)
    plan = plan_subscription_postings(**opts, monthly_content=note())
    assert plan.keys == (f"{ident}@2025-01",)
    assert plan_subscription_postings(**opts, monthly_content=plan.content).keys == ()


@pytest.mark.parametrize("budget", ["_MAX_KEYS", "_MAX_BREAKS"])
def test_never_emit_a_monthly_that_exceeds_next_runs_bound(monkeypatch, budget):
    from obsidian_automation import subscription_plans as planner
    data = note().replace(HEAD, HEAD + b"\n- [subscription_key:: previous@2025-01]")
    monkeypatch.setattr(planner, budget, 1 if budget == "_MAX_KEYS" else data.count(b"\n"))
    with pytest.raises(SubscriptionPlanError):
        plan_subscription_postings({ROOT + "new.md": DEF}, today=JAN, monthly_content=data)
