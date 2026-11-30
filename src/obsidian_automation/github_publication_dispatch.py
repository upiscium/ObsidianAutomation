"""Correlate one trusted publisher's Git send report with its Actions execution.

The report is supplied on stdin from the private job, not from the public ref or HTTP.
Neither the receipt nor an Actions ID by itself attests to the remote state.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
import re

from .github_publication_status import is_oid

MAX_REPORT_BYTES = 4096
_IDS = ("GITHUB_REPOSITORY_ID", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")
_NUMBER = re.compile(r"[1-9][0-9]{0,18}\Z")
_DESTINATIONS = (b"To git@github.com:upiscium/ObsidianCore.git", b"To github.com:upiscium/ObsidianCore.git")


@dataclass(frozen=True, repr=False)
class PublisherAttempt:
    repository: str
    run: str
    attempt: str

    def __post_init__(self):
        if not all(type(v) is str and _NUMBER.fullmatch(v) and int(v) < 2**63
                   for v in (self.repository,self.run,self.attempt)):
            raise ValueError("invalid_publisher_execution")

    @classmethod
    def from_runner(cls, env: Mapping[str, str]) -> PublisherAttempt | None:
        try:
            return cls(*(env.get(k, "") for k in _IDS))
        except ValueError:
            return None

    def _ids(self) -> bytes:
        return f"{self.repository}\n{self.run}\n{self.attempt}\n".encode("ascii")

    @property
    def key(self) -> str:
        # Fixed trusted Gitea instance/workflow and public destination. This is
        # a private join key, not an authorization token or the B2 snapshot ID.
        return sha256(b"OA316/public-core/main/publisher-attempt/v1\0"+self._ids()).hexdigest()

    def compare(self, report: bytes, *, before: str, candidate: str, dispatch: str, outcome: str) -> str:
        if type(report) is not bytes or len(report) > MAX_REPORT_BYTES or not is_oid(before) or not is_oid(candidate):
            return "unconfirmed"
        header = b"OA316-DISPATCH/1\n"+self._ids()+before.encode()+b"\n"+candidate.encode()+b"\n"
        if not report.startswith(header):
            return "unconfirmed"
        reply = report[len(header):]
        if before == candidate:
            return ("not_sent" if dispatch == "not_sent" and not reply
                    and outcome in ("no_change", "ref_mismatch", "unavailable") else "unconfirmed")
        if dispatch != "push_returned" or outcome != "matched":
            return "unconfirmed"
        # Git --porcelain, LC_ALL=C, core.abbrev=40, ONE exact non-force
        # refspec. A zero exit also covers '=' (already present); an ambiguous
        # return, other endpoint, partial, abbreviated or multi-ref reply is
        # not evidence that *this* sender advanced the public ref.
        lines = reply.split(b"\n")
        if len(lines) != 4 or lines[0] not in _DESTINATIONS or lines[2:] != [b"Done", b""]:
            return "unconfirmed"
        refspec = b"\t"+candidate.encode()+b":refs/heads/main\t"
        if lines[1] == b" "+refspec+before.encode()+b".."+candidate.encode():
            return "verified_advance"
        if lines[1] == b"="+refspec+b"[up to date]":
            return "already_present"
        return "unconfirmed"
