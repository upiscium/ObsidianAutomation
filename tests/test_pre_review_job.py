from __future__ import annotations

import json
import multiprocessing
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from obsidian_automation.artifact_lifecycle import ArtifactLifecycleError
from obsidian_automation.context_bundle import ContextBundle, store_context_bundle
from obsidian_automation.evaluator_contract import (
    EVALUATOR_PROMPT_TEMPLATE_V3_SHA256,
    EVALUATOR_PROMPT_TEMPLATE_V3_VERSION,
    EVALUATOR_PROMPT_TEMPLATE_V4_SHA256,
    EVALUATOR_PROMPT_TEMPLATE_V4_VERSION,
    EVALUATOR_PROMPT_TEMPLATE_V5_SHA256,
    EVALUATOR_PROMPT_TEMPLATE_V5_VERSION,
    EVALUATOR_PROMPT_TEMPLATE_V6_SHA256,
    EVALUATOR_PROMPT_TEMPLATE_V6_VERSION,
    EVALUATOR_PROMPT_TEMPLATE_V7_SHA256,
    EVALUATOR_PROMPT_TEMPLATE_V7_VERSION,
    EVALUATOR_PROMPT_TEMPLATE_V8_SHA256,
    EVALUATOR_PROMPT_TEMPLATE_V8_VERSION,
    EVALUATOR_PROMPT_TEMPLATE_V9_SHA256,
    EVALUATOR_PROMPT_TEMPLATE_V9_VERSION,
    EVALUATOR_PROMPT_TEMPLATE_VERSION,
    prompt_template_sha256 as evaluator_prompt_template_sha256,
)
from obsidian_automation.openai_evaluator import (
    ADAPTER_VERSION as OPENAI_EVALUATOR_ADAPTER_VERSION,
    LEGACY_ADAPTER_VERSION as LEGACY_OPENAI_EVALUATOR_ADAPTER_VERSION,
    LEGACY_EVALUATION_STRATEGY as LEGACY_OPENAI_EVALUATION_STRATEGY,
    PREVIOUS_ADAPTER_VERSION as PREVIOUS_OPENAI_EVALUATOR_ADAPTER_VERSION,
    PREVIOUS_EVALUATION_STRATEGY as PREVIOUS_OPENAI_EVALUATION_STRATEGY,
    V5_ADAPTER_VERSION as V5_OPENAI_EVALUATOR_ADAPTER_VERSION,
    V7_ADAPTER_VERSION as V7_OPENAI_EVALUATOR_ADAPTER_VERSION,
    V7_EVALUATION_STRATEGY as V7_OPENAI_EVALUATION_STRATEGY,
    EVALUATION_STRATEGY,
)
from obsidian_automation.ollama_evaluator import (
    ADAPTER_VERSION as OLLAMA_EVALUATOR_ADAPTER_VERSION,
    LEGACY_ADAPTER_VERSION as LEGACY_OLLAMA_EVALUATOR_ADAPTER_VERSION,
    LEGACY_EVALUATION_STRATEGY as LEGACY_OLLAMA_EVALUATION_STRATEGY,
    PREVIOUS_ADAPTER_VERSION as PREVIOUS_OLLAMA_EVALUATOR_ADAPTER_VERSION,
    PREVIOUS_EVALUATION_STRATEGY as PREVIOUS_OLLAMA_EVALUATION_STRATEGY,
    V5_ADAPTER_VERSION as V5_OLLAMA_EVALUATOR_ADAPTER_VERSION,
    V7_ADAPTER_VERSION as V7_OLLAMA_EVALUATOR_ADAPTER_VERSION,
    V7_EVALUATION_STRATEGY as V7_OLLAMA_EVALUATION_STRATEGY,
)
from obsidian_automation.ollama_generator import ADAPTER_VERSION as OLLAMA_GENERATOR_ADAPTER_VERSION
from obsidian_automation.generator_contract import (
    PROMPT_TEMPLATE_VERSION,
    prompt_template_sha256,
)
from obsidian_automation.pre_review_job import (
    PreReviewJobError,
    attempt_history,
    claim_next_attempt,
    complete_attempt,
    job_status,
    main as pre_review_job_main,
    parse_recipe,
    regenerate_job,
    retire_historical_runtime_generation,
    retry_generation,
    stage_output,
    start_attempt,
    submit_job,
    supersede_unstarted_generation,
)


REV = "a" * 40
PROMPT_SHA = prompt_template_sha256()
EVALUATOR_PROMPT_SHA = evaluator_prompt_template_sha256()


