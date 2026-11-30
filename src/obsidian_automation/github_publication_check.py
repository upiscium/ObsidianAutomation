"""Optional publisher-side observation. Never pushes, retries, or runs the publisher.

The trusted Gitea job supplies its before/after SHAs and the disposition of its
one ordinary push. Only an independent read of the fixed public main ref can
establish a match. Attributing an update also requires a fast-forward dispatch
report for the same repository, run and attempt. A matching SHA alone gives no attribution.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import sys
import tempfile

from . import local_publication_preview as preview
from .github_publication_dispatch import MAX_REPORT_BYTES, PublisherAttempt
from .github_publication_status import RefCheck, is_oid
from .github_publication_status_file import record_ref_check

PUBLIC_CORE = "https://github.com/upiscium/ObsidianCore.git"
DISPATCH = ("not_sent", "push_returned", "push_error")


def observe_public_ref(checkout: Path, policy: Path, *, before: str, candidate: str, dispatch: str,
                       runner: PublisherAttempt | None = None, report: bytes = b"") -> RefCheck:
    if (not is_oid(before) or not is_oid(candidate) or dispatch not in DISPATCH
            or (dispatch == "not_sent") != (before == candidate)):
        raise ValueError("inconsistent_publication_attempt")
    with tempfile.TemporaryDirectory(prefix="public-ref-check-") as temp:
        home = Path(temp)
        env = preview._git_env(home, fixture=False)
        env["GIT_OPTIONAL_LOCKS"] = "0"
        # No inherited push credentials, Git config, remote aliases, workspace
        # config or worktree discovery for the independent HTTPS read.
        env["GIT_CEILING_DIRECTORIES"] = str(home.parent)
        prepared = preview._candidate_sha(checkout, before, env=env, policy_path=policy)
        if prepared != (None if dispatch == "not_sent" else candidate):
            raise ValueError("unexpected_publisher_candidate")
        at = datetime.now(timezone.utc)
        try:
            if dispatch == "not_sent":
                outcome = ("no_change" if preview._remote_head(PUBLIC_CORE, env=env, cwd=home) == before
                           else "ref_mismatch")
            elif preview.readback_candidate(PUBLIC_CORE, state=home, env=env, before=before,
                                            candidate=candidate, local_core=checkout):
                outcome = "matched_after_error" if dispatch == "push_error" else "matched"
            else:
                outcome = "ref_mismatch"
        except (preview.PreviewError, OSError):
            outcome = "unavailable"
        if runner is None:
            return RefCheck(at, candidate, outcome)
        effect = runner.compare(report, before=before, candidate=candidate, dispatch=dispatch, outcome=outcome)
        return RefCheck(at, candidate, outcome, runner.key, effect)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--before", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--dispatch", choices=DISPATCH, required=True)
    parser.add_argument("--dispatch-report", action="store_true",
                        help="Compare the private send report on stdin with this Actions attempt; never send from here.")
    args = parser.parse_args(argv)
    try:
        runner = PublisherAttempt.from_runner(os.environ) if args.dispatch_report else None
        report = sys.stdin.buffer.read(MAX_REPORT_BYTES+1) if args.dispatch_report else b""
        event = observe_public_ref(args.checkout, args.policy, before=args.before, candidate=args.candidate,
                                   dispatch=args.dispatch, runner=runner, report=report)
        record_ref_check(event)
    except (ValueError, OSError, KeyError, preview.PreviewError):
        print("public_ref_check_not_recorded", file=sys.stderr)
        return 2
    print("public_ref_check=" + event.outcome + "; publisher_run_effect=" + event.run_effect)
    # This code reports the check only, not the disposition of the original push.
    return 0 if event.outcome in ("matched", "matched_after_error", "no_change") else 1


if __name__ == "__main__":
    raise SystemExit(main())
