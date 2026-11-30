"""Zero-network #337 fixtures, including the inherited REST TLS fallback."""
from collections import deque
from copy import deepcopy
from datetime import date, datetime, timezone
from email.message import Message
from http.client import HTTPResponse
import io
import json
import ssl
import urllib.error
import urllib.request

import pytest

from obsidian_automation.github_daily_empty_repository import EmptyAwareDailyClient, EmptyRepositoryUnconfirmed
from obsidian_automation.github_daily_source_route import _pinned_source_client, collect_fresh_verified_routes
from obsidian_automation.github_project_watcher import GitHubAPIHTTPError, GitHubClient, WatcherConfig


ROUTE = "/repos/owner/project/commits?since=2026-01-01T15%3A00%3A00Z&until=2026-01-02T15%3A00%3A00Z"
PAGE = ROUTE + "&per_page=100&page=1"
EMPTY = {"data": {"repository": {
    "id": "R_fixture", "nameWithOwner": "owner/project", "createdAt": "2020-01-01T00:00:00Z",
    "isLocked": False, "isEmpty": True, "defaultBranchRef": None,
}}}


class RejectedBody(io.BytesIO):
    def read(self, *args):
        pytest.fail("rejected HTTP response body was read")


class Response(io.BytesIO):
    status = 200

    def __init__(self, url, value, headers=None):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        super().__init__(body)
        self.url = url
        self.headers = Message()
        if headers is None:
            headers = {"Content-Length": str(len(body))}
        for key, val in headers.items():
            for item in (val if isinstance(val, list) else [val]):
                self.headers[key] = item

    def geturl(self):
        return self.url

    def read(self, limit=-1):
        assert limit > 0
        return super().read(limit)


def http_observation(value, *, short=False, extra_headers=b""):
    body = json.dumps(value).encode()
    declared = len(body) + (10 if short else 0)
    wire = (f"HTTP/1.1 200 OK\r\nContent-Length: {declared}\r\n".encode()
            + extra_headers + b"\r\n" + body)

    class Socket:
        def makefile(self, mode):
            assert mode == "rb"
            return io.BytesIO(wire)

    response = HTTPResponse(Socket())
    response.begin()
    return response


@pytest.fixture
def fixture(monkeypatch):
    sequence, requests, rejected = deque(), [], []

    class Opener:
        def open(self, request, timeout):
            requests.append(request)
            assert timeout == 15
            assert request.get_header("Authorization") == "Bearer synthetic"
            value = sequence.popleft()
            if type(value) is int:
                stream = RejectedBody(b"arbitrary remote body")
                rejected.append(stream)
                raise urllib.error.HTTPError(request.full_url, value, "ignored", {}, stream)
            if isinstance(value, Exception):
                raise value
            if isinstance(value, HTTPResponse):
                value.url = request.full_url
                return value
            if isinstance(value, tuple) and len(value) == 2:
                return Response(request.full_url, value[0], value[1])
            return Response(request.full_url, value)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: Opener())
    yield EmptyAwareDailyClient(token="synthetic"), sequence, requests
    assert all(stream.closed for stream in rejected)
    assert not sequence


@pytest.mark.parametrize("fallback", [False, True])
def test_verified_empty_uses_three_fixed_observations_only(fixture, fallback):
    client, seq, requests = fixture
    if fallback:
        seq.append(urllib.error.URLError(ssl.SSLEOFError("TLS EOF")))
    seq.extend((409, EMPTY, [], EMPTY))
    assert client._paged(ROUTE) == []
    assert [request.full_url.removeprefix("https://api.github.com") for request in requests] == (
        [PAGE] * (2 if fallback else 1)
        + ["/graphql", "/repos/owner/project/branches?per_page=1", "/graphql"]
    )
    for request in (requests[-3], requests[-1]):
        body = json.loads(request.data)
        assert request.get_method() == "POST"
        assert body["query"].startswith("query ") and "mutation" not in body["query"]
        assert body["variables"] == {"owner": "owner", "name": "project"}
    assert requests[-2].get_method() == "GET"


@pytest.mark.parametrize("short_at", [0, 1, 2, None],
                         ids=["first_identity", "branches", "second_identity", "complete"])