def _state(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "state"
    root.mkdir()
    (root / "05-Context").mkdir()
    bundle = ContextBundle(
        query="Build one Knowledge note",
        created_at="2026-09-19T00:00:00Z",
        sources=(),
    )
    context_sha, _ = store_context_bundle(root, bundle)
    return root, context_sha


def _recipe(
    *,
    generator_model: str = "gemma3:12b",
    evaluator_prompt_version: str = EVALUATOR_PROMPT_TEMPLATE_VERSION,
    evaluator_prompt_sha: str = EVALUATOR_PROMPT_SHA,
) -> dict[str, object]:
    component = {
        "implementation_revision": REV,
        "prompt_template_version": PROMPT_TEMPLATE_VERSION,
        "prompt_template_sha256": PROMPT_SHA,
        "provider": "openai-compatible",
        "model_identifier": generator_model,
        "model_revision": f"identifier:{generator_model}",
        "model_config": {
            "adapter_version": "openai-chat-completions-json-schema-v1",
            "identity_binding": "identifier-only",
            "options": {"temperature": 0},
        },
    }
    legacy_evaluator = evaluator_prompt_version in {
        EVALUATOR_PROMPT_TEMPLATE_V3_VERSION,
        EVALUATOR_PROMPT_TEMPLATE_V4_VERSION,
    }
    v5_evaluator = evaluator_prompt_version == EVALUATOR_PROMPT_TEMPLATE_V5_VERSION
    v6_evaluator = evaluator_prompt_version == EVALUATOR_PROMPT_TEMPLATE_V6_VERSION
    v7_evaluator = evaluator_prompt_version == EVALUATOR_PROMPT_TEMPLATE_V7_VERSION
    v8_evaluator = evaluator_prompt_version == EVALUATOR_PROMPT_TEMPLATE_V8_VERSION
    evaluator_adapter = (
        LEGACY_OPENAI_EVALUATOR_ADAPTER_VERSION
        if legacy_evaluator
        else (
            V5_OPENAI_EVALUATOR_ADAPTER_VERSION
            if v5_evaluator
            else (
                PREVIOUS_OPENAI_EVALUATOR_ADAPTER_VERSION
                if v6_evaluator
                else (
                    V7_OPENAI_EVALUATOR_ADAPTER_VERSION
                    if v7_evaluator
                    else OPENAI_EVALUATOR_ADAPTER_VERSION
                )
            )
        )
    )
    evaluator_strategy = (
        LEGACY_OPENAI_EVALUATION_STRATEGY
        if legacy_evaluator
        else (
            PREVIOUS_OPENAI_EVALUATION_STRATEGY
            if v5_evaluator or v6_evaluator
            else (
                V7_OPENAI_EVALUATION_STRATEGY
                if v7_evaluator
                else EVALUATION_STRATEGY
            )
        )
    )
    evaluator = {
        **component,
        "prompt_template_version": evaluator_prompt_version,
        "prompt_template_sha256": evaluator_prompt_sha,
        "model_identifier": "gemma3:12b-eval",
        "model_revision": "identifier:gemma3:12b-eval",
        "model_config": {
            "adapter_version": evaluator_adapter,
            "identity_binding": "identifier-only",
            "strategy": evaluator_strategy,
            "options": {"temperature": 0},
        },
    }
    return {
        "record_version": 1,
        "pipeline": "knowledge-pre-review-v0",
        "generator": component,
        "validator": {"policy": "knowledge-note-v0"},
        "evaluation_context": {
            "selection_policy": "bm25-topk-recall-v0",
            "top_k": 5,
        },
        "evaluator": evaluator,
    }


def _parsed_recipe(**kwargs):
    return parse_recipe(
        (json.dumps(_recipe(**kwargs), separators=(",", ":")) + "\n").encode()
    )


def _stage_output(stage: str) -> dict[str, object]:
    generation = {
        "proposal_sha256": "1" * 64,
        "generation_sha256": "2" * 64,
    }
    validation = {
        **generation,
        "mutation_sha256": "3" * 64,
        "request_sha256": "4" * 64,
    }
    evaluation_context = {
        **validation,
        "index_sha256": "5" * 64,
        "evaluation_context_sha256": "6" * 64,
    }
    evaluation = {
        **evaluation_context,
        "evaluation_sha256": "7" * 64,
        "recommendation": "manual_review",
    }
    return {
        "generation": generation,
        "validation": validation,
        "evaluation_context": evaluation_context,
        "evaluation": evaluation,
    }[stage]


def test_recipe_is_bounded_and_excludes_execution_configuration() -> None:
    value = _recipe()
    parsed = _parsed_recipe()
    assert parsed.generator.provider == "openai-compatible"
    assert parsed.validator_policy == "knowledge-note-v0"
    assert parsed.evaluation_context_top_k == 5

    value["command"] = ["sh", "-c", "danger"]
    with pytest.raises(PreReviewJobError, match="properties do not match contract"):
        parse_recipe((json.dumps(value) + "\n").encode())

    value = _recipe()
    value["generator"]["endpoint"] = "https://private.example"
    with pytest.raises(PreReviewJobError, match="generator properties"):
        parse_recipe((json.dumps(value) + "\n").encode())


def test_recipe_rejects_unknown_provider_and_unbounded_top_k() -> None:
    value = _recipe()
    value["generator"]["provider"] = "shell"
    with pytest.raises(PreReviewJobError, match="provider must be openai-compatible"):
        parse_recipe((json.dumps(value) + "\n").encode())

    value = _recipe()
    value["generator"]["model_config"]["endpoint"] = "https://private.example"
    with pytest.raises(PreReviewJobError, match="model_config properties"):
        parse_recipe((json.dumps(value) + "\n").encode())

    value = _recipe()
    value["generator"]["model_config"]["identity_binding"] = "claimed-immutable"
    with pytest.raises(PreReviewJobError, match="identity_binding"):
        parse_recipe((json.dumps(value) + "\n").encode())

    value = _recipe()
    value["generator"]["model_revision"] = "sha256:" + "c" * 64
    with pytest.raises(PreReviewJobError, match="identifier-only binding"):
        parse_recipe((json.dumps(value) + "\n").encode())

    value = _recipe()
    value["evaluation_context"]["top_k"] = 1000
    with pytest.raises(PreReviewJobError, match="top_k"):
        parse_recipe((json.dumps(value) + "\n").encode())


def test_recipe_accepts_native_ollama_digest_binding_and_role_thinking() -> None:
    value = _recipe()
    digest = "d" * 64
    value["generator"] = {
        "implementation_revision": REV,
        "prompt_template_version": PROMPT_TEMPLATE_VERSION,
        "prompt_template_sha256": PROMPT_SHA,
        "provider": "ollama",
        "model_identifier": "gemma4:12b",
        "model_revision": digest,
        "model_config": {
            "adapter_version": OLLAMA_GENERATOR_ADAPTER_VERSION,
            "think": False,
            "options": {"temperature": 0},
        },
    }

    value["evaluator"] = {
        "implementation_revision": REV,
        "prompt_template_version": EVALUATOR_PROMPT_TEMPLATE_V3_VERSION,
        "prompt_template_sha256": EVALUATOR_PROMPT_TEMPLATE_V3_SHA256,
        "provider": "ollama",
        "model_identifier": "gemma4:12b",
        "model_revision": digest,
        "model_config": {
            "adapter_version": LEGACY_OLLAMA_EVALUATOR_ADAPTER_VERSION,
            "think": "low",
            "strategy": LEGACY_OLLAMA_EVALUATION_STRATEGY,
            "options": {"temperature": 0},
        },
    }

    parsed = parse_recipe((json.dumps(value, separators=(",", ":")) + "\n").encode())
    assert parsed.generator.provider == "ollama"
    assert parsed.generator.model_revision == digest
    assert parsed.generator.model_config["think"] is False
    assert parsed.evaluator.provider == "ollama"
    assert parsed.evaluator.model_revision == digest
    assert parsed.evaluator.model_config["think"] == "low"

    value["evaluator"]["model_config"]["think"] = "high"
    with pytest.raises(PreReviewJobError, match="model_config.think"):
        parse_recipe((json.dumps(value) + "\n").encode())


@pytest.mark.parametrize(
    ("prompt_version", "prompt_sha"),
    [
        (EVALUATOR_PROMPT_TEMPLATE_V3_VERSION, EVALUATOR_PROMPT_TEMPLATE_V3_SHA256),
        (EVALUATOR_PROMPT_TEMPLATE_V4_VERSION, EVALUATOR_PROMPT_TEMPLATE_V4_SHA256),
        (EVALUATOR_PROMPT_TEMPLATE_V5_VERSION, EVALUATOR_PROMPT_TEMPLATE_V5_SHA256),
        (EVALUATOR_PROMPT_TEMPLATE_V6_VERSION, EVALUATOR_PROMPT_TEMPLATE_V6_SHA256),
        (EVALUATOR_PROMPT_TEMPLATE_V7_VERSION, EVALUATOR_PROMPT_TEMPLATE_V7_SHA256),
        (EVALUATOR_PROMPT_TEMPLATE_V8_VERSION, EVALUATOR_PROMPT_TEMPLATE_V8_SHA256),
        (EVALUATOR_PROMPT_TEMPLATE_V9_VERSION, EVALUATOR_PROMPT_TEMPLATE_V9_SHA256),
        (EVALUATOR_PROMPT_TEMPLATE_VERSION, EVALUATOR_PROMPT_SHA),
    ],
)
def test_recipe_accepts_exact_historical_and_current_evaluator_prompt_pairs(
    prompt_version: str,
    prompt_sha: str,
) -> None:
    value = _recipe(
        evaluator_prompt_version=prompt_version,
        evaluator_prompt_sha=prompt_sha,
    )

    parsed = parse_recipe((json.dumps(value, separators=(",", ":")) + "\n").encode())

    assert parsed.evaluator.prompt_template_version == prompt_version
    assert parsed.evaluator.prompt_template_sha256 == prompt_sha


@pytest.mark.parametrize(
    ("prompt_version", "prompt_sha"),
    [
        (EVALUATOR_PROMPT_TEMPLATE_V3_VERSION, EVALUATOR_PROMPT_SHA),
        (EVALUATOR_PROMPT_TEMPLATE_V4_VERSION, EVALUATOR_PROMPT_TEMPLATE_V3_SHA256),
        (EVALUATOR_PROMPT_TEMPLATE_V5_VERSION, EVALUATOR_PROMPT_TEMPLATE_V4_SHA256),
        (EVALUATOR_PROMPT_TEMPLATE_V6_VERSION, EVALUATOR_PROMPT_TEMPLATE_V5_SHA256),
        (EVALUATOR_PROMPT_TEMPLATE_VERSION, EVALUATOR_PROMPT_TEMPLATE_V6_SHA256),
        (EVALUATOR_PROMPT_TEMPLATE_VERSION, "0" * 64),
    ],
)
def test_recipe_rejects_crossed_or_arbitrary_evaluator_prompt_pairs(
    prompt_version: str,
    prompt_sha: str,
) -> None:
    value = _recipe(
        evaluator_prompt_version=prompt_version,
        evaluator_prompt_sha=prompt_sha,
    )

    with pytest.raises(PreReviewJobError, match="prompt_template_sha256"):
        parse_recipe((json.dumps(value, separators=(",", ":")) + "\n").encode())


def test_submit_is_idempotent_for_same_context_and_recipe(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    recipe = _parsed_recipe()

    first = submit_job(root, context_sha256=context_sha, recipe=recipe)
    second = submit_job(root, context_sha256=context_sha, recipe=recipe)

    assert first["created"] is True
    assert second["created"] is False
    assert first["job_id"] == second["job_id"]
    assert first["generation_id"] == second["generation_id"]
    assert first["context_sha256"] == context_sha
    assert first["recipe_sha256"] == second["recipe_sha256"]
    assert Path(first["recipe_path"]).is_file()

    status = job_status(root, str(first["job_id"]))
    assert status["authority"] == "orchestration_metadata_only"
    assert status["generation_count"] == 1
    assert status["current_generation"]["state"] == "queued"


def test_recipe_change_creates_distinct_job(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    first = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    second = submit_job(
        root,
        context_sha256=context_sha,
        recipe=_parsed_recipe(generator_model="qwen3:14b"),
    )
    assert first["job_id"] != second["job_id"]
    assert first["generation_id"] != second["generation_id"]


def test_supersede_only_allows_unstarted_current_generation(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])

    result = supersede_unstarted_generation(
        root,
        generation,
        reason_code="planner_revision_replaced",
    )
    assert result["state"] == "superseded"
    assert result["reused"] is False
    assert job_status(root, str(submitted["job_id"]))["current_generation"]["state"] == "superseded"

    replay = supersede_unstarted_generation(
        root,
        generation,
        reason_code="planner_revision_replaced",
    )
    assert replay["state"] == "superseded"
    assert replay["reused"] is True

    other = submit_job(
        root,
        context_sha256=context_sha,
        recipe=_parsed_recipe(generator_model="qwen3:14b"),
    )
    started = start_attempt(root, str(other["generation_id"]), "generation")
    assert started["status"] == "running"
    with pytest.raises(PreReviewJobError, match="only queued or Generation-stage retryable"):
        supersede_unstarted_generation(
            root,
            str(other["generation_id"]),
            reason_code="planner_revision_replaced",
        )


def test_supersede_allows_generation_retryable_failure_without_selected_output(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])

    for index in range(2):
        attempt = start_attempt(root, generation, "generation")
        complete_attempt(
            root,
            str(attempt["attempt_id"]),
            outcome="retryable_failure",
            reason_code="provider_timeout",
        )
        if index == 0:
            retry_generation(root, generation)

    result = supersede_unstarted_generation(
        root,
        generation,
        reason_code="planner_recipe_replaced",
    )
    assert result["state"] == "superseded"
    assert result["reused"] is False
    assert job_status(root, str(submitted["job_id"]))["current_generation"]["state"] == "superseded"


def _advance_to_evaluation(root: Path, generation: str) -> None:
    for stage in ("generation", "validation", "evaluation_context"):
        attempt = start_attempt(root, generation, stage)
        complete_attempt(
            root,
            str(attempt["attempt_id"]),
            outcome="succeeded",
            output=_stage_output(stage),
        )


def _exhaust_evaluator(root: Path, generation: str) -> None:
    for attempt_index in range(1, 4):
        work = claim_next_attempt(
            root,
            "evaluation",
            max_attempts=3,
            recover_running=True,
        )
        assert work is not None
        assert work.generation_id == generation
        assert work.attempt_index == attempt_index
        complete_attempt(
            root,
            work.attempt_id,
            outcome="retryable_failure",
            reason_code="evaluator_provider_or_output_error",
        )
    assert claim_next_attempt(
        root,
        "evaluation",
        max_attempts=3,
        recover_running=True,
    ) is None
    assert job_status(root, _job_id_from_db(root))["current_generation"]["state"] == "retry_exhausted"


def test_retire_historical_blocked_runtime_mismatch_preserves_evidence(
    tmp_path: Path,
) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])
    _advance_to_evaluation(root, generation)

    attempt = start_attempt(root, generation, "evaluation")
    complete_attempt(
        root,
        str(attempt["attempt_id"]),
        outcome="blocked",
        reason_code="evaluator_recipe_runtime_mismatch",
    )

    db = root / "02-Orchestration" / "pre-review-jobs.sqlite3"
    conn = sqlite3.connect(db)
    try:
        before_attempts = conn.execute(
            "SELECT COUNT(*) FROM attempts WHERE generation_id = ?",
            (generation,),
        ).fetchone()[0]
        before_outputs = conn.execute(
            "SELECT COUNT(*) FROM stage_outputs WHERE generation_id = ?",
            (generation,),
        ).fetchone()[0]
    finally:
        conn.close()

    result = retire_historical_runtime_generation(
        root,
        generation,
        deployed_revision="b" * 40,
    )

    assert result["previous_state"] == "blocked"
    assert result["state"] == "superseded"
    assert result["stage"] == "evaluation"
    assert result["recipe_implementation_revision"] == REV
    assert result["deployed_revision"] == "b" * 40
    assert result["reused"] is False
    assert job_status(root, str(submitted["job_id"]))["current_generation"]["state"] == "superseded"

    conn = sqlite3.connect(db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM attempts WHERE generation_id = ?",
            (generation,),
        ).fetchone()[0] == before_attempts
        assert conn.execute(
            "SELECT COUNT(*) FROM stage_outputs WHERE generation_id = ?",
            (generation,),
        ).fetchone()[0] == before_outputs
        audit = conn.execute(
            "SELECT reason_code FROM supersessions WHERE generation_id = ?",
            (generation,),
        ).fetchone()
        assert audit == ("operator_historical_runtime_retire",)
    finally:
        conn.close()

    replay = retire_historical_runtime_generation(
        root,
        generation,
        deployed_revision="b" * 40,
    )
    assert replay["state"] == "superseded"
    assert replay["reused"] is True


