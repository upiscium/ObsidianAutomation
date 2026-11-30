"""Run just the shipped publisher workflow's post-validation shell, over file-only Git.

Real before/after commits and ref movement; only the push return/fault and the
observer executable are probes. test_316_publication_chain runs the real observer.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
from textwrap import dedent

import pytest


WORKFLOW = Path(__file__).resolve().parents[1] / "examples/gitea/public-projection.yml"
START = '          after="$(git -C "$core_dir" rev-parse HEAD)"'


@pytest.mark.parametrize("enabled,changed,send,observer_rc,dispatch,rc", [
    (False, True, "ok", 0, None, 0),
    (True, True, "ok", 0, "push_returned", 0),
    (True, True, "ok", 2, "push_returned", 0),
    (True, True, "competitor_first", 0, "push_returned", 0),
    (True, True, "error_before", 1, "push_error", 31),
    (True, True, "error_after", 0, "push_error", 31),
    (True, False, "ok", 0, "not_sent", 0),
])
def test_shipped_publish_exit_and_optional_observation(tmp_path, enabled, changed, send, observer_rc, dispatch, rc):
    source = WORKFLOW.read_text()
    assert source.count(START) == 1
    suffix = dedent(START + source.split(START)[1])
    assert suffix.rstrip().endswith('exit "$push_rc"')

    core, remote, tools = (tmp_path / s for s in ("checkout", "remote.git", "bin"))
    core.mkdir()
    tools.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0",
           "GIT_AUTHOR_NAME": "fixture", "GIT_AUTHOR_EMAIL": "test@example.invalid",
           "GIT_COMMITTER_NAME": "fixture", "GIT_COMMITTER_EMAIL": "test@example.invalid"}

    def git(*args, cwd=core):
        return subprocess.run(["git", *args], cwd=cwd, env=env, text=True, capture_output=True,
                              timeout=10, check=True).stdout.strip()

    git("init", "--bare", "-b", "main", str(remote))
    git("init", "-b", "main")
    git("commit", "--allow-empty", "-m", "before")
    git("remote", "add", "origin", remote.as_uri())
    git("push", "origin", "HEAD:main")
    before = git("rev-parse", "HEAD")
    if changed:
        git("commit", "--allow-empty", "-m", "candidate")  # the genuine publisher is tested separately
    candidate = git("rev-parse", "HEAD")
    if send == "competitor_first":
        git("push","origin","HEAD:refs/heads/main")

    # Record the actual env/argv/stdin *inside* the workflow's env -i.
    probe = tools / "python3"
    probe.write_text(f"#!{sys.executable} -I\n" + dedent(f"""\
        import json, os, sys
        with open({str(tmp_path / "calls")!r}, "a") as out:
            print(json.dumps([sys.argv[1:], dict(os.environ), sys.stdin.read()]), file=out)
        sys.exit({observer_rc})
    """))
    probe.chmod(0o700)
    # A real local push, or a simulated error just before/after it. Count every
    # call by the workflow; do not change dispatch or exit handling in the suffix.
    hook = r"""
git() {
    if [[ "$1" != -C || "$2" != "$core_dir" ]]; then return 96; fi
    if [[ "$3" == push ]]; then
        [[ $# == 5 && "$4" == origin && "$5" == HEAD:main ]] || return 97
        printf 'native-push\n' >> "$pushes"
        command git "$@" || return 98
        return 0
    fi
    if [[ "$3" == -c ]]; then
        [[ $# == 9 && "$4" == core.abbrev=40 && "$5" == push &&
           "$6" == --porcelain && "$7" == --no-follow-tags && "$8" == origin ]] || return 97
        [[ "${9:-}" == "${after}:refs/heads/main" ]] || return 97
        printf 'push\n' >> "$pushes"
        if [[ "$send" == error_before ]]; then return 31; fi
        command git -C "$core_dir" -c core.abbrev=40 push --porcelain --no-follow-tags \
            origin "${after}:refs/heads/main" || return 98
        if [[ "$send" == error_after ]]; then return 31; fi
        return 0
    fi
    command git "$@"
}
"""
    pushes, automation = tmp_path / "pushes", tmp_path / "automation"
    run_env = {**env, "PATH": f"{tools}:{env['PATH']}", "before": before, "after": candidate,
                "core_dir": str(core), "work_dir": str(tmp_path),
               "automation_dir": str(automation), "pushes": str(pushes), "send": send,
               "RECORD_PUBLIC_REF": "true" if enabled else "", "CORE_DEPLOY_KEY": "auth_canary",
               "GITHUB_TOKEN": "auth_canary", "SSH_AUTH_SOCK": "auth_canary",
               "GITHUB_REPOSITORY_ID": "316", "GITHUB_RUN_ID": "12345",
               "GITHUB_RUN_ATTEMPT": "2"}
    process = subprocess.run(["bash", "-euo", "pipefail", "-c", hook + suffix], cwd=tmp_path,
                             env=run_env, stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    assert process.returncode == rc
    expected_pushes = (["native-push"] if not enabled and changed else
                       ["push"] if enabled and changed else [])
    assert (pushes.read_text().splitlines() if pushes.exists() else []) == expected_pushes
    assert git("rev-parse", "refs/heads/main", cwd=remote) == (before if send == "error_before" else candidate)
    calls = tmp_path / "calls"
    if not enabled:
        assert not calls.exists()
        return
    (line,) = calls.read_text().splitlines()
    args, observed_env, observed_stdin = json.loads(line)
    assert args == ["-P", "-m", "obsidian_automation.github_publication_check",
                    "--checkout", str(core), "--policy", str(automation / "configs/public-export.example.toml"),
                    "--before", before, "--candidate", candidate, "--dispatch", dispatch,
                    "--dispatch-report"]
    assert observed_env["PYTHONPATH"] == str(automation / "src")
    assert set(observed_env) <= {"PATH", "PYTHONPATH", "GITHUB_REPOSITORY_ID", "GITHUB_RUN_ID",
                                 "GITHUB_RUN_ATTEMPT", "LC_CTYPE", "PYTHONNOUSERSITE"}
    assert observed_env.get("PYTHONNOUSERSITE","true") in ("true","1")
    assert observed_env["GITHUB_REPOSITORY_ID"] == "316"
    assert observed_env["GITHUB_RUN_ID"] == "12345"
    assert observed_env["GITHUB_RUN_ATTEMPT"] == "2"
    header = ["OA316-DISPATCH/1", "316", "12345", "2", before, candidate]
    assert observed_stdin.splitlines()[:6] == header
    assert observed_stdin.endswith("\n")
    if changed and send in {"ok", "error_after", "competitor_first"}:
        result = ("=\t"+candidate+":refs/heads/main\t[up to date]" if send=="competitor_first" else
                  " \t"+candidate+":refs/heads/main\t"+before+".."+candidate)
        assert observed_stdin.splitlines()[6:] == ["To "+remote.as_uri(),result,"Done"]
    else:
        assert observed_stdin.splitlines() == header
    assert not ({"CORE_DEPLOY_KEY", "GITHUB_TOKEN", "SSH_AUTH_SOCK"} & observed_env.keys())
    assert "auth_canary" not in observed_env.values()
