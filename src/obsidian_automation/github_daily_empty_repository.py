"""Opt-in Daily v2 empty-repository compatibility. Not selected by production.

A commits 409 is not an empty list. Require two independent, matching GitHub
Repository.isEmpty observations around an authenticated branches list, and
only substitute the first default-branch commits page, never other events.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.message import Message
import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from .github_daily_source_route import DailySourceRouteError, _NeverRedirect, _PinnedGitHubClient
from .github_project_watcher import GitHubAPIHTTPError, GitHubProjectWatcherError


_BASE = "https://api.github.com"
_REPO = re.compile(r"/repos/([A-Za-z0-9-]{1,39})/([A-Za-z0-9_.-]{1,100})/commits")
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_QUERY = (
    "query EmptyDailyRepository($owner:String!,$name:String!){"
    "repository(owner:$owner,name:$name){id nameWithOwner createdAt "
    "isLocked isEmpty defaultBranchRef{name}}}"
)
_PROBE_BYTES = 8192
_INITIALIZATION_WINDOW = timedelta(minutes=5)
_DECIMAL_LENGTH = re.compile(r"[1-9][0-9]{0,3}")


class EmptyRepositoryUnconfirmed(DailySourceRouteError):
    def __init__(self, disposition: str, reason: str):
        self.disposition = disposition
        self.reason = reason
        super().__init__(f"{disposition}:{reason}")


def _http_failure(status: int) -> EmptyRepositoryUnconfirmed:
    if status in (401, 403, 404):
        return EmptyRepositoryUnconfirmed("BLOCKED", "repository_inaccessible")
    if status == 429:
        return EmptyRepositoryUnconfirmed("PENDING", "rate_limited")
    return EmptyRepositoryUnconfirmed("PENDING", "github_state_unconfirmed")


def _first_commits_page(path: str) -> tuple[str, str] | None:
    route, _, query = path.partition("?")
    match = _REPO.fullmatch(route)
    if not match or match[2] in (".", "..") or len(query) > 200:
        return None
    try:
        params = urllib.parse.parse_qs(query, strict_parsing=True, max_num_fields=4)
        if (set(params) != {"since", "until", "per_page", "page"}
                or params["per_page"] != ["100"] or params["page"] != ["1"]):
            return None
        start, end = params["since"][0], params["until"][0]
        if not _STAMP.fullmatch(start) or not _STAMP.fullmatch(end):
            return None
        if datetime.fromisoformat(end) - datetime.fromisoformat(start) != timedelta(days=1):
            return None
    except ValueError:
        return None
    return match[1], match[2]


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _proof_length(headers: Message, *, branches: bool) -> int:
    """Qualify the opt-in proof, not ordinary Collector responses."""
    lengths = headers.get_all("Content-Length", [])
    codings = headers.get_all("Content-Encoding", [])
    if (headers.defects or len(lengths) != 1 or headers.get_all("Transfer-Encoding")
            or headers.get_all("Content-Range")
            or (codings and (len(codings) != 1 or codings[0].strip(" \t").lower() != "identity"))):
        raise EmptyRepositoryUnconfirmed("PENDING", "probe_framing_unconfirmed")
    length = lengths[0].strip(" \t")
    if not _DECIMAL_LENGTH.fullmatch(length) or int(length) > _PROBE_BYTES:
        raise EmptyRepositoryUnconfirmed("PENDING", "probe_framing_unconfirmed")
    if branches and headers.get_all("Link"):
        # A page that advertises pagination cannot attest an empty branch
        # listing. Never follow a URL supplied as part of this proof.
        raise EmptyRepositoryUnconfirmed("PENDING", "branch_listing_unconfirmed")
    return int(length)


class EmptyAwareDailyClient(_PinnedGitHubClient):
    """Pass explicitly as the v2 collector's client. Ordinary callers are unchanged."""

    def __init__(self, *, token: str, timeout_seconds: int = 15):
        if not isinstance(token, str) or not token.strip():
            raise EmptyRepositoryUnconfirmed("BLOCKED", "authentication_required")
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 30:
            raise ValueError("probe timeout must be in [1, 30] seconds")
        super().__init__(api_base=_BASE, token=token, timeout_seconds=timeout_seconds)

    def _probe(self, owner: str, name: str, *, branches: bool = False) -> object:
        # Only internal fixed routes; never take a Location or a URL from a
        # response. POST is a fixed GraphQL *query*, not a mutation.
        if not _REPO.fullmatch(f"/repos/{owner}/{name}/commits") or name in (".", ".."):
            raise EmptyRepositoryUnconfirmed("BLOCKED", "invalid_repository")
        if branches:
            path, data = f"/repos/{owner}/{name}/branches?per_page=1", None
        else:
            path = "/graphql"
            data = json.dumps({"query": _QUERY, "variables": {"owner": owner, "name": name}}).encode("utf-8")
        request = urllib.request.Request(_BASE + path, data=data, headers={
            "Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
            "User-Agent": "ObsidianAutomation-DailyEmptyProof",
            **({"Content-Type": "application/json"} if data is not None else {}),
        })
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NeverRedirect())
        try:
            with opener.open(request, timeout=self.timeout_seconds) as response:
                if response.status != 200 or response.geturl() != request.full_url:
                    raise EmptyRepositoryUnconfirmed("PENDING", "unexpected_probe_response")
                expected = _proof_length(response.headers, branches=branches)
                # HTTPResponse.read(n) can return a valid JSON prefix on
                # premature EOF instead of raising IncompleteRead.
                raw = response.read(expected + 1)
                if len(raw) != expected:
                    raise EmptyRepositoryUnconfirmed("PENDING", "probe_incomplete")
                return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        except urllib.error.HTTPError as exc:
            # In particular never read a 409, a redirect body or API error text.
            try:
                exc.close()
            except Exception:
                # As on the #335 primary/fallback routes, never expose text
                # supplied by a rejected response, even if closing it fails.
                raise EmptyRepositoryUnconfirmed("PENDING", "probe_unavailable") from None
            raise _http_failure(exc.code) from None
        except EmptyRepositoryUnconfirmed:
            raise
        except (ValueError, OSError, http.client.HTTPException, RecursionError):
            raise EmptyRepositoryUnconfirmed("PENDING", "probe_unavailable") from None

    def _empty_identity(self, owner: str, name: str) -> tuple[str, str]:
        value = self._probe(owner, name)
        # A 200 with GraphQL errors or partial/null data is not evidence.
        if not isinstance(value, dict) or "errors" in value or not isinstance(value.get("data"), dict):
            raise EmptyRepositoryUnconfirmed("PENDING", "repository_state_unavailable")
        repo = value["data"].get("repository")
        if (not isinstance(repo, dict) or repo.get("nameWithOwner") != f"{owner}/{name}"
                or not isinstance(repo.get("id"), str)
                or not re.fullmatch(r"[A-Za-z0-9_+/=-]{1,256}", repo["id"])):
            raise EmptyRepositoryUnconfirmed("BLOCKED", "repository_identity_unconfirmed")
        if (repo.get("isEmpty") is not True or repo.get("isLocked") is not False
                or repo.get("defaultBranchRef", False) is not None):
            raise EmptyRepositoryUnconfirmed("PENDING", "repository_not_stably_empty")
        created = repo.get("createdAt")
        try:
            if not isinstance(created, str) or not _STAMP.fullmatch(created):
                raise ValueError
            age = datetime.now(timezone.utc) - datetime.fromisoformat(created)
        except ValueError:
            raise EmptyRepositoryUnconfirmed("PENDING", "creation_time_unconfirmed") from None
        if age < _INITIALIZATION_WINDOW:
            raise EmptyRepositoryUnconfirmed("PENDING", "repository_initializing")
        return repo["id"], created

    def _request_json(self, path: str) -> object:
        try:
            return super()._request_json(path)
        except GitHubAPIHTTPError as exc:
            repo = _first_commits_page(path)
            if exc.status != 409:
                if repo:
                    raise _http_failure(exc.status) from None
                raise
            if repo is None or exc.path != path.partition("?")[0]:
                raise EmptyRepositoryUnconfirmed("BLOCKED", "unexpected_conflict_route") from None
        except (GitHubProjectWatcherError, OSError, http.client.HTTPException):
            if _first_commits_page(path) is None:
                raise
            raise EmptyRepositoryUnconfirmed("PENDING", "commits_unavailable") from None
        before = self._empty_identity(*repo)
        branches = self._probe(*repo, branches=True)
        if branches != [] or before != self._empty_identity(*repo):
            raise EmptyRepositoryUnconfirmed("PENDING", "repository_changed")
        return []
