from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest

from obsidian_automation.context_bundle import ContextBundle, store_context_bundle
from obsidian_automation.pre_review_job import (
    _connect_rw, complete_attempt, regenerate_job, start_attempt, store_recipe, submit_job,
)
from test_pre_review_job import _parsed_recipe, _state


def _admissions(root: Path) -> list[tuple[str, str]]:
    db = root / "02-Orchestration" / "pre-review-jobs.sqlite3"
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(
            "SELECT generation_id, selection_sha256 "
            "FROM planner_selection_admissions ORDER BY generation_id"
        ).fetchall()


def test_overlapping_selection_submissions_return_stored_winner(tmp_path: Path) -> None:
    root, context_sha = _state(tmp_path)
    with closing(_connect_rw(root)):
        pass
    recipe = _parsed_recipe()
    store_recipe(root, recipe)  # Race admissions, not the separate recipe store.
    barrier = Barrier(2, timeout=10)
    digests = ("a" * 64, "b" * 64)

    def submit(digest: str) -> dict[str, object]:
        barrier.wait()
        return submit_job(
            root,
            context_sha256=context_sha,
            recipe=recipe,
            selection_sha256=digest,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, digests))

    assert results[0]["job_id"] == results[1]["job_id"]
    assert results[0]["generation_id"] == results[1]["generation_id"]
    assert {result["created"] for result in results} == {True, False}
    stored = _admissions(root)
    assert len(stored) == 1
    assert stored[0][0] == results[0]["generation_id"]
    assert {result["first_selection_sha256"] for result in results} == {
        stored[0][1]
    }
    assert stored[0][1] == next(d for d, result in zip(digests, results) if result["created"])


def test_selection_insert_failure_rolls_back_job_generation_and_witness(
    tmp_path: Path,
) -> None:
    root, context_sha = _state(tmp_path)
    db = root / "02-Orchestration" / "pre-review-jobs.sqlite3"
    # Initialize the database and its schema before installing the isolated fault.
    initial = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    # Use a distinct context so the faulted call must create a new job and generation.
    other_sha, _ = store_context_bundle(
        root,
        ContextBundle(query="Fault-injected synthetic context", created_at="2026-09-19T00:01:00Z", sources=()),
    )
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TRIGGER fail_selection_admission "
            "BEFORE INSERT ON planner_selection_admissions "
            "BEGIN SELECT RAISE(ABORT, 'injected witness insert failure'); END"
        )

    with pytest.raises(sqlite3.IntegrityError, match="injected witness insert failure"):
        submit_job(
            root,
            context_sha256=other_sha,
            recipe=_parsed_recipe(),
            selection_sha256="c" * 64,
        )

    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM generations").fetchone()[0] == 1
        assert conn.execute("SELECT job_id FROM jobs").fetchone()[0] == initial["job_id"]
        assert conn.execute(
            "SELECT COUNT(*) FROM planner_selection_admissions"
        ).fetchone()[0] == 0


def test_legacy_default_submit_and_regeneration_do_not_backfill_selection(
    tmp_path: Path,
) -> None:
    root, context_sha = _state(tmp_path)
    submitted = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe())
    assert set(submitted) == {
        "record_version",
        "job_id",
        "context_sha256",
        "recipe_sha256",
        "recipe_path",
        "generation_id",
        "created",
    }
    assert _admissions(root) == []
    again = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe(), selection_sha256="a" * 64)
    assert not again["created"] and again["first_selection_sha256"] is None
    attempt = start_attempt(root, submitted["generation_id"], "generation")
    complete_attempt(root, attempt["attempt_id"], outcome="blocked", reason_code="fixture_blocked")
    regenerated = regenerate_job(root, str(submitted["job_id"]))
    assert regenerated["generation_index"] == 2
    replay = submit_job(root, context_sha256=context_sha, recipe=_parsed_recipe(), selection_sha256="b" * 64)
    assert replay["generation_id"] == regenerated["generation_id"] and replay["first_selection_sha256"] is None
    assert _admissions(root) == []


def test_regeneration_does_not_inherit_a_witnessed_generation_one(tmp_path):
    root, ctx = _state(tmp_path)
    recipe = _parsed_recipe()
    a = submit_job(root, context_sha256=ctx, recipe=recipe, selection_sha256="a" * 64)
    attempt = start_attempt(root, a["generation_id"], "generation")
    complete_attempt(root, attempt["attempt_id"], outcome="blocked", reason_code="fixture_blocked")
    new = regenerate_job(root, str(a["job_id"]))
    b = submit_job(root, context_sha256=ctx, recipe=recipe, selection_sha256="a" * 64)
    assert b["generation_id"] == new["generation_id"] and b["first_selection_sha256"] is None
    assert _admissions(root) == [(a["generation_id"], "a" * 64)]
