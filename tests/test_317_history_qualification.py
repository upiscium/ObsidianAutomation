import subprocess
from pathlib import Path

import pytest

from obsidian_automation import core_checkpoint_history as history
from obsidian_automation import core_promotion as planner


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, stdout=subprocess.PIPE
    ).stdout.strip()


def repository(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.invalid")
    return path


def commit(repo: Path, name: str) -> str:
    (repo / "payload").write_text(name)
    git(repo, "add", "payload")
    args = ["commit", "-q", "-m", name]
    git(repo, *args)
    return git(repo, "rev-parse", "HEAD").decode()


def test_independent_root_absence_and_exact_missing_object(tmp_path):
    repo = repository(tmp_path / "repo")
    base = commit(repo, "base")
    # A separate root in the same object database proves absence from the
    # complete tip history while the base object remains available locally.
    git(repo, "checkout", "--orphan", "other")
    tip = commit(repo, "tip")
    assert history.qualify_absence(repo, base, tip, base_lookup_failed=False)
    assert not history.qualify_absence(repo, base, tip, base_lookup_failed=True)  # contradictory lookup
    assert history.qualify_absence(repo, "f" * 40, tip, base_lookup_failed=True)


def test_reachable_commit_including_merge_second_parent_is_not_absent(tmp_path):
    repo = repository(tmp_path / "repo")
    base = commit(repo, "base")
    git(repo, "checkout", "-b", "side")
    second = commit(repo, "side")
    git(repo, "checkout", "main")
    first = commit(repo, "first")
    tree = git(repo, "rev-parse", "HEAD^{tree}").decode()
    merge = git(repo, "commit-tree", tree, "-p", first, "-p", second, "-m", "merge").decode()
    assert not history.qualify_absence(repo, second, merge, base_lookup_failed=False)
    planner._require_ancestor(repo, second, merge)


def test_shallow_clone_is_unknown(tmp_path):
    source = repository(tmp_path / "source")
    commit(source, "base")
    base = git(source, "rev-parse", "HEAD").decode()
    tip = commit(source, "tip")
    clone = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "--depth=1", f"file://{source}", str(clone)],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert history.qualify_absence(clone, base, tip, base_lookup_failed=True) is False


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_unreadable_parent_not_absence_even_when_checkpoint_object_missing(tmp_path, damage):
    repo = repository(tmp_path / "repo")
    parent = commit(repo, "parent")
    tip = commit(repo, "tip")
    obj = repo / ".git" / "objects" / parent[:2] / parent[2:]
    obj.rename(tmp_path / "retained-parent")  # only the fixture's loose object
    if damage == "corrupt":
        obj.write_bytes(b"not a complete fixture Git object")
    assert not history.qualify_absence(repo, parent, tip, base_lookup_failed=True)
    assert not history.qualify_absence(repo, "f"*40, tip, base_lookup_failed=True)


@pytest.mark.parametrize("configured_only", [False, True])
def test_one_views_positive_ancestry_cannot_override_the_other_views_refusal(tmp_path, configured_only):
    repo = repository(tmp_path / "repo")
    base = commit(repo, "base")
    if configured_only:
        git(repo, "checkout", "--orphan", "independent")
    tip = commit(repo, "tip")
    (repo / ".git/info/grafts").write_text(f"{tip} {base}\n" if configured_only else f"{tip}\n")
    def predicate(configured):
        return history.history_git(repo, ["merge-base", "--is-ancestor", base, tip],
                                   configured_graph=configured).returncode
    assert (predicate(True), predicate(False)) == ((0, 1) if configured_only else (1, 0))
    with pytest.raises(planner.NotAncestor):
        planner._require_ancestor(repo, base, tip)
    # If the original writer vetoed a real descendant, do not describe it
    # as absent from immutable fetched history just because the writer said no.
    assert history.qualify_absence(repo, base, tip, base_lookup_failed=False) is configured_only


@pytest.mark.parametrize("rc,response,stderr", [
    (1, b" missing\n", b""), (0, b" missing\n\n", b""), (0, b" missing\n", b"error reading object"),
    (0, b" blob\n", b""), (0, b" ambiguous\n", b""),
])
def test_base_lookup_failure_requires_exact_confirmed_missing_response(tmp_path, monkeypatch, rc,response,stderr):
    calls = []
    base = "a"*40
    def check(repo, args, **kw):
        calls.append(args[0])
        assert kw["data"] == base.encode()+b"\n"
        return subprocess.CompletedProcess(args, rc, base.encode()+response, stderr)
    monkeypatch.setattr(history, "history_git", check)
    assert not history.qualify_absence(tmp_path, base, "b"*40, base_lookup_failed=True)
    assert calls == ["cat-file"]


def test_git_errors_timeouts_and_invalid_walk_output_are_unknown(tmp_path, monkeypatch):
    repo = repository(tmp_path / "repo")
    tip = commit(repo, "tip")
    base = "f" * 40
    original = history.history_git

    def failed(repository, args, *, data=b""):
        if args[0] == "rev-list":
            return subprocess.CompletedProcess(args, 2, b"", b"")
        return original(repository, args, data=data)

    monkeypatch.setattr(history, "history_git", failed)
    assert not history.qualify_absence(repo, base, tip, base_lookup_failed=True)

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("git", 10)

    monkeypatch.setattr(history, "history_git", timeout)
    assert not history.qualify_absence(repo, base, tip, base_lookup_failed=True)

    def truncated(repository, args, *, data=b""):
        if args[0] == "rev-list":
            return subprocess.CompletedProcess(args, 0, tip.encode(), b"")
        return original(repository, args, data=data)

    monkeypatch.setattr(history, "history_git", truncated)
    assert not history.qualify_absence(repo, base, tip, base_lookup_failed=True)


def test_negative_evidence_cap_and_uncapped_forward_ancestry(tmp_path, monkeypatch):
    repo = repository(tmp_path / "repo")
    root = commit(repo, "root")
    tip = root
    for i in range(4):
        tip = commit(repo, str(i))
    monkeypatch.setattr(history, "MAX_ABSENCE_COMMITS", 3)
    assert not history.qualify_absence(repo, "f" * 40, tip, base_lookup_failed=True)
    # A reachable base is rejected by the full walk; cap does not truncate
    # ordinary Git ancestry checks used by forward promotion callers.
    assert not history.qualify_absence(repo, root, tip, base_lookup_failed=False)


def test_absence_cap_boundary_and_malformed_walk(tmp_path, monkeypatch):
    repo = repository(tmp_path / "repo")
    tip = commit(repo, "root")
    base = "f" * 40
    monkeypatch.setattr(history, "MAX_ABSENCE_COMMITS", 1)
    assert history.qualify_absence(repo, base, tip, base_lookup_failed=True)
    original = history.history_git

    def malformed(repository, args, *, data=b""):
        if args[0] == "rev-list":
            return subprocess.CompletedProcess(args, 0, b"not-an-object-id\n", b"")
        return original(repository, args, data=data)

    monkeypatch.setattr(history, "history_git", malformed)
    assert not history.qualify_absence(repo, base, tip, base_lookup_failed=True)


@pytest.mark.parametrize("base,tip", [("A" * 40, "b" * 40), ("b" * 40, "b" * 40), (None, "b" * 40)])
def test_invalid_or_identical_oids_are_rejected(tmp_path, base, tip):
    assert not history.qualify_absence(tmp_path, base, tip, base_lookup_failed=False)
