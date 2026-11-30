import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from obsidian_automation.publication_writer_credential import (
    CORE_URL, ProfileError, read_profile,
)


TOKEN = "private-test-token"
USERNAME = "x-access-token"


def profile_bytes(**overrides):
    data = {
        "version": 1, "endpoint": CORE_URL, "ref": "refs/heads/main",
        "username": USERNAME, "token": TOKEN,
    }
    data.update(overrides)
    return json.dumps(data, separators=(",", ":")).encode()


def put_profile(tmp_path, raw=None, mode=0o600):
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    path = directory / "github-write.json"
    path.write_bytes(profile_bytes() if raw is None else raw)
    path.chmod(mode)
    return directory, path


def test_read_profile_returns_hidden_profile_and_raw_fingerprint(tmp_path):
    raw = profile_bytes()
    directory, _ = put_profile(tmp_path, raw)
    result = read_profile(directory)
    assert result.username == USERNAME
    assert result.token == TOKEN
    assert result.fingerprint == hashlib.sha256(raw).hexdigest()
    assert TOKEN not in repr(result)


@pytest.mark.parametrize("raw", [
    profile_bytes(version=True),
    profile_bytes(ref="refs/heads/other"),
    profile_bytes(endpoint="https://example.com/repo.git"),
    profile_bytes(extra="no"),
    b'{"version":1,"version":1}',
    profile_bytes(token="bad\nvalue"),
])
def test_rejects_malformed_or_unexpected_profile(tmp_path, raw):
    directory, _ = put_profile(tmp_path, raw)
    with pytest.raises(ProfileError) as exc:
        read_profile(directory)
    assert TOKEN not in repr(exc.value)


@pytest.mark.parametrize("mode", [0o644, 0o444, 0o777])
def test_rejects_insecure_file_mode(tmp_path, mode):
    directory, _ = put_profile(tmp_path, mode=mode)
    with pytest.raises(ProfileError):
        read_profile(directory)


def test_rejects_symlink_profile(tmp_path):
    directory, path = put_profile(tmp_path)
    path.unlink()
    path.symlink_to(tmp_path / "absent")
    with pytest.raises(ProfileError):
        read_profile(directory)


def test_rejects_symlink_directory_and_noncanonical_directory(tmp_path):
    directory, _ = put_profile(tmp_path)
    link = tmp_path / "directory-link"
    link.symlink_to(directory, target_is_directory=True)
    with pytest.raises(ProfileError):
        read_profile(link)
    with pytest.raises(ProfileError):
        read_profile(tmp_path / "private" / ".." / "private")


def test_rejects_hardlinked_profile(tmp_path):
    directory, path = put_profile(tmp_path)
    os.link(path, tmp_path / "second-link")
    with pytest.raises(ProfileError):
        read_profile(directory)


def test_rejects_oversized_profile(tmp_path):
    directory, _ = put_profile(tmp_path, b" " * 4097)
    with pytest.raises(ProfileError):
        read_profile(directory)


def invoke(directory, fingerprint, operation="get", query=None):
    source = Path(__file__).parents[1] / "src/obsidian_automation/publication_writer_credential.py"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "OA511_WRITE_DIR": str(directory),
        "OA511_WRITE_FINGERPRINT": fingerprint,
    }
    return subprocess.run(
        [sys.executable, "-I", "-B", str(source), operation],
        input=query or b"", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env, check=False,
    )


QUERY = b"protocol=https\nhost=github.com\npath=upiscium/ObsidianCore.git\n\n"


def test_helper_get_requires_pin_and_emits_credentials(tmp_path):
    raw = profile_bytes()
    directory, _ = put_profile(tmp_path, raw)
    result = invoke(directory, hashlib.sha256(raw).hexdigest(), query=QUERY)
    assert result.returncode == 0
    assert result.stdout == f"username={USERNAME}\npassword={TOKEN}\n\n".encode()
    assert not result.stderr
    wrong = invoke(directory, "0" * 64, query=QUERY)
    assert wrong.returncode != 0
    assert wrong.stdout == b""
    assert TOKEN.encode() not in wrong.stderr


def test_helper_rejects_rotated_profile_with_old_fingerprint(tmp_path):
    original = profile_bytes()
    directory, path = put_profile(tmp_path, original)
    old_fingerprint = hashlib.sha256(original).hexdigest()
    rotated = profile_bytes(token="rotated-test-token")
    path.write_bytes(rotated)
    path.chmod(0o600)
    result = invoke(directory, old_fingerprint, query=QUERY)
    assert result.returncode != 0
    assert result.stdout == b""
    assert TOKEN.encode() not in result.stderr
    assert b"rotated-test-token" not in result.stderr


@pytest.mark.parametrize("query", [
    b"protocol=https\nhost=github.com\npath=elsewhere\n\n",
    b"protocol=https\nhost=github.com\npath=upiscium/ObsidianCore.git\nusername=other\n\n",
    b"protocol=https\nprotocol=https\nhost=github.com\npath=upiscium/ObsidianCore.git\n\n",
])
def test_helper_rejects_malicious_queries(tmp_path, query):
    raw = profile_bytes()
    directory, _ = put_profile(tmp_path, raw)
    result = invoke(directory, hashlib.sha256(raw).hexdigest(), query=query)
    assert result.returncode != 0
    assert result.stdout == b""
    assert TOKEN.encode() not in result.stderr


@pytest.mark.parametrize("operation", ["store", "erase"])
def test_store_and_erase_never_persist(tmp_path, operation):
    directory, path = put_profile(tmp_path)
    before = path.read_bytes()
    result = invoke(directory, "", operation=operation)
    assert result.returncode == 0
    assert path.read_bytes() == before
