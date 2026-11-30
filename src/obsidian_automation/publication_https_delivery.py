"""Explicit HTTPS delivery of a previously isolated, B2-bound publication plan.

No scheduler or automatic retry. A saved intent consumes this run's attempt,
even when the server may have committed and its acknowledgment was lost.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import shlex
import ssl
import stat
import sys
import tempfile

from . import b2_publication as handoff
from . import local_publication_preview as lp
from . import local_publication_delivery as delivery
from . import publication_writer_credential as credential
from .publication_https_source import PrivateSource, ReaderAccess
from .publication_node_sandbox import runtime_path


@dataclass(frozen=True, repr=False)
class WriterAccess:
    directory: Path
    ca_file: Path = Path("/etc/ssl/certs/ca-certificates.crt")


@dataclass(frozen=True, repr=False)
class HttpsDeliveryConfig:
    preview: lp.PreviewConfig
    b2_state: Path
    run_id: str
    repository_id: int
    reader: ReaderAccess
    writer: WriterAccess
    enabled: bool = False


def _environment(home: Path, access: WriterAccess, fingerprint: str | None = None):
    """New allowlist, not inherited preview/checkout configuration or credentials."""
    options = [
        ("credential.helper", ""), ("credential.useHttpPath", "true"),
        ("http.followRedirects", "false"), ("http.sslVerify", "true"),
        ("http.sslCAInfo", str(access.ca_file)), ("http.proxy", ""),
        ("core.hooksPath", "/dev/null"), ("core.abbrev", "40"),
        ("fetch.fsckObjects", "true"), ("push.followTags", "false"),
        ("push.recurseSubmodules", "no"), ("maintenance.auto", "false"),
    ]
    env = dict(PATH="/usr/bin:/bin", HOME=str(home), XDG_CONFIG_HOME=str(home),
               LANG="C", LC_ALL="C", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
               GIT_ALLOW_PROTOCOL="https", GIT_NO_REPLACE_OBJECTS="1", GIT_LFS_SKIP_SMUDGE="1",
               GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/bin/false")
    if fingerprint is not None:
        helper = "!" + shlex.join([sys.executable, "-I", "-B", str(Path(credential.__file__).resolve())])
        options.append(("credential.helper", helper))
        env.update(OA511_WRITE_DIR=str(access.directory), OA511_WRITE_FINGERPRINT=fingerprint)
    env["GIT_CONFIG_COUNT"] = str(len(options))
    for i, (key, value) in enumerate(options):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = key, value
    return env


def _check_access(config):
    p, w = config.preview, config.writer
    if (not config.enabled or p.allow_file_fixture or p.core_url != credential.CORE_URL
            or os.geteuid() == 0):
        raise delivery.DeliveryError("https_delivery_disabled")
    handoff._separate_states(config.b2_state, p.state_dir)
    for path in (p.state_dir, config.b2_state, w.directory, config.reader.directory):
        if not path.is_absolute() or path.resolve(strict=True) != path:
            raise delivery.DeliveryError("unsafe_delivery_path")
    # Neither enrollment can be inside any state, checkout, or sandbox runtime.
    protected = (p.state_dir, config.b2_state, config.reader.directory,
                 Path("/usr"), Path("/nix"), Path("/proc"), Path("/dev"), Path("/sys"))
    if any(w.directory.is_relative_to(x) or x.is_relative_to(w.directory) for x in protected):
        raise delivery.DeliveryError("writer_state_overlap")
    try:
        runtime_path("git")
        ca = w.ca_file
        info = ca.stat()
        if (not ca.is_absolute() or ca.resolve(strict=True) != ca or not stat.S_ISREG(info.st_mode)
                or info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022):
            raise ValueError()
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.load_verify_locations(cafile=str(ca))
        return credential.read_profile(w.directory).fingerprint
    except (OSError, ValueError, RuntimeError):
        raise delivery.DeliveryError("writer_enrollment_unavailable") from None


@contextlib.contextmanager
def _lock(state, name):
    fd = os.open(state/name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        s = os.fstat(fd)
        if (not stat.S_ISREG(s.st_mode) or s.st_uid != os.geteuid()
                or stat.S_IMODE(s.st_mode) != 0o600 or s.st_nlink != 1):
            raise delivery.DeliveryError("unsafe_delivery_lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise delivery.DeliveryError("delivery_busy") from None
        yield
    finally:
        os.close(fd)


def _bound(config, origin):
    state = config.preview.state_dir
    handoff._received(state, origin)
    record = handoff._record(state/"b2-handoffs"/origin.run_id/"candidate.json")
    bound = handoff._plan(state, origin, record["core_before_sha"],
                          record["policy_sha256"], config.preview.publisher_revision)
    if (handoff._canonical(record) != handoff._canonical(bound.fields())
            or bound.policy_sha256 != lp._policy_sha(config.preview.policy_path)):
        raise delivery.DeliveryError("candidate_binding_changed")
    return bound


def _existing(folder, fields):
    """No network and no repair, including after an incomplete or failed attempt."""
    handoff._private_dir(folder)
    if handoff._record(folder/"intent.json") != {**fields, "status": "started"}:
        raise delivery.DeliveryError("invalid_delivery_receipt")
    if (folder/"reconcile.json").exists() or (folder/"reconcile.json").is_symlink():
        raise delivery.DeliveryError("invalid_delivery_receipt")
    try:
        result = handoff._record(folder/"result.json")
    except FileNotFoundError:
        return delivery._result_from(fields, "unknown")
    status = result.get("status")
    expected = {**fields, "status": status}
    if status == "published_verified" and fields["candidate_sha"] is not None:
        expected.update(handoff.HTTPS_UPDATE)
    elif status not in ("unknown", "blocked_conflict") and not (
            status == "no_changes_verified" and fields["candidate_sha"] is None):
        raise delivery.DeliveryError("invalid_delivery_receipt")
    if result != expected:
        raise delivery.DeliveryError("invalid_delivery_receipt")
    return delivery._result_from(fields, {
        "published_verified": "already_published_verified",
        "no_changes_verified": "already_no_changes_verified",
    }.get(status, status), attributed=status == "published_verified")


def deliver_https(config: HttpsDeliveryConfig) -> delivery.DeliveryResult:
    """One non-force HTTPS push; acceptance AND fresh anonymous ref/tree required.

    The caller must first receive and prepare the named B2 run with the isolated
    reader path. Delivery never executes checkout or repository-owned Node code.
    """
    fingerprint = _check_access(config)
    p, state = config.preview, config.preview.state_dir
    handoff._private_dir(state)
    pins = dict(run_id=config.run_id, repository_id=config.repository_id,
                endpoint_sha256=sha256(p.source_url.encode()).hexdigest())
    origin = handoff.require_origin(config.b2_state, **pins)

    def admit():
        if handoff.require_origin(config.b2_state, **pins) != origin:
            raise delivery.DeliveryError("b2_origin_changed")
        handoff._received(state, origin)
        if credential.read_profile(config.writer.directory).fingerprint != fingerprint:
            raise delivery.DeliveryError("writer_enrollment_changed")

    with _lock(state, "delivery.lock"), _lock(state, "publisher.lock"):
        bound = _bound(config, origin)
        fields = handoff.https_delivery_fields(bound)
        deliveries = state/"deliveries"
        deliveries.mkdir(mode=0o700, exist_ok=True)
        handoff._private_dir(deliveries)
        folder = deliveries/origin.run_id
        if folder.exists() or folder.is_symlink():
            return _existing(folder, fields)
        source = PrivateSource(origin, p.source_url, config.reader, admission=admit,
                               private_states=(config.b2_state, state, config.writer.directory))
        with tempfile.TemporaryDirectory(prefix=".https-delivery-", dir=state) as name:
            scratch = Path(name)
            plain = _environment(scratch, config.writer)
            run = state/"runs"/bound.run_key
            lp._check_reader_validation(run, origin.source_sha, bound.core_before_sha)
            lp._cached(state/"receipts"/(bound.run_key+".json"), run, source=origin.source_sha,
                       core=bound.core_before_sha, policy=bound.policy_sha256,
                       revision=bound.publisher_revision, key=bound.run_key, env=plain)
            source.verify_tip(scratch)
            # The credentialed Git process runs ONLY in a new bare store. Never
            # read local config, hooks, filters, remotes or worktree from Node.
            store = scratch/"send.git"
            lp._git(["init", "--bare", "--quiet", "--template=", str(store)], cwd=scratch, env=plain)
            local = {**plain, "GIT_ALLOW_PROTOCOL": "file"}
            tip = bound.candidate_sha or bound.core_before_sha
            lp._git(["fetch", "--no-tags", "--no-recurse-submodules", "--no-auto-maintenance",
                     "--no-write-fetch-head", (run/"core").as_uri(), f"{tip}:refs/oa511/candidate"],
                    cwd=store, env=local)
            if (lp._git(["rev-parse", "refs/oa511/candidate^{commit}"], cwd=store, env=plain) != tip
                    or lp._git(["rev-parse", f"{tip}^{{tree}}"], cwd=store, env=plain)
                    != lp._git(["rev-parse", f"{tip}^{{tree}}"], cwd=run/"core", env=plain)):
                raise delivery.DeliveryError("send_object_changed")
            if bound.candidate_sha and lp._git(["rev-list", "--parents", "-1", tip], cwd=store, env=plain).split() != [
                    tip, bound.core_before_sha]:
                raise delivery.DeliveryError("send_ancestry_changed")
            admit()
            folder.mkdir(mode=0o700)
            handoff._store_once(folder/"intent.json", {**fields, "status": "started"})
            try:
                if lp._remote_head(p.core_url, env=plain, cwd=scratch) != bound.core_before_sha:
                    return delivery._result_saved(folder, fields, "blocked_conflict")
                source.verify_tip(scratch)
                admit()
                if lp._policy_sha(p.policy_path) != bound.policy_sha256:
                    return delivery._result_saved(folder, fields, "unknown")
                if bound.candidate_sha is None:
                    return delivery._result_saved(folder, fields, "no_changes_verified")
                try:
                    output = lp._git(
                        ["push", "--porcelain", "--no-verify", "--no-follow-tags", "--recurse-submodules=no",
                         p.core_url, f"{tip}:refs/heads/main"], cwd=store,
                        env=_environment(scratch, config.writer, fingerprint), preserve_output=True)
                    accepted = output == (
                        f"To {p.core_url}\n \t{tip}:refs/heads/main\t{bound.core_before_sha}..{tip}\nDone\n")
                except lp.PreviewError:
                    accepted = False
                # Not the credentialed process's local tracking ref. A new bare
                # clone, new connection, no helper and no enrollment env.
                verified = delivery._readback(p.core_url, state=scratch, env=plain,
                                             before=bound.core_before_sha, candidate=tip, local_core=store)
                admit()
                if accepted and verified:
                    handoff._store_once(folder/"result.json", {
                        **fields, "status": "published_verified", **handoff.HTTPS_UPDATE})
                    return delivery._result_from(fields, "published_verified", attributed=True)
            except (OSError, ValueError, lp.PreviewError):
                pass
            return delivery._result_saved(folder, fields, "unknown")
