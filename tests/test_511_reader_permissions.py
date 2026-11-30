"""Synthetic checks for Gitea reader permission enforcement."""
import json
from email.message import Message
from unittest.mock import patch

from obsidian_automation import publication_gitea_origin as origin


class Response:
    status = 200

    def __init__(self, data):
        self.data = json.dumps(data).encode()
        self.headers = Message()
        self.headers["Content-Type"] = "application/json"
        self.headers["Content-Length"] = str(len(self.data))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, size=-1):
        return self.data[:size]


class Opener:
    def __init__(self, repo):
        self.repo = repo
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        return Response(self.repo)


BASE = {
    "id": 42,
    "full_name": "upiscium/ObsidianVault",
    "private": True,
    "clone_url": "https://gitea.example/upiscium/ObsidianVault.git",
    "default_branch": "main",
}


def check(repo):
    opener = Opener(repo)
    with patch.object(origin.urllib.request, "build_opener", return_value=opener):
        result = origin.matches_origin(BASE["clone_url"], 42, None,
                                       authorization="token test", pull_only=True)
    assert len(opener.requests) == 1
    return result


def test_explicit_pull_only_permissions_are_accepted():
    assert check({**BASE, "permissions": {"pull": True, "push": False, "admin": False}})


def test_missing_or_nonboolean_permissions_are_rejected():
    assert not check(BASE)
    for value in (None, 1, "true"):
        assert not check({**BASE, "permissions": {
            "pull": value, "push": False, "admin": False}})


def test_contradictory_permissions_are_rejected():
    for permissions in (
        {"pull": False, "push": False, "admin": False},
        {"pull": True, "push": True, "admin": False},
        {"pull": True, "push": False, "admin": True},
    ):
        assert not check({**BASE, "permissions": permissions})


def test_invalid_inputs_are_rejected_before_network():
    for url, repo_id, sha, authorization in (
        ("http://gitea.example/upiscium/ObsidianVault.git", 42, None, "token x"),
        (BASE["clone_url"], True, None, "token x"),
        (BASE["clone_url"], 42, "0" * 40, "token x"),
        (BASE["clone_url"], 42, None, "token\nx"),
    ):
        assert not origin.matches_origin(url, repo_id, sha,
                                        authorization=authorization, pull_only=True)
