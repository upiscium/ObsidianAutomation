"""Read-only smart HTTPS acquisition of the exact private main attested by B2.

Only the Git subprocess doing an upload-pack read may request the separate
reader credential. Never give its environment to checkout, Core or Node.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import shlex
import ssl
import stat
import sys
from typing import Callable

from . import local_publication_preview as lp
from . import publication_reader_credential as credential
from .b2_publication_origin import B2Origin
from .publication_gitea_origin import api_for_clone, matches_origin
from .publication_node_sandbox import runtime_path


@dataclass(frozen=True, slots=True, repr=False)
class ReaderAccess:
    directory: Path  # dedicated enrolled reader, never the B2 writer's connections.json
    ca_file: Path = Path("/etc/ssl/certs/ca-certificates.crt")


class PrivateSource:
    def __init__(self, origin: B2Origin, url: str, access: ReaderAccess,
                 *, admission: Callable[[], None], private_states: tuple[Path, ...]):
        self.origin, self.url, self.access, self.admission = origin, url, access, admission
        directory = access.directory
        if (api_for_clone(url) is None or sha256(url.encode()).hexdigest() != origin.endpoint_sha256
                or not directory.is_absolute() or directory.resolve() != directory):
            raise lp.PreviewError("reader_origin_mismatch")
        # No credential file may be inside anything mounted into validation
        # or part of either job's state, even if left there by an operator.
        for path in private_states:
            if path.resolve().is_relative_to(directory) or directory.is_relative_to(path.resolve()):
                raise lp.PreviewError("reader_state_overlap")
        for system in (Path("/usr"), Path("/nix"), Path("/proc"), Path("/dev"), Path("/sys")):
            if any(p.resolve().is_relative_to(system) or system.is_relative_to(p.resolve())
                   for p in (directory, *private_states)):
                raise lp.PreviewError("reader_state_overlap")
        if os.geteuid() == 0:
            raise lp.PreviewError("nonroot_reader_required")
        try:
            # No fallback to inherited PATH, helpers, trust overrides or an
            # unsandboxed validator. Runtime absence alone cannot make a plan.
            for exe in ("git", "node", "bwrap", "setpriv"):
                runtime_path(exe)
            ca = access.ca_file
            info = ca.stat()
            if (not ca.is_absolute() or ca != ca.resolve(strict=True) or not stat.S_ISREG(info.st_mode)
                    or info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022):
                raise ValueError
            self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            self.tls.load_verify_locations(cafile=str(ca))
        except (OSError, ValueError, RuntimeError):
            raise lp.PreviewError("reader_runtime_unavailable") from None
        self.fingerprint = self._profile().fingerprint

    def _profile(self):
        try:
            return credential.read_profile(self.access.directory, repository_id=self.origin.repository_id,
                                           endpoint_sha256=self.origin.endpoint_sha256)
        except credential.ProfileError:
            raise lp.PreviewError("reader_credential_unavailable") from None

    def _metadata(self) -> None:
        self.admission()
        p = self._profile()
        if p.fingerprint != self.fingerprint:
            raise lp.PreviewError("reader_credential_changed")
        auth = "Basic " + base64.b64encode((p.username+":"+p.token).encode("ascii")).decode("ascii")
        if not matches_origin(self.url, self.origin.repository_id, self.origin.source_sha,
                              authorization=auth, pull_only=True, tls_context=self.tls):
            raise lp.PreviewError("reader_origin_unverified")

    def _environment(self, directory: Path) -> dict[str,str]:
        # Independent allowlist; even the public transport's configuration
        # is not a source of credentials, proxy, CA trust or URL rewrites.
        env = {"LANG":"C","GIT_NO_REPLACE_OBJECTS":"1","GIT_LFS_SKIP_SMUDGE":"1"}
        helper = "!" + shlex.join([sys.executable, "-I", "-B", str(Path(credential.__file__).resolve())])
        options = (("credential.helper",""), ("credential.helper",helper), ("credential.useHttpPath","true"),
                   ("http.followRedirects","false"), ("http.sslVerify","true"), ("http.sslCAInfo",str(self.access.ca_file)),
                   ("http.proxy",""), ("core.hooksPath","/dev/null"), ("fetch.fsckObjects","true"))
        env.update(PATH="/usr/bin:/bin", HOME=str(directory), XDG_CONFIG_HOME=str(directory),
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_COUNT=str(len(options)),
                   GIT_CEILING_DIRECTORIES=str(directory.parent),
                   GIT_ALLOW_PROTOCOL="https", GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/bin/false",
                   OA511_READ_DIR=str(self.access.directory), OA511_READ_URL=self.url,
                   OA511_READ_FINGERPRINT=self.fingerprint, OA511_READ_REPO_ID=str(self.origin.repository_id))
        for i,(key,val) in enumerate(options):
            env[f"GIT_CONFIG_KEY_{i}"]=key
            env[f"GIT_CONFIG_VALUE_{i}"]=val
        return env

    def verify_tip(self, scratch: Path) -> None:
        # Observe repo identity, permissions and ref independently of Git.
        self._metadata()
        expected = self.origin.source_sha+"\trefs/heads/main\n"
        if lp._git(["ls-remote","--exit-code",self.url,"refs/heads/main"], env=self._environment(scratch),
                   cwd=scratch, preserve_output=True) != expected:
            raise lp.PreviewError("snapshot_ref_mismatch")
        self.admission()

    def acquire(self, scratch: Path) -> Path:
        """Fetch only main without checkout/hooks/submodules; materialize it without the credential."""
        self.verify_tip(scratch)
        store = scratch/"source"
        plain = {"PATH":"/usr/bin:/bin","HOME":str(scratch),"GIT_ALLOW_PROTOCOL":"",
                 "GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null","GIT_NO_REPLACE_OBJECTS":"1",
                 "GIT_CONFIG_COUNT":"1","GIT_CONFIG_KEY_0":"core.hooksPath","GIT_CONFIG_VALUE_0":"/dev/null"}
        lp._git(["init","--quiet","--initial-branch=main","--template=",str(store)], env=plain, cwd=scratch)
        lp._git(["fetch","--no-tags","--depth=1","--no-recurse-submodules","--no-auto-maintenance",
                 "--no-write-fetch-head", self.url,"refs/heads/main:refs/oa511/source"], env=self._environment(scratch), cwd=store)
        if lp._git(["rev-parse","--verify","refs/oa511/source^{commit}"], env=plain, cwd=store) != self.origin.source_sha:
            raise lp.PreviewError("fetched_snapshot_mismatch")
        # Catch repo replacement (even with the identical Git tree/commit),
        # ref movement, credential rotation, or superseded B2 before Node.
        self.verify_tip(scratch)
        lp._git(["checkout","--quiet","--detach",self.origin.source_sha], env=plain, cwd=store)
        if (lp._git(["rev-parse","HEAD"], env=plain, cwd=store) != self.origin.source_sha
                or lp._git(["status","--porcelain"], env=plain, cwd=store)
                or lp._git(["remote"], env=plain, cwd=store)):
            raise lp.PreviewError("snapshot_checkout_mismatch")
        return store
