"""Fail-closed Bubblewrap runner for the two approved ObsidianCore checks."""
from __future__ import annotations

import os
import errno
import stat
import subprocess
from pathlib import Path
from typing import Sequence

from .public_publish import CORE_TEST_DIR, CORE_VALIDATOR


class SandboxUnavailable(RuntimeError):
    """The required isolated validation could not be safely run."""


_TIMEOUT = 300


def _trusted(path: Path, *, executable: bool = False) -> Path:
    """Resolve a system path and reject writable/non-root-owned path components."""
    try:
        resolved = path.resolve(strict=True)
        candidates = [resolved, *resolved.parents, *path.parents]
        for item in candidates:
            info = item.stat()
            if info.st_uid != 0 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                raise SandboxUnavailable("untrusted runtime")
        info = resolved.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & (stat.S_ISUID | stat.S_ISGID)
                or (executable and not os.access(resolved, os.X_OK))):
            raise SandboxUnavailable("untrusted runtime")
        try:
            if os.getxattr(resolved, "security.capability"):
                raise SandboxUnavailable("untrusted runtime")
        except OSError as exc:
            if exc.errno not in (errno.ENODATA, errno.ENOTSUP):
                raise
        return resolved
    except (OSError, RuntimeError) as exc:
        if isinstance(exc, SandboxUnavailable):
            raise
        raise SandboxUnavailable("runtime unavailable") from None


def runtime_path(name: str) -> Path:
    if name not in ("git", "node", "bwrap", "setpriv"):
        raise SandboxUnavailable("unsupported runtime")
    return _trusted(Path("/usr/bin") / name, executable=True)


def _approved(repository: Path, args: Sequence[str]) -> tuple[str, ...]:
    if tuple(args) == (CORE_VALIDATOR,):
        relative = (CORE_VALIDATOR,)
    elif len(args) >= 2 and args[0] == "--test" and all(
        isinstance(item, str) for item in args[1:]
    ):
        relative = tuple(args[1:])
        if not relative:
            raise SandboxUnavailable("unsupported invocation")
    else:
        raise SandboxUnavailable("unsupported invocation")
    for name in relative:
        p = Path(name)
        if p.is_absolute() or ".." in p.parts or str(p) != name:
            raise SandboxUnavailable("unsupported invocation")
        if args[0] == "--test" and (
            p.parent.as_posix() != CORE_TEST_DIR or not name.endswith(".test.mjs")
        ):
            raise SandboxUnavailable("unsupported invocation")
        candidate = repository.joinpath(*p.parts)
        try:
            if candidate.resolve(strict=True) != candidate:
                raise SandboxUnavailable("unsafe checkout")
            if not candidate.is_file():
                raise SandboxUnavailable("unsafe checkout")
        except (OSError, RuntimeError) as exc:
            if isinstance(exc, SandboxUnavailable):
                raise
            raise SandboxUnavailable("unsafe checkout") from None
    return tuple(args)


def isolated_node(repository: Path, args: Sequence[str]) -> None:
    """Run a single approved validation in a read-only, networkless namespace."""
    if os.geteuid() == 0:
        raise SandboxUnavailable("non-root caller required")
    try:
        repo = repository.resolve(strict=True)
        if not repo.is_dir() or repo != repository or not (repo/".git").is_dir():
            raise SandboxUnavailable("unsafe checkout")
        approved = _approved(repo, args)
        # Fixed, reviewed system tools. A caller cannot substitute /bin/true
        # for the sandbox or supply an alternate program, bind, preload or PATH.
        node = runtime_path("node")
        if not node.is_relative_to("/usr/bin"):
            raise SandboxUnavailable("unsupported runtime")
        argv = [str(runtime_path("setpriv")), "--no-new-privs", "--",
                str(runtime_path("bwrap")), "--die-with-parent", "--new-session",
                "--unshare-all", "--unshare-user", "--disable-userns", "--cap-drop", "ALL",
                "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                "--dir", "/tmp/home", "--ro-bind", str(repo), "/core"]
        # Supported runtime is Debian-family, merged /usr. Nothing from the
        # host /etc, /proc, /run, /var, HOME, source or credential store is mounted.
        for name in ("/usr/bin", "/usr/lib", "/usr/lib64", "/usr/share/nodejs", "/usr/share/javascript"):
            p = Path(name)
            if p.exists():
                if p.resolve(strict=True) != p or p.stat().st_uid != 0 or p.stat().st_mode & 0o022:
                    raise SandboxUnavailable("untrusted runtime directory")
                argv.extend(("--ro-bind", name, name))
        for src in ("bin", "lib", "lib64"):
            if Path("/usr",src).exists():
                argv.extend(("--symlink", "usr/"+src, "/"+src))
        for key, val in (("PATH","/usr/bin:/bin"), ("LANG","C.UTF-8"), ("HOME","/tmp/home"),
                         ("GIT_ALLOW_PROTOCOL",""), ("GIT_CONFIG_GLOBAL","/dev/null"),
                         ("GIT_CONFIG_NOSYSTEM","1"), ("GIT_TERMINAL_PROMPT","0")):
            argv.extend(("--setenv",key,val))
        argv.extend(("--remount-ro", "/", "--chdir", "/core", "--", str(node), *approved))
        result = subprocess.run(argv, cwd="/", env={"PATH":"/usr/bin:/bin"}, close_fds=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=_TIMEOUT, check=False)
        if result.returncode:
            raise SandboxUnavailable("isolated validation failed")
    except subprocess.TimeoutExpired:
        raise SandboxUnavailable("validation timed out") from None
    except SandboxUnavailable:
        raise
    except (OSError, ValueError, KeyError) as exc:
        raise SandboxUnavailable("sandbox unavailable") from None