def test_retire_historical_runtime_cli_uses_exact_generation_and_revision(
    tmp_path: Path,
    capsys,
) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])
    _advance_to_evaluation(root, generation)

    attempt = start_attempt(root, generation, "evaluation")
    complete_attempt(
        root,
        str(attempt["attempt_id"]),
        outcome="blocked",
        reason_code="evaluator_recipe_runtime_mismatch",
    )

    rc = pre_review_job_main(
        [
            "retire-historical-runtime",
            "--ai-root",
            str(root),
            "--generation-id",
            generation,
            "--deployed-revision",
            "b" * 40,
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["generation_id"] == generation
    assert payload["state"] == "superseded"
    assert payload["stage"] == "evaluation"
    assert payload["deployed_revision"] == "b" * 40


def test_retire_historical_retry_exhausted_evaluator_provider_failure(
    tmp_path: Path,
) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])
    _advance_to_evaluation(root, generation)
    _exhaust_evaluator(root, generation)

    result = retire_historical_runtime_generation(
        root,
        generation,
        deployed_revision="b" * 40,
    )

    assert result["previous_state"] == "retry_exhausted"
    assert result["state"] == "superseded"
    assert result["stage"] == "evaluation"
    assert result["recipe_implementation_revision"] == REV
    assert job_status(root, str(submitted["job_id"]))["current_generation"]["state"] == "superseded"


