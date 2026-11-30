from __future__ import annotations

import hashlib
import json
from email.message import Message

import pytest

from obsidian_automation import snapshot_setup
from obsidian_automation.snapshot_setup import SetupStore
from test_snapshot_setup import sample


class Response:
    status = 200

    def __init__(self, body):
        self.body = body
        self.headers = Message()
        self.headers["Content-Type"] = "application/json"
        self.headers["Content-Length"] = str(len(body))

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def read(self, count):
        return self.body[:count]


class Opener:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def open(self, request, timeout):
        assert timeout == 8
        self.requests.append(request)
        return next(self.responses)


def _json(value):
    return Response(json.dumps(value).encode())


def _setup(tmp_path, monkeypatch):
    value = sample()
    value["git_url"] = "https://git.invalid/gitea/upiscium/ObsidianVault.git"
    value["branch"] = "main"
    store = SetupStore(tmp_path, probe=lambda _: True, obscure=lambda _: "encoded")
    assert store.save(value, probed=True)
    generation = store.generation()
    return store, generation, value


def test_observe_publisher_origin_exact_repo_and_main(tmp_path, monkeypatch):
    store, generation, value = _setup(tmp_path, monkeypatch)
    sha = "a" * 40
    repo = {"id": 123, "private": True, "full_name": "upiscium/ObsidianVault",
            "clone_url": value["git_url"], "default_branch": "main"}
    opener = Opener([_json(repo), _json({"name": "main", "commit": {"id": sha}})])
    monkeypatch.setattr(snapshot_setup.urllib.request, "build_opener",
                        lambda *_: opener)
    assert snapshot_setup.observe_publisher_origin(
        store, generation=generation, repository_id=123, source_sha=sha
    ) == hashlib.sha256(value["git_url"].encode()).hexdigest()
    assert len(opener.requests) == 2
    assert all(request.get_header("Authorization") == "token GIT-PRIVATE"
               for request in opener.requests)
    assert opener.requests[0].full_url.endswith(
        "/gitea/api/v1/repos/upiscium/ObsidianVault")
    assert opener.requests[1].full_url.endswith(
        "/gitea/api/v1/repos/upiscium/ObsidianVault/branches/main")


def test_observe_metadata_only_skips_branch_request(tmp_path, monkeypatch):
    store, generation, value = _setup(tmp_path, monkeypatch)
    repo = {"id": 123, "private": True, "full_name": "upiscium/ObsidianVault",
            "clone_url": value["git_url"], "default_branch": "main"}
    opener = Opener([_json(repo)])
    monkeypatch.setattr(snapshot_setup.urllib.request, "build_opener",
                        lambda *_: opener)
    assert snapshot_setup.observe_publisher_origin(
        store, generation=generation, repository_id=123, source_sha=None
    ) == hashlib.sha256(value["git_url"].encode()).hexdigest()
    assert len(opener.requests) == 1
    assert opener.requests[0].full_url.endswith(
        "/gitea/api/v1/repos/upiscium/ObsidianVault")


@pytest.mark.parametrize("source_sha", ["", "0" * 40, "not-a-sha"])
def test_invalid_source_sha_is_not_metadata_only(tmp_path, monkeypatch, source_sha):
    store, generation, _ = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(snapshot_setup.urllib.request, "build_opener",
                        lambda *_: pytest.fail("network must not be opened"))
    assert snapshot_setup.observe_publisher_origin(
        store, generation=generation, repository_id=123,
        source_sha=source_sha) is None


@pytest.mark.parametrize("repository_id", [True, 0, -1, 2**63])
def test_observe_rejects_invalid_pinned_id_before_network(tmp_path, monkeypatch,
                                                          repository_id):
    store, generation, _ = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(snapshot_setup.urllib.request, "build_opener",
                        lambda *_: pytest.fail("network must not be opened"))
    assert snapshot_setup.observe_publisher_origin(
        store, generation=generation, repository_id=repository_id,
        source_sha="a" * 40) is None


def test_observe_rejects_wrong_branch_commit(tmp_path, monkeypatch):
    store, generation, value = _setup(tmp_path, monkeypatch)
    repo = {"id": 123, "private": True, "full_name": "upiscium/ObsidianVault",
            "clone_url": value["git_url"], "default_branch": "main"}
    opener = Opener([_json(repo), _json({"name": "main", "commit": {"id": "b" * 40}})])
    monkeypatch.setattr(snapshot_setup.urllib.request, "build_opener",
                        lambda *_: opener)
    assert snapshot_setup.observe_publisher_origin(
        store, generation=generation, repository_id=123,
        source_sha="a" * 40) is None


@pytest.mark.parametrize("change", [
    {"id": True}, {"id": 1.0}, {"id": 2}, {"full_name": "other/ObsidianVault"},
    {"private": False}, {"default_branch": "release"}, {"clone_url": "https://else.invalid/upiscium/ObsidianVault.git"},
])
def test_numeric_identity_and_all_repository_pins_are_required(tmp_path, monkeypatch, change):
    store, gen, value = _setup(tmp_path,monkeypatch)
    repo = {"id":1, "private":True, "full_name":"upiscium/ObsidianVault",
            "default_branch":"main", "clone_url":value["git_url"], **change}
    opener = Opener([_json(repo)])
    monkeypatch.setattr(snapshot_setup.urllib.request,"build_opener",lambda *_:opener)
    assert snapshot_setup.observe_publisher_origin(store,generation=gen,repository_id=1,source_sha=None) is None


@pytest.mark.parametrize("fault", ["duplicate-key","short","double-length","oversize","wrong-type","wrong-status",
                                  "wrong-branch","rotated"])
def test_unqualified_remote_read_cannot_issue_origin(tmp_path, monkeypatch, fault):
    store, gen, value = _setup(tmp_path,monkeypatch)
    repo = {"id":7,"private":True,"full_name":"upiscium/ObsidianVault","default_branch":"main",
            "clone_url":value["git_url"]}
    raw=json.dumps(repo).encode()
    response=Response(raw.replace(b'"id": 7', b'"id": 7,"id": 7') if fault=="duplicate-key" else
                      raw+b" "*65536 if fault=="oversize" else raw)
    if fault=="short":
        response.headers.replace_header("Content-Length",str(len(raw)+1))
    elif fault=="double-length":
        response.headers.add_header("Content-Length",str(len(raw)))
    elif fault=="wrong-type":
        response.headers.replace_header("Content-Type","text/html")
    elif fault=="wrong-status":
        response.status=206
    branch=_json({"name":"other" if fault=="wrong-branch" else "main", "commit":{"id":"a"*40}})
    opener=Opener([response,branch])
    if fault=="rotated":
        values=iter([gen,"e"*64])
        monkeypatch.setattr(store,"generation",lambda:next(values))
    monkeypatch.setattr(snapshot_setup.urllib.request,"build_opener",lambda *_:opener)
    assert snapshot_setup.observe_publisher_origin(store,generation=gen,repository_id=7,source_sha="a"*40) is None
