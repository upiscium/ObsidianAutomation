"""Read-only, exact-origin checks for the publication Gitea repository."""
from __future__ import annotations

import http.client
import json
import re
import ssl
import urllib.error
import urllib.request
from urllib.parse import urlsplit


def api_for_clone(url: str) -> str | None:
    """Return the API path for the one canonical private clone URL."""
    try:
        if type(url) is not str:
            return None
        parsed = urlsplit(url)
        host, port = parsed.hostname, parsed.port
        if (parsed.scheme != "https" or not host or len(host) > 253
                or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                           for label in host.split("."))
                or (port is not None and not 1 <= port <= 65535)
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or url != f"https://{host}{(':'+str(port)) if port else ''}{parsed.path}"
                or not parsed.path.endswith(".git")):
            return None
        parts = parsed.path.removeprefix("/").removesuffix(".git").split("/")
        if (len(parts) < 2 or any(not re.fullmatch(r"[A-Za-z0-9_-]+", p) for p in parts)
                or parts[-2:] != ["upiscium", "ObsidianVault"]):
            return None
        prefix = "/".join(parts[:-2])
        return (f"https://{parsed.netloc}/" +
                "/".join(([prefix] if prefix else []) +
                         ["api", "v1", "repos", "upiscium", "ObsidianVault"]))
    except (ValueError, TypeError):
        return None


def matches_origin(url: str, repository_id: int, source_sha: str | None, *,
                   authorization: str, pull_only: bool = False,
                   tls_context: ssl.SSLContext | None = None) -> bool:
    """Confirm exact repository/branch metadata; optionally enforce reader-only access."""
    if (type(repository_id) is not int or not 1 <= repository_id <= 2**63 - 1
            or (source_sha is not None and (type(source_sha) is not str
            or not re.fullmatch(r"[0-9a-f]{40}", source_sha) or set(source_sha) == {"0"}))
            or type(authorization) is not str or not authorization
            or any(ord(c) < 32 or ord(c) > 126 for c in authorization)
            or type(pull_only) is not bool or (tls_context is not None and (
                tls_context.verify_mode != ssl.CERT_REQUIRED or not tls_context.check_hostname))):
        return False
    api = api_for_clone(url)
    if api is None:
        return False
    try:
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect(),
            *([urllib.request.HTTPSHandler(context=tls_context)] if tls_context else []))

        def no_duplicates(pairs):
            result = {}
            for key, item in pairs:
                if key in result:
                    raise ValueError("duplicate_json_key")
                result[key] = item
            return result

        def get_json(endpoint):
            req = urllib.request.Request(endpoint, headers={
                "Authorization": authorization, "Accept": "application/json"})
            with opener.open(req, timeout=8) as response:
                lengths = response.headers.get_all("Content-Length", [])
                if (response.status != 200 or response.headers.get_content_type()
                        not in ("application/json", "application/vnd.gitea+json")
                        or len(lengths) > 1 or (lengths and (
                            not re.fullmatch(r"[0-9]{1,5}", lengths[0])
                            or int(lengths[0]) > 65536
                            or response.headers.get("Transfer-Encoding")))):
                    return None
                raw = response.read(65537)
                if len(raw) > 65536 or (lengths and len(raw) != int(lengths[0])):
                    return None
            return json.loads(raw.decode("utf-8"), object_pairs_hook=no_duplicates)

        repo = get_json(api)
        if (type(repo) is not dict or repo.get("private") is not True
                or type(repo.get("id")) is not int or repo["id"] != repository_id
                or repo.get("full_name") != "upiscium/ObsidianVault"
                or repo.get("clone_url") != url or repo.get("default_branch") != "main"):
            return False
        if pull_only:
            perms = repo.get("permissions")
            if (type(perms) is not dict or perms.get("pull") is not True
                    or perms.get("push") is not False or perms.get("admin") is not False):
                return False
        if source_sha is not None:
            branch = get_json(api + "/branches/main")
            if (type(branch) is not dict or branch.get("name") != "main"
                    or type(branch.get("commit")) is not dict
                    or branch["commit"].get("id") != source_sha):
                return False
        return True
    except (OSError, ValueError, KeyError, TypeError, UnicodeError,
            RecursionError, http.client.HTTPException, urllib.error.URLError):
        return False