def test_retire_historical_runtime_rejects_same_revision(
    tmp_path: Path,
) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])
    _advance_to_evaluation(root, generation)
    _exhaust_evaluator(root, generation)

    with pytest.raises(PreReviewJobError, match="already matches deployed revision"):
        retire_historical_runtime_generation(
            root,
            generation,
            deployed_revision=REV,
        )


def test_retire_historical_runtime_rejects_arbitrary_retry_reason(
    tmp_path: Path,
) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])

    for attempt_index in range(1, 4):
        work = claim_next_attempt(
            root,
            "generation",
            max_attempts=3,
            recover_running=True,
        )
        assert work is not None
        assert work.attempt_index == attempt_index
        complete_attempt(
            root,
            work.attempt_id,
            outcome="retryable_failure",
            reason_code="provider_timeout",
        )
    assert claim_next_attempt(
        root,
        "generation",
        max_attempts=3,
        recover_running=True,
    ) is None

    with pytest.raises(PreReviewJobError, match="not an allowed historical runtime"):
        retire_historical_runtime_generation(
            root,
            generation,
            deployed_revision="b" * 40,
        )


def test_retire_historical_runtime_rejects_non_model_stage_exhaustion(
    tmp_path: Path,
) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])

    generation_attempt = start_attempt(root, generation, "generation")
    complete_attempt(
        root,
        str(generation_attempt["attempt_id"]),
        outcome="succeeded",
        output=_stage_output("generation"),
    )

    for attempt_index in range(1, 4):
        work = claim_next_attempt(
            root,
            "validation",
            max_attempts=3,
            recover_running=True,
        )
        assert work is not None
        assert work.attempt_index == attempt_index
        complete_attempt(
            root,
            work.attempt_id,
            outcome="retryable_failure",
            reason_code="validator_io_error",
        )
    assert claim_next_attempt(
        root,
        "validation",
        max_attempts=3,
        recover_running=True,
    ) is None

    with pytest.raises(PreReviewJobError, match="only Generator or Evaluator"):
        retire_historical_runtime_generation(
            root,
            generation,
            deployed_revision="b" * 40,
        )


def test_retire_historical_runtime_rejects_noncurrent_generation(
    tmp_path: Path,
) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])
    _advance_to_evaluation(root, generation)
    _exhaust_evaluator(root, generation)
    regenerate_job(root, str(submitted["job_id"]))

    with pytest.raises(PreReviewJobError, match="not the current job generation"):
        retire_historical_runtime_generation(
            root,
            generation,
            deployed_revision="b" * 40,
        )


