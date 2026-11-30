from __future__ import annotations

from pathlib import Path

import pytest

from obsidian_automation import managed_promotion_deployment, promotion_deployment
from obsidian_automation.managed_promotion_transport import execute_managed_promotion


def test_production_console_entrypoint_uses_managed_deployment_wrapper() -> None:
    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    assert (
        'obsidian-core-promotion-run = "obsidian_automation.managed_promotion_deployment:main"'
        in pyproject
    )
    assert (
        'obsidian-core-promotion-transport = "obsidian_automation.core_promotion_transport:main"'
        in pyproject
    )


@pytest.mark.parametrize("fails", [False, True])
def test_managed_wrapper_does_not_replace_another_invocations_executor(monkeypatch, fails) -> None:
    original = promotion_deployment.execute_promotion
    observed = []
    def probe(**kw):
        observed.append(kw["_executor"])
        assert promotion_deployment.execute_promotion is original  # even while a managed call is active
        if fails:
            raise promotion_deployment.PromotionDeploymentError("fixture")
        return promotion_deployment.PromotionCycleResult("promoted","a"*40,"b"*40,None,None,None,None)
    monkeypatch.setattr(promotion_deployment, "run_promotion_cycle", probe)
    if fails:
        with pytest.raises(promotion_deployment.PromotionDeploymentError):
            managed_promotion_deployment.run_promotion_cycle()
    else:
        assert managed_promotion_deployment.run_promotion_cycle().result == "promoted"
    assert observed == [execute_managed_promotion]
    assert promotion_deployment.execute_promotion is original
