"""Local, read-only evidence about the history of one immutable, fetched Core tip."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess

# A cap on *negative* evidence only. Normal forward promotions still use
# Git's ancestry predicate and never need to enumerate a long history.
MAX_ABSENCE_COMMITS = 4096
_OID = re.compile(rb"[0-9a-f]{40}")


def history_git(repository: Path, args: list[str], *, data: bytes = b"",
                configured_graph: bool = False) -> subprocess.CompletedProcess:
    """Use only local objects. Evidence about immutable parents must not use a substituted graph."""
    options = ["-c", "advice.graftFileDeprecated=false"]
    if configured_graph:
        env = os.environ.copy()  # retain the writer's original Git view as a separate veto
    else:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_GRAFT_FILE=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        options += ["--no-replace-objects", "-c", "core.commitGraph=false"]
    env.update(GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0",
               GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    return subprocess.run(
        ["git", *options, *args], cwd=repository, env=env, input=data,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=10,
    )


def qualify_absence(repository: Path, base: str, tip: str, *, base_lookup_failed: bool) -> bool:
    """Called only after a planner refusal, under the same lock. Never authorizes a plan.

    A missing object in a cache is not proof about a branch, nor is a bare
    merge-base exit 1 in a shallow clone. Require an exhausted walk of the
    pinned tip. Operational errors, truncated walks and contradictions are unknown.
    """
    if not all(type(s) is str and re.fullmatch(r"[0-9a-f]{40}", s) for s in (base, tip)) or base == tip:
        return False
    try:
        lookup = history_git(repository, ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
                             data=base.encode() + b"\n")
        expected = base.encode() + (b" missing\n" if base_lookup_failed else b" commit\n")
        if lookup.returncode != 0 or lookup.stderr or lookup.stdout != expected:
            return False
        shallow = history_git(repository, ["rev-parse", "--is-shallow-repository"])
        if shallow.returncode != 0 or shallow.stderr or shallow.stdout != b"false\n":
            return False
        walk = history_git(repository, ["rev-list", "--no-abbrev-commit", f"--max-count={MAX_ABSENCE_COMMITS + 1}",
                                        tip, "--"])
    except (OSError, subprocess.TimeoutExpired):
        return False
    if (walk.returncode != 0 or walk.stderr or not walk.stdout.endswith(b"\n")
            or len(walk.stdout) > MAX_ABSENCE_COMMITS * 41):
        return False
    commits = walk.stdout[:-1].split(b"\n")
    return (commits[0] == tip.encode() and len(commits) == len(set(commits))
            and all(_OID.fullmatch(s) for s in commits) and base.encode() not in commits)