def test_regenerate_is_explicit_and_creates_next_generation(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    first = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(first["generation_id"])

    for stage in ("generation", "validation", "evaluation_context", "evaluation"):
        attempt = start_attempt(root, generation, stage)
        complete_attempt(
            root,
            str(attempt["attempt_id"]),
            outcome="succeeded",
            output=_stage_output(stage),
        )

    regenerated = regenerate_job(root, str(first["job_id"]))
    assert regenerated["generation_index"] == 2
    assert regenerated["generation_id"] != first["generation_id"]
    assert regenerated["state"] == "queued"

    status = job_status(root, str(first["job_id"]))
    assert status["generation_count"] == 2
    assert status["current_generation"]["generation_id"] == regenerated["generation_id"]


def test_generation_attempts_advance_state_machine_transactionally(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])

    with pytest.raises(PreReviewJobError, match="requires generation state"):
        start_attempt(root, generation, "validation")

    generation_attempt = start_attempt(root, generation, "generation")
    with pytest.raises(PreReviewJobError, match="already has a running attempt"):
        start_attempt(root, generation, "generation")
    assert complete_attempt(
        root,
        str(generation_attempt["attempt_id"]),
        outcome="succeeded",
        output=_stage_output("generation"),
    )["state"] == "validating"

    validation_attempt = start_attempt(root, generation, "validation")
    assert complete_attempt(
        root,
        str(validation_attempt["attempt_id"]),
        outcome="succeeded",
        output=_stage_output("validation"),
    )["state"] == "building_evaluation_context"

    context_attempt = start_attempt(root, generation, "evaluation_context")
    assert complete_attempt(
        root,
        str(context_attempt["attempt_id"]),
        outcome="succeeded",
        output=_stage_output("evaluation_context"),
    )["state"] == "evaluating"

    evaluation_attempt = start_attempt(root, generation, "evaluation")
    assert complete_attempt(
        root,
        str(evaluation_attempt["attempt_id"]),
        outcome="succeeded",
        output=_stage_output("evaluation"),
    )["state"] == "awaiting_human_review"

    with pytest.raises(PreReviewJobError, match="selected successful output"):
        start_attempt(root, generation, "generation")


def test_retryable_failure_retries_same_generation_with_new_attempt(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])

    first = start_attempt(root, generation, "generation")
    failed = complete_attempt(
        root,
        str(first["attempt_id"]),
        outcome="retryable_failure",
        reason_code="provider_timeout",
    )
    assert failed["state"] == "retryable_failure"

    retry = retry_generation(root, generation)
    assert retry["state"] == "queued"

    second = start_attempt(root, generation, "generation")
    assert second["attempt_id"] != first["attempt_id"]
    assert second["attempt_index"] == 2


def test_deterministic_reject_requires_explicit_new_generation(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])

    first = start_attempt(root, generation, "generation")
    complete_attempt(
        root,
        str(first["attempt_id"]),
        outcome="succeeded",
        output=_stage_output("generation"),
    )
    validation = start_attempt(root, generation, "validation")
    rejected = complete_attempt(
        root,
        str(validation["attempt_id"]),
        outcome="deterministic_reject",
        reason_code="policy_reject",
    )
    assert rejected["state"] == "deterministic_reject"

    with pytest.raises(PreReviewJobError, match="only retryable, exhausted, or blocked"):
        retry_generation(root, generation)

    regenerated = regenerate_job(root, str(submitted["job_id"]))
    assert regenerated["generation_index"] == 2
    assert regenerated["state"] == "queued"


def test_regenerate_rejects_active_generation(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())

    with pytest.raises(PreReviewJobError, match="requires the current generation to be stopped"):
        regenerate_job(root, str(submitted["job_id"]))


def test_attempt_identity_is_separate_and_stage_bound(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])

    first = start_attempt(root, generation, "generation")
    assert first["attempt_id"] != generation
    assert first["stage"] == "generation"
    assert first["attempt_index"] == 1

    with pytest.raises(PreReviewJobError, match="attempt stage is invalid"):
        start_attempt(root, generation, "shell")


def test_submit_rejects_missing_or_tampered_context(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    with pytest.raises(ArtifactLifecycleError):
        submit_job(root, context_sha256="d" * 64, recipe=_parsed_recipe())

    path = root / "05-Context" / f"{context_sha}.context.json"
    path.write_text("{}\n", encoding="utf-8")
    with pytest.raises(ArtifactLifecycleError):
        submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())


def test_database_is_private_and_schema_is_versioned(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    db = root / "02-Orchestration" / "pre-review-jobs.sqlite3"

    assert db.is_file()
    assert db.stat().st_mode & 0o777 == 0o660

    conn = sqlite3.connect(db)
    try:
        assert conn.execute(
            "SELECT value FROM metadata WHERE key='schema_version'"
        ).fetchone()[0] == "1"
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM generations").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM stage_outputs").fetchone()[0] == 0
    finally:
        conn.close()

    assert len(str(submitted["job_id"])) == 64


def test_status_on_uninitialized_root_is_non_mutating(tmp_path: Path) -> None:
    root = tmp_path / "state"
    root.mkdir()

    with pytest.raises(ArtifactLifecycleError):
        job_status(root, "e" * 64)

    assert not (root / "02-Orchestration").exists()