def test_whole_http_observations_required(fixture, short_at):
    client, seq, requests = fixture
    observations = (EMPTY, [], EMPTY)
    expected = len(observations) if short_at is None else short_at + 1
    seq.append(409)
    for i, value in enumerate(observations[:expected]):
        # Even on premature EOF the received bytes alone are *valid JSON*
        # and would pass all semantic checks. Use the real stdlib reader.
        seq.append(http_observation(value, short=i == short_at))
    if short_at is None:
        assert client._request_json(PAGE) == []
    else:
        with pytest.raises(EmptyRepositoryUnconfirmed, match="^PENDING:probe_incomplete$"):
            client._request_json(PAGE)
    assert len(requests) == 1 + expected


@pytest.mark.parametrize("headers", [
    {},
    {"Content-Length": ["2", "2"]},
    {"Content-Length": "2, 2"},
    {"Content-Length": "2x"},
    {"Content-Length": "+2"},
    {"Content-Length": "0"},
    {"Content-Length": "02"},
    {"Content-Length": "2\N{NO-BREAK SPACE}"},
    {"Content-Length": "9" * 100},
    {"Content-Length": "8193"},
    {"Transfer-Encoding": "chunked"},
    {"Content-Length": "2", "Transfer-Encoding": "chunked"},
    {"Content-Length": "2", "Content-Range": "bytes 0-1/2"},
    {"Content-Length": "2", "Content-Encoding": "gzip"},
    {"Content-Length": "2", "Content-Encoding": ["identity", "identity"]},
])
def test_ambiguous_or_unbounded_probe_headers_stay_pending(fixture, headers):
    client, seq, _ = fixture
    seq.extend((409, (b"{}", headers)))
    with pytest.raises(EmptyRepositoryUnconfirmed, match="PENDING:probe_framing_unconfirmed"):
        client._request_json(PAGE)


def test_empty_branch_page_with_link_is_not_a_complete_listing(fixture):
    client, seq, requests = fixture
    seq.extend((409, EMPTY, (b"[]", {"Content-Length": "2", "Link": '</other>; rel="next"'})))
    with pytest.raises(EmptyRepositoryUnconfirmed, match="^PENDING:branch_listing_unconfirmed$"):
        client._request_json(PAGE)
    assert len(requests) == 3


def test_malformed_header_block_does_not_authorize_empty(fixture):
    client, seq, _ = fixture
    seq.extend((409, EMPTY, http_observation([], extra_headers=b"invalid field line\r\n")))
    with pytest.raises(EmptyRepositoryUnconfirmed, match="^PENDING:probe_framing_unconfirmed$"):
        client._request_json(PAGE)


@pytest.mark.parametrize(("changes", "reason"), [
    ({"isEmpty": False}, "repository_not_stably_empty"),
    ({"isEmpty": 1}, "repository_not_stably_empty"),
    ({"isLocked": True}, "repository_not_stably_empty"),
    ({"defaultBranchRef": {"name": "main"}}, "repository_not_stably_empty"),
    ({"createdAt": "invalid"}, "creation_time_unconfirmed"),
    ({"nameWithOwner": "owner/renamed"}, "repository_identity_unconfirmed"),
    ({"id": ""}, "repository_identity_unconfirmed"),
])
def test_metadata_conflict_is_never_success(fixture, changes, reason):
    client, seq, _ = fixture
    response = deepcopy(EMPTY)
    response["data"]["repository"].update(changes)
    seq.extend((409, response))
    with pytest.raises(EmptyRepositoryUnconfirmed, match=reason):
        client._request_json(PAGE)


