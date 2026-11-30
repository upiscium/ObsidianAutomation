"""Tests for the isolated publication reader credential helper."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from obsidian_automation.publication_reader_credential import (
    ProfileError, _credential_input, _endpoint, read_profile,
)
from obsidian_automation import publication_reader_credential as helper


class ReaderCredentialTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name) / "profile"
        self.directory.mkdir(mode=0o700)
        os.chmod(self.directory, 0o700)
        self.url = "https://git.example.test:8443/prefix/repo.git"
        self.endpoint = hashlib.sha256(self.url.encode()).hexdigest()

    def tearDown(self):
        self.temp.cleanup()

    def write(self, value, mode=0o600):
        path = self.directory / "gitea-read.json"
        path.write_text(json.dumps(value, separators=(",", ":")), encoding="utf-8")
        os.chmod(path, mode)
        return path

    def profile_data(self):
        return {"version": 1, "repository_id": 42, "endpoint_sha256": self.endpoint,
                "username": "reader", "token": "synthetic-token"}

    def test_reads_exact_profile_and_fingerprint(self):
        path = self.write(self.profile_data())
        profile = read_profile(self.directory, repository_id=42,
                               endpoint_sha256=self.endpoint)
        self.assertEqual(profile.username, "reader")
        self.assertEqual(profile.token, "synthetic-token")
        self.assertEqual(profile.fingerprint, hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertNotIn("synthetic-token", repr(profile))

    def test_rejects_wrong_pin_and_duplicate_or_extra_keys(self):
        self.write(self.profile_data())
        with self.assertRaises(ProfileError):
            read_profile(self.directory, repository_id=41, endpoint_sha256=self.endpoint)
        (self.directory / "gitea-read.json").write_text(
            '{"version":1,"version":1}', encoding="utf-8")
        os.chmod(self.directory / "gitea-read.json", 0o600)
        with self.assertRaises(ProfileError):
            read_profile(self.directory, repository_id=42, endpoint_sha256=self.endpoint)

    def test_rejects_symlink_and_permissive_file(self):
        path = self.write(self.profile_data(), 0o644)
        with self.assertRaises(ProfileError):
            read_profile(self.directory, repository_id=42, endpoint_sha256=self.endpoint)
        path.unlink()
        path.symlink_to("missing")
        with self.assertRaises(ProfileError):
            read_profile(self.directory, repository_id=42, endpoint_sha256=self.endpoint)

    def test_endpoint_and_protocol_exactness(self):
        host, path = _endpoint(self.url)
        self.assertEqual((host, path), ("git.example.test:8443", "prefix/repo.git"))
        self.assertEqual(_credential_input(
            b"protocol=https\nhost=git.example.test:8443\npath=prefix/repo.git\n\n",
            host, path), None)
        for raw in (b"protocol=https\nhost=other\npath=prefix/repo.git\n\n",
                    b"protocol=https\nprotocol=https\nhost=x\npath=y\n\n",
                    b"protocol=https\nhost=git.example.test:8443\npath=/prefix/repo.git\n\n"):
            with self.assertRaises(ValueError):
                _credential_input(raw, host, path)

    def test_standalone_helper_scope_rotation_and_no_persistence(self):
        path=self.write(self.profile_data())
        initial=path.read_bytes()
        env={"OA511_READ_URL":self.url, "OA511_READ_REPO_ID":"42", "OA511_READ_DIR":str(self.directory),
             "OA511_READ_FINGERPRINT":hashlib.sha256(initial).hexdigest()}
        request=b"protocol=https\nhost=git.example.test:8443\npath=prefix/repo.git\n\n"
        def run(op, raw):
            return subprocess.run([sys.executable,"-I","-B",helper.__file__,op],env=env,
                                  input=raw,capture_output=True,timeout=3)
        ok=run("get",request)
        assert (ok.returncode,ok.stdout,ok.stderr)==(0,b"username=reader\npassword=synthetic-token\n\n",b"")
        for raw in (request.replace(b"https",b"http"), request.replace(b"8443",b"443"),
                    request.replace(b"repo.git",b"other.git"), request.replace(b"path=",b"username=other\npath=")):
            p=run("get",raw)
            assert p.returncode!=0 and not p.stdout and not p.stderr
        for op in ("store","erase"):
            p=run(op,request)
            assert not (p.returncode or p.stdout or p.stderr)
        assert list(self.directory.iterdir())==[path] and path.read_bytes()==initial
        path.write_bytes(initial+b"\n")
        p=run("get",request)
        assert p.returncode!=0 and not p.stdout and not p.stderr


if __name__ == "__main__":
    unittest.main()