def test_attempt_diagnostic_is_closed_bounded_metadata(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(
        root,
        context_sha256=context_sha,
        recipe=_parsed_recipe(),
    )
    generation = str(submitted["generation_id"])
    attempt = start_attempt(root, generation, "generation")

    result = complete_attempt(
        root,
        str(attempt["attempt_id"]),
        outcome="retryable_failure",
        reason_code="generator_provider_or_output_error",
        diagnostic_exception_class="OSError",
        diagnostic_code="local_io",
    )
    assert result["diagnostic"] == {
        "exception_class": "OSError",
        "diagnostic_code": "local_io",
    }

    history = attempt_history(root, str(submitted["job_id"]))
    assert history["authority"] == "orchestration_metadata_only"
    assert history["attempts"][-1]["diagnostic"] == result["diagnostic"]

    retry_generation(root, generation)
    second = start_attempt(root, generation, "generation")
    with pytest.raises(PreReviewJobError, match="exception_class"):
        complete_attempt(
            root,
            str(second["attempt_id"]),
            outcome="retryable_failure",
            reason_code="generator_provider_or_output_error",
            diagnostic_exception_class="SecretException",
            diagnostic_code="local_io",
        )


def test_attempt_history_cli_is_content_free(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(
        root,
        context_sha256=context_sha,
        recipe=_parsed_recipe(),
    )
    generation = str(submitted["generation_id"])
    attempt = start_attempt(root, generation, "generation")
    complete_attempt(
        root,
        str(attempt["attempt_id"]),
        outcome="retryable_failure",
        reason_code="generator_provider_or_output_error",
        diagnostic_exception_class="OSError",
        diagnostic_code="local_io",
    )

    assert pre_review_job_main(
        [
            "attempts",
            "--ai-root",
            str(root),
            "--job-id",
            str(submitted["job_id"]),
        ]
    ) == 0

    value = json.loads(capsys.readouterr().out)
    assert value["authority"] == "orchestration_metadata_only"
    assert value["attempts"][0]["diagnostic"] == {
        "exception_class": "OSError",
        "diagnostic_code": "local_io",
    }
    encoded = json.dumps(value, sort_keys=True)
    assert "Create one Knowledge note" not in encoded
    assert "gemma3:12b" not in encoded


def test_completed_attempt_cannot_be_reused(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])
    attempt = start_attempt(root, generation, "generation")

    complete_attempt(
        root,
        str(attempt["attempt_id"]),
        outcome="succeeded",
        output=_stage_output("generation"),
    )
    with pytest.raises(PreReviewJobError, match="already completed"):
        complete_attempt(
            root,
            str(attempt["attempt_id"]),
            outcome="succeeded",
            output=_stage_output("generation"),
        )


def test_public_cli_and_json_schemas_are_pinned() -> None:
    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    assert (
        'obsidian-pre-review-job = "obsidian_automation.pre_review_job:main"'
        in pyproject
    )

    recipe_schema = json.loads(
        Path("schemas/pre-review-recipe-v0.schema.json").read_text(encoding="utf-8")
    )
    assert recipe_schema["properties"]["pipeline"]["const"] == "knowledge-pre-review-v0"
    assert recipe_schema["additionalProperties"] is False
    generator_schema = recipe_schema["properties"]["generator"]
    assert all(
        branch["properties"]["model_config"]["additionalProperties"] is False
        for branch in generator_schema["oneOf"]
    )
    assert all(
        set(branch["properties"]["model_config"]["required"])
        == set(branch["properties"]["model_config"]["properties"])
        for branch in generator_schema["oneOf"]
    )
    assert {
        (
            branch["properties"]["prompt_template_version"]["const"],
            branch["properties"]["prompt_template_sha256"]["const"],
            branch["properties"]["provider"]["const"],
        )
        for branch in generator_schema["oneOf"]
    } == {
        ("knowledge-note-generator-v0", "820f86bf9f7e5495be64608690123ec31562441d4d774095d5d61ba7db9abafd", "openai-compatible"),
        ("knowledge-note-generator-v1", "ebdcbfdc5008a1c84366555debc15842e154cfaf51919d023c30d3d5c3fa9248", "openai-compatible"),
        ("knowledge-note-generator-v2", "f510567bdc4b8e936b1f7ba74f93bfde08bc06e0e3ff555ff48219d0c5f8030b", "openai-compatible"),
        ("knowledge-note-generator-v0", "820f86bf9f7e5495be64608690123ec31562441d4d774095d5d61ba7db9abafd", "ollama"),
        ("knowledge-note-generator-v1", "ebdcbfdc5008a1c84366555debc15842e154cfaf51919d023c30d3d5c3fa9248", "ollama"),
        ("knowledge-note-generator-v2", "f510567bdc4b8e936b1f7ba74f93bfde08bc06e0e3ff555ff48219d0c5f8030b", "ollama"),
    }
    evaluator_schema = recipe_schema["properties"]["evaluator"]
    assert all(
        branch["properties"]["model_config"]["additionalProperties"] is False
        for branch in evaluator_schema["oneOf"]
    )
    assert all(
        set(branch["properties"]["model_config"]["required"])
        == set(branch["properties"]["model_config"]["properties"])
        for branch in evaluator_schema["oneOf"]
    )
    assert {
        (
            branch["properties"]["prompt_template_version"]["const"],
            branch["properties"]["prompt_template_sha256"]["const"],
            branch["properties"]["provider"]["const"],
        )
        for branch in evaluator_schema["oneOf"]
    } == {
        (EVALUATOR_PROMPT_TEMPLATE_V3_VERSION, EVALUATOR_PROMPT_TEMPLATE_V3_SHA256, "openai-compatible"),
        (EVALUATOR_PROMPT_TEMPLATE_V4_VERSION, EVALUATOR_PROMPT_TEMPLATE_V4_SHA256, "openai-compatible"),
        (EVALUATOR_PROMPT_TEMPLATE_V5_VERSION, EVALUATOR_PROMPT_TEMPLATE_V5_SHA256, "openai-compatible"),
        (EVALUATOR_PROMPT_TEMPLATE_V6_VERSION, EVALUATOR_PROMPT_TEMPLATE_V6_SHA256, "openai-compatible"),
        (EVALUATOR_PROMPT_TEMPLATE_V7_VERSION, EVALUATOR_PROMPT_TEMPLATE_V7_SHA256, "openai-compatible"),
        (EVALUATOR_PROMPT_TEMPLATE_V8_VERSION, EVALUATOR_PROMPT_TEMPLATE_V8_SHA256, "openai-compatible"),
        (EVALUATOR_PROMPT_TEMPLATE_V9_VERSION, EVALUATOR_PROMPT_TEMPLATE_V9_SHA256, "openai-compatible"),
        (EVALUATOR_PROMPT_TEMPLATE_VERSION, EVALUATOR_PROMPT_SHA, "openai-compatible"),
        (EVALUATOR_PROMPT_TEMPLATE_V3_VERSION, EVALUATOR_PROMPT_TEMPLATE_V3_SHA256, "ollama"),
        (EVALUATOR_PROMPT_TEMPLATE_V4_VERSION, EVALUATOR_PROMPT_TEMPLATE_V4_SHA256, "ollama"),
        (EVALUATOR_PROMPT_TEMPLATE_V5_VERSION, EVALUATOR_PROMPT_TEMPLATE_V5_SHA256, "ollama"),
        (EVALUATOR_PROMPT_TEMPLATE_V6_VERSION, EVALUATOR_PROMPT_TEMPLATE_V6_SHA256, "ollama"),
        (EVALUATOR_PROMPT_TEMPLATE_V7_VERSION, EVALUATOR_PROMPT_TEMPLATE_V7_SHA256, "ollama"),
        (EVALUATOR_PROMPT_TEMPLATE_V8_VERSION, EVALUATOR_PROMPT_TEMPLATE_V8_SHA256, "ollama"),
        (EVALUATOR_PROMPT_TEMPLATE_V9_VERSION, EVALUATOR_PROMPT_TEMPLATE_V9_SHA256, "ollama"),
        (EVALUATOR_PROMPT_TEMPLATE_VERSION, EVALUATOR_PROMPT_SHA, "ollama"),
    }

    status_schema = json.loads(
        Path("schemas/pre-review-job-status-v0.schema.json").read_text(encoding="utf-8")
    )
    assert (
        status_schema["properties"]["authority"]["const"]
        == "orchestration_metadata_only"
    )
    assert status_schema["additionalProperties"] is False


def test_database_symlink_is_rejected_without_touching_target(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    jobs = root / "02-Orchestration"
    jobs.mkdir()
    (jobs / "recipes").mkdir()
    outside = tmp_path / "outside.db"
    outside.write_bytes(b"PRIVATE-CANARY")
    (jobs / "pre-review-jobs.sqlite3").symlink_to(outside)

    with pytest.raises(PreReviewJobError, match="not a regular file"):
        submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())

    assert outside.read_bytes() == b"PRIVATE-CANARY"


def test_success_requires_selected_stage_output(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    attempt = start_attempt(root, str(submitted["generation_id"]), "generation")

    with pytest.raises(PreReviewJobError, match="requires selected stage output"):
        complete_attempt(root, str(attempt["attempt_id"]), outcome="succeeded")


def test_stage_output_chain_rejects_cross_bound_output(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])

    first = start_attempt(root, generation, "generation")
    complete_attempt(
        root,
        str(first["attempt_id"]),
        outcome="succeeded",
        output=_stage_output("generation"),
    )
    validation = start_attempt(root, generation, "validation")
    bad = _stage_output("validation")
    bad["proposal_sha256"] = "9" * 64
    with pytest.raises(PreReviewJobError, match="not bound"):
        complete_attempt(
            root,
            str(validation["attempt_id"]),
            outcome="succeeded",
            output=bad,
        )


def test_stage_output_is_selected_and_read_back_exactly(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])
    attempt = start_attempt(root, generation, "generation")
    expected = _stage_output("generation")
    complete_attempt(
        root,
        str(attempt["attempt_id"]),
        outcome="succeeded",
        output=expected,
    )
    assert stage_output(root, generation, "generation") == expected