def test_new_repo_initialization_is_pending(fixture):
    client, seq, _ = fixture
    response = deepcopy(EMPTY)
    response["data"]["repository"]["createdAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    seq.extend((409, response))
    with pytest.raises(EmptyRepositoryUnconfirmed, match="PENDING:repository_initializing"):
        client._request_json(PAGE)


@pytest.mark.parametrize(("changed", "reason"), [
    ("branch", "PENDING:repository_changed"),
    ("first_commit", "PENDING:repository_not_stably_empty"),
    ("replacement", "PENDING:repository_changed"),
    ("creation", "PENDING:repository_changed"),
    ("rename", "BLOCKED:repository_identity_unconfirmed"),
])
def test_concurrent_changes_do_not_become_empty(fixture, changed, reason):
    client, seq, _ = fixture
    seq.extend((409, EMPTY))
    if changed == "branch":
        seq.append([{"name": "main"}])
    else:
        later = deepcopy(EMPTY)
        later["data"]["repository"].update({
            "first_commit": {"isEmpty": False},
            "replacement": {"id": "R_new"},
            "creation": {"createdAt": "2019-01-01T00:00:00Z"},
            "rename": {"nameWithOwner": "owner/other"},
        }[changed])
        seq.extend(([], later))
    with pytest.raises(EmptyRepositoryUnconfirmed, match=f"^{reason}$"):
        client._request_json(PAGE)


@pytest.mark.parametrize("where", ["commits", "graphql", "branches"])
@pytest.mark.parametrize(("status", "verdict"), [(403, "BLOCKED"), (404, "BLOCKED"), (429, "PENDING"), (503, "PENDING")])
def test_inaccessible_or_unstable_repo_is_not_empty(fixture, where, status, verdict):
    client, seq, _ = fixture
    if where != "commits":
        seq.append(409)
    if where == "branches":
        seq.append(EMPTY)
    seq.append(status)
    with pytest.raises(EmptyRepositoryUnconfirmed) as failure:
        client._request_json(PAGE)
    assert failure.value.disposition == verdict


@pytest.mark.parametrize("path", [
    PAGE.replace("commits?", "issues?"), PAGE.removesuffix("page=1") + "page=2",
    PAGE.replace("since=", "sha="), "/repos/owner/project/pulls/1/commits?per_page=100&page=1",
])
def test_other_409_routes_never_request_proof(fixture, path):
    client, seq, requests = fixture
    seq.append(409)
    with pytest.raises(EmptyRepositoryUnconfirmed, match="BLOCKED:unexpected_conflict_route"):
        client._request_json(path)
    assert len(requests) == 1


@pytest.mark.parametrize("body", [
    {"errors": [], **EMPTY}, {"data": {"repository": None}}, b"bad-json", b"x" * 8193,
    b'{"data":{},"data":{}}', urllib.error.URLError("synthetic"),
])
def test_graphql_partial_or_failed_observation_is_not_accepted(fixture, body):
    client, seq, _ = fixture
    seq.extend((409, body))
    with pytest.raises(EmptyRepositoryUnconfirmed):
        client._request_json(PAGE)


def test_opt_in_only_and_ordinary_pages_are_unchanged(fixture):
    client, seq, requests = fixture
    assert _pinned_source_client(client) is client
    assert not isinstance(_pinned_source_client(GitHubClient(token="synthetic")), EmptyAwareDailyClient)
    seq.append([{"sha": "abc"}])
    assert client._paged(ROUTE) == [{"sha": "abc"}]
    assert len(requests) == 1
    with pytest.raises(EmptyRepositoryUnconfirmed, match="authentication_required"):
        EmptyAwareDailyClient(token="")


@pytest.mark.parametrize("mode", ["ordinary_v2", "qualified", "incomplete"])
def test_fresh_collection_only_substitutes_a_qualified_commit_page(fixture, tmp_path, mode):
    client, seq, requests = fixture
    vault = tmp_path / "vault"
    note = vault / "10-Project" / "Fixture" / "Fixture.md"
    note.parent.mkdir(parents=True)
    fixture_bytes = b"---\ntype: project\nstatus: running\ngithub_repo: owner/project\ngithub_watch: true\n---\n"
    note.write_bytes(fixture_bytes)
    state = tmp_path / "state.sqlite3"
    config = WatcherConfig(vault_root=vault, state_db=state)
    issue = {
        "number": 7, "created_at": "2026-01-02T01:00:00Z", "updated_at": "2026-01-02T01:00:00Z",
        "title": "Initial issue", "body": "", "html_url": "https://github.com/owner/project/issues/7",
        "state": "open", "user": {"login": "fixture"},
    }
    seq.extend(([issue], [], [], [], 409))
    if mode == "ordinary_v2":
        client = GitHubClient(token="synthetic")
    else:
        seq.extend((EMPTY, http_observation([], short=mode == "incomplete")))
        if mode == "qualified":
            seq.append(EMPTY)

    def collect():
        return collect_fresh_verified_routes(
            config, target_date=date(2026, 1, 2), client=client,
            explicit_historical_reconfirmation=True,
        )

    if mode == "ordinary_v2":
        with pytest.raises(GitHubAPIHTTPError) as refused:
            collect()
        assert refused.value.status == 409
        assert len(requests) == 5  # No compatibility probe at all.
    elif mode == "incomplete":
        with pytest.raises(EmptyRepositoryUnconfirmed, match="^PENDING:probe_incomplete$"):
            collect()
        assert len(requests) == 7
    else:
        result = collect()
        assert [(e.kind, e.number) for e in result.evidence.events] == [("issue_created", 7)]
        assert result.evidence.repositories == ("owner/project",)
        assert len(requests) == 8
    assert not state.exists()
    assert note.read_bytes() == fixture_bytes