def test_retry_restores_failed_stage_not_generator(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(submitted["generation_id"])

    generation_attempt = start_attempt(root, generation, "generation")
    complete_attempt(
        root,
        str(generation_attempt["attempt_id"]),
        outcome="succeeded",
        output=_stage_output("generation"),
    )
    validation = start_attempt(root, generation, "validation")
    complete_attempt(
        root,
        str(validation["attempt_id"]),
        outcome="retryable_failure",
        reason_code="temporary_io",
    )

    retry = retry_generation(root, generation)
    assert retry["stage"] == "validation"
    assert retry["state"] == "validating"
    assert stage_output(root, generation, "generation") == _stage_output("generation")


@pytest.mark.parametrize("limit", [1, 3, 5])
def test_claim_retries_same_stage_and_exhausts_after_limit(tmp_path: Path, limit: int) -> None:
    root, context_sha = _state(tmp_path)
    job = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())

    for attempt_index in range(1, limit + 1):
        work = claim_next_attempt(
            root,
            "generation",
            max_attempts=limit,
            recover_running=True,
        )
        assert work is not None
        assert work.attempt_index == attempt_index
        result = complete_attempt(
            root,
            work.attempt_id,
            outcome="retryable_failure",
            reason_code="generator_provider_or_output_error",
            diagnostic_exception_class="OpenAICompatibleProviderError",
            diagnostic_code="provider_response_contract",
        )
        state = "retry_exhausted" if attempt_index == limit else "retryable_failure"
        assert result["state"] == state
        assert job_status(root, job["job_id"])["current_generation"]["state"] == state

    # A restarted worker with a larger limit cannot reopen the terminal state.
    history = attempt_history(root, job["job_id"])
    assert len(history["attempts"]) == limit
    assert all(item["status"] == "retryable_failure" for item in history["attempts"])
    assert claim_next_attempt(root, "generation", max_attempts=10, recover_running=True) is None
    with pytest.raises(PreReviewJobError, match="already completed"):
        complete_attempt(root, work.attempt_id, outcome="retryable_failure", reason_code="replay")
    assert attempt_history(root, job["job_id"]) == history


def _job_id_from_db(root: Path) -> str:
    conn = sqlite3.connect(root / "02-Orchestration" / "pre-review-jobs.sqlite3")
    try:
        return str(conn.execute("SELECT job_id FROM jobs LIMIT 1").fetchone()[0])
    finally:
        conn.close()


def _crash_before_generation_update(root: Path, attempt_id: str) -> None:
    # Child process only. Let SQLite actually recover the rollback journal,
    # not a mocked Python exception that would run complete_attempt's rollback.
    from obsidian_automation import pre_review_job as job

    connect = job._connect_rw

    def traced(path):
        conn = connect(path)

        def before_statement(sql):
            if sql.startswith("UPDATE generations SET state"):
                os._exit(73)

        conn.set_trace_callback(before_statement)
        return conn

    job._connect_rw = traced
    job.complete_attempt(root, attempt_id, outcome="retryable_failure",
                         reason_code="generator_provider_or_output_error",
                         diagnostic_exception_class="OpenAICompatibleProviderError",
                         diagnostic_code="provider_response_contract")


def test_crash_before_final_settlement_never_leaves_half_a_completion(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    job = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    work = claim_next_attempt(root, "generation", max_attempts=1)
    assert work is not None
    process = multiprocessing.get_context("spawn").Process(
        target=_crash_before_generation_update, args=(root, work.attempt_id),
    )
    process.start()
    process.join(timeout=30)
    try:
        assert process.exitcode == 73
    finally:
        if process.is_alive():
            process.terminate()
            process.join(timeout=10)
        process.close()

    # A writable SQLite opener (a restarting worker) recovers any hot journal.
    # Retry the SAME completion: if the attempt or its diagnostic had persisted
    # alone, this would be a duplicate rather than a successful single commit.
    result = complete_attempt(root, work.attempt_id, outcome="retryable_failure",
                              reason_code="generator_provider_or_output_error",
                              diagnostic_exception_class="OpenAICompatibleProviderError",
                              diagnostic_code="provider_response_contract")
    assert result["state"] == "retry_exhausted"
    history = attempt_history(root, job["job_id"])["attempts"]
    assert [(a["attempt_id"], a["status"], a["diagnostic"]) for a in history] == [
        (work.attempt_id, "retryable_failure", result["diagnostic"])
    ]


def test_failed_claim_budget_insert_cannot_leave_an_unbudgeted_running_attempt(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    job = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    db = root / "02-Orchestration/pre-review-jobs.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TRIGGER unavailable_limit BEFORE INSERT ON attempt_retry_limits "
            "BEGIN SELECT RAISE(ABORT, 'fixture pin unavailable'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="fixture pin unavailable"):
        claim_next_attempt(root, "generation", max_attempts=1)
    assert attempt_history(root, job["job_id"])["attempts"] == []
    assert job_status(root, job["job_id"])["current_generation"]["state"] == "queued"
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TRIGGER unavailable_limit")
    work = claim_next_attempt(root, "generation", max_attempts=1)
    assert work.attempt_index == 1


def test_restart_settles_interruption_against_original_claim_limit(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    job = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    first = claim_next_attempt(root, "generation", max_attempts=4)
    complete_attempt(root, first.attempt_id, outcome="retryable_failure",
                     reason_code="generator_provider_or_output_error")
    final = claim_next_attempt(root, "generation", max_attempts=2)
    assert final.attempt_index == 2
    db = root / "02-Orchestration/pre-review-jobs.sqlite3"
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT a.attempt_index, l.max_attempts FROM attempts a "
            "JOIN attempt_retry_limits l USING(attempt_id) ORDER BY a.attempt_index"
        ).fetchall() == [(1, 4), (2, 2)]

    # The new worker does not get to retrospectively raise the in-flight cap.
    assert claim_next_attempt(root, "generation", recover_running=True, max_attempts=10) is None
    assert job_status(root, job["job_id"])["current_generation"]["state"] == "retry_exhausted"
    history = attempt_history(root, job["job_id"])
    assert history["attempts"][-1]["status"] == "interrupted"
    assert history["attempts"][-1]["reason_code"] == "worker_restart"
    with pytest.raises(PreReviewJobError, match="already completed"):
        complete_attempt(root, final.attempt_id, outcome="succeeded", output=_stage_output("generation"))
    assert attempt_history(root, job["job_id"]) == history
    assert stage_output(root, final.generation_id, "generation") is None


def test_concurrent_final_completions_and_claim_cannot_append_an_attempt(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    job = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    work = claim_next_attempt(root, "generation", max_attempts=1)
    gate = Barrier(3, timeout=10)

    def finish():
        gate.wait()
        try:
            return complete_attempt(root, work.attempt_id, outcome="retryable_failure",
                                    reason_code="generator_provider_or_output_error")["state"]
        except PreReviewJobError as exc:
            assert "already completed" in str(exc)
            return "duplicate"

    def claim():
        gate.wait()
        return claim_next_attempt(root, "generation", max_attempts=10)

    with ThreadPoolExecutor(max_workers=3) as pool:
        completions = [pool.submit(finish) for _ in range(2)]
        assert pool.submit(claim).result(timeout=20) is None
        assert sorted(f.result(timeout=20) for f in completions) == ["duplicate", "retry_exhausted"]
    assert len(attempt_history(root, job["job_id"])["attempts"]) == 1
    assert job_status(root, job["job_id"])["current_generation"]["state"] == "retry_exhausted"


def test_legacy_claim_without_limit_is_not_reinterpreted_or_bulk_reconciled(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    job = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    for index in range(1, 4):
        work = claim_next_attempt(root, "generation", max_attempts=5)
        if index == 3:
            # Original v1 DB with an already-running third attempt.
            db = root / "02-Orchestration/pre-review-jobs.sqlite3"
            with sqlite3.connect(db) as conn:
                conn.execute("DROP TABLE attempt_retry_limits")
            assert job_status(root, job["job_id"])["current_generation"]["state"] == "generating"
            assert len(attempt_history(root, job["job_id"])["attempts"]) == 3
            with sqlite3.connect(db) as conn:
                assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='attempt_retry_limits'").fetchone() is None
        result = complete_attempt(root, work.attempt_id, outcome="retryable_failure",
                                  reason_code="generator_provider_or_output_error")
        assert result["state"] == "retryable_failure"
    before = attempt_history(root, job["job_id"])
    assert claim_next_attempt(root, "generation", max_attempts=3) is None
    assert job_status(root, job["job_id"])["current_generation"]["state"] == "retry_exhausted"
    assert attempt_history(root, job["job_id"]) == before
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM attempt_retry_limits").fetchone() == (0,)


def test_final_success_or_rejection_is_not_exhaustion_and_manual_retry_is_explicit(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    job = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    work = claim_next_attempt(root, "generation", max_attempts=1)
    assert complete_attempt(root, work.attempt_id, outcome="retryable_failure",
                            reason_code="generator_provider_or_output_error")["state"] == "retry_exhausted"
    assert claim_next_attempt(root, "generation", max_attempts=10) is None
    assert retry_generation(root, work.generation_id)["previous_state"] == "retry_exhausted"
    retry = claim_next_attempt(root, "generation", max_attempts=1)
    assert (retry.generation_id, retry.attempt_index) == (work.generation_id, 2)
    assert complete_attempt(root, retry.attempt_id, outcome="succeeded",
                            output=_stage_output("generation"))["state"] == "validating"
    validation = claim_next_attempt(root, "validation", max_attempts=1)
    assert validation.attempt_index == 1
    assert complete_attempt(root, validation.attempt_id, outcome="deterministic_reject",
                            reason_code="validation_rejected")["state"] == "deterministic_reject"
    regenerated = regenerate_job(root, job["job_id"])
    fresh = claim_next_attempt(root, "generation", max_attempts=1)
    assert (fresh.generation_id, fresh.attempt_index) == (regenerated["generation_id"], 1)


def test_claim_recovers_orphaned_running_attempt_without_guessing_output(
    tmp_path: Path,
) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    first = claim_next_attempt(root, "generation", recover_running=False)
    assert first is not None
    assert stage_output(root, str(submitted["generation_id"]), "generation") is None

    second = claim_next_attempt(
        root,
        "generation",
        max_attempts=3,
        recover_running=True,
    )
    assert second is not None
    assert second.attempt_index == 2
    assert second.attempt_id != first.attempt_id
    assert stage_output(root, str(submitted["generation_id"]), "generation") is None


def test_generator_claim_stops_at_human_review_backpressure(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    first = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    generation = str(first["generation_id"])
    for stage in ("generation", "validation", "evaluation_context", "evaluation"):
        attempt = start_attempt(root, generation, stage)
        complete_attempt(
            root,
            str(attempt["attempt_id"]),
            outcome="succeeded",
            output=_stage_output(stage),
        )

    other_bundle = ContextBundle(
        query="Another note",
        created_at="2026-09-19T00:01:00Z",
        sources=(),
    )
    other_sha, _ = store_context_bundle(root, other_bundle)
    submit_job(root, context_sha256=other_sha, recipe=_parsed_recipe())

    assert claim_next_attempt(
        root,
        "generation",
        max_awaiting_review=1,
    ) is None
