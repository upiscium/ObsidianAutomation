from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

from .artifact_lifecycle import (
    ArtifactLifecycleError,
    _canonical_json_bytes,
    _decode_json_object,
    _read_exact_file,
    _require_safe_directory,
    _require_sha256,
    _store_immutable,
    _utc_now,
    load_review_record,
    parse_validation_record,
    sha256_bytes,
)
from .context_bundle import ContextBundle
from .evaluation_artifact import load_evaluation_record
from .generation_artifact import load_generation_record
from .semantic_objective import (
    DEEP_KNOWLEDGE,
    IDEA_DISCOVERY,
    PROJECT_ADOPTION,
    load_objective_candidate,
    load_objective_context,
    load_objective_generation,
)
from .execution_orchestrator import _parse_receipt
from .production_io import ProductionIOError, canonical_io_lock
from .production_orchestrator import parse_transport_request, parse_transport_result
from .webdav_create import (
    WebDAVCreateError,
    WebDAVTargetExists,
    conditional_create,
    ensure_collection,
    observe_remote,
    _read_password,
)


REQUEST_STAGE = "16-Human-Projection"
RESULT_STAGE = "17-Human-Projection-Result"
PROJECTION_ROOT = "04-AI"
RECORD_VERSION = 1
POST_REVIEW_BINDING_SUFFIX = ".projection-binding.json"
MAX_MARKDOWN_BYTES = 512 * 1024
MAX_REQUEST_BYTES = 768 * 1024
MAX_BATCH = 64

ROLE_NAMES = (
    "reader",
    "generator",
    "validator",
    "evaluator",
    "reviewer",
    "executor",
    "sync",
)

STAGE_FOLDERS = {
    "input": "00-Input",
    "context": "10-Context",
    "generation": "20-Generation",
    "validation": "30-Validation",
    "evaluation": "40-Evaluation",
    "review": "50-Review",
    "execution": "60-Execution",
    "transport": "70-Transport",
    "completed": "80-Completed",
    "failed": "90-Failed",
}
STAGE_STATUS = {
    "input": "selected",
    "context": "context_ready",
    "generation": "generated",
    "validation": "validated",
    "evaluation": "evaluated",
    "review": "awaiting_human_review",
    "execution": "executing",
    "transport": "transporting",
    "completed": "completed",
    "failed": "failed",
}
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class HumanProjectionError(ArtifactLifecycleError):
    """Raised when a human-facing AI projection is invalid or unsafe."""


class HumanProjectionConflict(HumanProjectionError):
    """Raised when a canonical AI projection path contains different bytes."""


class HumanProjectionSuppressed(HumanProjectionError):
    """This generation/path is fenced. No transport, success receipt or deletion occurred."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"rejected-generation publication {reason}")


@dataclass(frozen=True)
class ProjectionRequest:
    case_id: str
    stage: str
    source_kind: str
    source_sha256: str
    target_path: str
    content_sha256: str
    content: str
    created_at: str

    def to_json_bytes(self) -> bytes:
        return _canonical_json_bytes(
            {
                "record_version": RECORD_VERSION,
                "case_id": self.case_id,
                "stage": self.stage,
                "source_kind": self.source_kind,
                "source_sha256": self.source_sha256,
                "target_path": self.target_path,
                "content_sha256": self.content_sha256,
                "content": self.content,
                "created_at": self.created_at,
            }
        )


@dataclass(frozen=True)
class ProjectionResult:
    request_sha256: str
    target_path: str
    content_sha256: str
    result: str
    completed_at: str

    def to_json_bytes(self) -> bytes:
        return _canonical_json_bytes(
            {
                "record_version": RECORD_VERSION,
                "request_sha256": self.request_sha256,
                "target_path": self.target_path,
                "content_sha256": self.content_sha256,
                "result": self.result,
                "completed_at": self.completed_at,
            }
        )


@dataclass(frozen=True)
class PostReviewProjectionBinding:
    case_id: str
    review_projection_request_sha256: str
    evaluation_sha256: str
    mutation_sha256: str
    created_at: str

    def to_json_bytes(self) -> bytes:
        return _canonical_json_bytes(
            {
                "record_version": RECORD_VERSION,
                "case_id": self.case_id,
                "review_projection_request_sha256": self.review_projection_request_sha256,
                "evaluation_sha256": self.evaluation_sha256,
                "mutation_sha256": self.mutation_sha256,
                "created_at": self.created_at,
            }
        )


def projection_enabled(ai_root: Path) -> bool:
    path = ai_root.absolute() / REQUEST_STAGE
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise HumanProjectionError("human projection request root is unsafe")
    return True


def _case_id(value: str) -> str:
    return _require_sha256(value, label="ai_case_id")


def build_post_review_projection_binding(
    *,
    case_id: str,
    review_projection_request_sha256: str,
    evaluation_sha256: str,
    mutation_sha256: str,
    created_at: str,
) -> PostReviewProjectionBinding:
    binding = PostReviewProjectionBinding(
        case_id=_case_id(case_id),
        review_projection_request_sha256=_require_sha256(
            review_projection_request_sha256,
            label="review_projection_request_sha256",
        ),
        evaluation_sha256=_require_sha256(
            evaluation_sha256,
            label="projection binding evaluation_sha256",
        ),
        mutation_sha256=_require_sha256(
            mutation_sha256,
            label="projection binding mutation_sha256",
        ),
        created_at=created_at,
    )
    return parse_post_review_projection_binding(binding.to_json_bytes())


def parse_post_review_projection_binding(data: bytes) -> PostReviewProjectionBinding:
    value = _decode_json_object(data, label="post-review projection binding")
    required = {
        "record_version",
        "case_id",
        "review_projection_request_sha256",
        "evaluation_sha256",
        "mutation_sha256",
        "created_at",
    }
    if set(value) != required or value["record_version"] != RECORD_VERSION:
        raise HumanProjectionError(
            "post-review projection binding properties do not match contract"
        )
    created_at = value["created_at"]
    if not isinstance(created_at, str) or not created_at.endswith("Z"):
        raise HumanProjectionError(
            "post-review projection binding created_at is invalid"
        )
    return PostReviewProjectionBinding(
        case_id=_case_id(value["case_id"]),
        review_projection_request_sha256=_require_sha256(
            value["review_projection_request_sha256"],
            label="review_projection_request_sha256",
        ),
        evaluation_sha256=_require_sha256(
            value["evaluation_sha256"],
            label="projection binding evaluation_sha256",
        ),
        mutation_sha256=_require_sha256(
            value["mutation_sha256"],
            label="projection binding mutation_sha256",
        ),
        created_at=created_at,
    )


def _post_review_projection_binding_path(
    ai_root: Path,
    mutation_sha256: str,
) -> Path:
    root = ai_root.absolute()
    _require_safe_directory(root, create=False)
    review = root / "20-Review"
    _require_safe_directory(review, create=False)
    mutation = _require_sha256(
        mutation_sha256,
        label="projection binding mutation_sha256",
    )
    return review / f"{mutation}{POST_REVIEW_BINDING_SUFFIX}"


def store_post_review_projection_binding(
    ai_root: Path,
    binding: PostReviewProjectionBinding,
) -> tuple[str, Path]:
    normalized = parse_post_review_projection_binding(binding.to_json_bytes())
    data = normalized.to_json_bytes()
    digest = sha256_bytes(data)
    path = _post_review_projection_binding_path(
        ai_root,
        normalized.mutation_sha256,
    )
    return digest, _store_immutable(path, data)


def load_post_review_projection_binding(
    ai_root: Path,
    mutation_sha256: str,
) -> PostReviewProjectionBinding | None:
    path = _post_review_projection_binding_path(ai_root, mutation_sha256)
    if not os.path.lexists(path):
        return None
    binding = parse_post_review_projection_binding(_read_exact_file(path))
    if binding.mutation_sha256 != _require_sha256(
        mutation_sha256,
        label="projection binding mutation_sha256",
    ):
        raise HumanProjectionError(
            "post-review projection binding is bound to another mutation"
        )
    return binding


def _stage(value: str) -> str:
    if value not in STAGE_FOLDERS:
        raise HumanProjectionError(f"unsupported human projection stage: {value}")
    return value


def projection_root_from_target_path(target_path: str) -> str:
    if not isinstance(target_path, str):
        raise HumanProjectionError("projection target_path is invalid")
    if target_path.startswith(f"{PROJECTION_ROOT}/"):
        return PROJECTION_ROOT
    raise HumanProjectionError("projection target_path uses an unsupported root")


def _projection_target(root: str, stage: str, case_id: str) -> str:
    if root != PROJECTION_ROOT:
        raise HumanProjectionError("projection root is unsupported")
    return f"{root}/{STAGE_FOLDERS[_stage(stage)]}/{_case_id(case_id)}.md"


def _source_kind(value: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 128:
        raise HumanProjectionError("projection source_kind is invalid")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise HumanProjectionError("projection source_kind contains control characters")
    return value


def _yaml(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _inline_code(value: str) -> str:
    ticks = max((len(match.group(0)) for match in re.finditer(r"`+", value)), default=0)
    fence = "`" * max(1, ticks + 1)
    padding = " " if value.startswith("`") or value.endswith("`") else ""
    return f"{fence}{padding}{value}{padding}{fence}"


def _code_fence(content: str, language: str = "markdown") -> str:
    ticks = max((len(match.group(0)) for match in re.finditer(r"`+", content)), default=0)
    fence = "`" * max(3, ticks + 1)
    return f"{fence}{language}\n{content.rstrip()}\n{fence}"


def _assessment_inline(value: object) -> str:
    text = value if isinstance(value, str) else repr(value)
    text = text.encode("utf-8", "backslashreplace").decode("utf-8")
    text = "".join(
        f"\\u{ord(character):04x}"
        if unicodedata.category(character) == "Cc"
        else character
        for character in text
    )
    return _inline_code(text)


def _projection_markdown(
    *,
    case_id: str,
    stage: str,
    source_kind: str,
    source_sha256: str,
    created_at: str,
    title: str,
    body: str,
    extra_frontmatter: Mapping[str, str | None] | None = None,
) -> str:
    case = _case_id(case_id)
    stage_name = _stage(stage)
    source_digest = _require_sha256(source_sha256, label="projection source_sha256")
    if not isinstance(created_at, str) or not created_at.endswith("Z"):
        raise HumanProjectionError("projection created_at must be a UTC Z timestamp")
    fields: list[tuple[str, str | None]] = [
        ("type", "ai-pipeline-projection"),
        ("ai_case_id", case),
        ("ai_stage", stage_name),
        ("ai_status", STAGE_STATUS[stage_name]),
        ("source_kind", _source_kind(source_kind)),
        ("source_sha256", source_digest),
        ("created_at", created_at),
    ]
    for key, value in (extra_frontmatter or {}).items():
        if not re.fullmatch(r"[a-z][a-z0-9_]*", key):
            raise HumanProjectionError("projection frontmatter key is invalid")
        if value is not None and (
            not isinstance(value, str)
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
        ):
            raise HumanProjectionError("projection frontmatter value is invalid")
        fields.append((key, value))

    frontmatter = ["---"]
    for key, value in fields:
        frontmatter.append(f"{key}: " + ("" if value is None else _yaml(value)))
    frontmatter.extend(["---", "", f"# {title}", "", body.rstrip(), ""])
    text = "\n".join(frontmatter)
    if len(text.encode("utf-8")) > MAX_MARKDOWN_BYTES:
        raise HumanProjectionError(
            f"human projection Markdown exceeds {MAX_MARKDOWN_BYTES} bytes"
        )
    return text


def build_request(
    *,
    case_id: str,
    stage: str,
    source_kind: str,
    source_sha256: str,
    content: str,
    created_at: str | None = None,
) -> ProjectionRequest:
    case = _case_id(case_id)
    stage_name = _stage(stage)
    source = _require_sha256(source_sha256, label="projection source_sha256")
    if not isinstance(content, str) or not content:
        raise HumanProjectionError("projection content must be non-empty")
    encoded = content.encode("utf-8")
    if len(encoded) > MAX_MARKDOWN_BYTES:
        raise HumanProjectionError("projection content exceeds maximum size")
    timestamp = created_at or _utc_now()
    if not isinstance(timestamp, str) or not timestamp.endswith("Z"):
        raise HumanProjectionError("projection created_at must be a UTC Z timestamp")
    target = _projection_target(PROJECTION_ROOT, stage_name, case)
    request = ProjectionRequest(
        case_id=case,
        stage=stage_name,
        source_kind=_source_kind(source_kind),
        source_sha256=source,
        target_path=target,
        content_sha256=sha256_bytes(encoded),
        content=content,
        created_at=timestamp,
    )
    return parse_request(request.to_json_bytes())


def parse_request(data: bytes) -> ProjectionRequest:
    if len(data) > MAX_REQUEST_BYTES:
        raise HumanProjectionError("projection request exceeds maximum size")
    value = _decode_json_object(data, label="human projection request")
    required = {
        "record_version",
        "case_id",
        "stage",
        "source_kind",
        "source_sha256",
        "target_path",
        "content_sha256",
        "content",
        "created_at",
    }
    if set(value) != required or value["record_version"] != RECORD_VERSION:
        raise HumanProjectionError("projection request properties do not match contract")
    case = _case_id(value["case_id"])
    stage_name = _stage(value["stage"])
    source_kind = _source_kind(value["source_kind"])
    source_sha = _require_sha256(value["source_sha256"], label="projection source_sha256")
    target_path = value["target_path"]
    expected_target = _projection_target(PROJECTION_ROOT, stage_name, case)
    if target_path != expected_target:
        raise HumanProjectionError("projection target_path is not deterministic")
    content = value["content"]
    if not isinstance(content, str) or not content:
        raise HumanProjectionError("projection content is invalid")
    encoded = content.encode("utf-8")
    if len(encoded) > MAX_MARKDOWN_BYTES:
        raise HumanProjectionError("projection content exceeds maximum size")
    content_sha = _require_sha256(value["content_sha256"], label="projection content_sha256")
    if sha256_bytes(encoded) != content_sha:
        raise HumanProjectionError("projection content does not match content_sha256")
    created_at = value["created_at"]
    if not isinstance(created_at, str) or not created_at.endswith("Z"):
        raise HumanProjectionError("projection created_at is invalid")
    return ProjectionRequest(
        case_id=case,
        stage=stage_name,
        source_kind=source_kind,
        source_sha256=source_sha,
        target_path=target_path,
        content_sha256=content_sha,
        content=content,
        created_at=created_at,
    )


def _request_role_dir(ai_root: Path, role: str) -> Path:
    if role not in ROLE_NAMES:
        raise HumanProjectionError(f"unknown projection role: {role}")
    root = ai_root.absolute()
    _require_safe_directory(root, create=False)
    requests = root / REQUEST_STAGE
    _require_safe_directory(requests, create=False)
    role_dir = requests / role
    _require_safe_directory(role_dir, create=False)
    return role_dir


def store_request(
    ai_root: Path,
    *,
    role: str,
    request: ProjectionRequest,
) -> tuple[str, Path]:
    normalized = parse_request(request.to_json_bytes())
    data = normalized.to_json_bytes()
    digest = sha256_bytes(data)
    path = _request_role_dir(ai_root, role) / f"{digest}.projection.json"
    return digest, _store_immutable(path, data)


def _result_dir(ai_root: Path) -> Path:
    root = ai_root.absolute()
    _require_safe_directory(root, create=False)
    directory = root / RESULT_STAGE
    _require_safe_directory(directory, create=False)
    return directory


def parse_result(data: bytes) -> ProjectionResult:
    value = _decode_json_object(data, label="human projection result")
    required = {
        "record_version",
        "request_sha256",
        "target_path",
        "content_sha256",
        "result",
        "completed_at",
    }
    if set(value) != required or value["record_version"] != RECORD_VERSION:
        raise HumanProjectionError("projection result properties do not match contract")
    request_sha = _require_sha256(value["request_sha256"], label="request_sha256")
    content_sha = _require_sha256(value["content_sha256"], label="content_sha256")
    target = value["target_path"]
    projection_root_from_target_path(target)
    if not target.endswith(".md"):
        raise HumanProjectionError("projection result target_path is invalid")
    result = value["result"]
    if result not in {"created", "already_matching", "conflict"}:
        raise HumanProjectionError("projection result status is invalid")
    completed_at = value["completed_at"]
    if not isinstance(completed_at, str) or not completed_at.endswith("Z"):
        raise HumanProjectionError("projection result completed_at is invalid")
    return ProjectionResult(request_sha, target, content_sha, result, completed_at)


def _store_result(ai_root: Path, result: ProjectionResult) -> Path:
    normalized = parse_result(result.to_json_bytes())
    return _store_immutable(
        _result_dir(ai_root) / f"{normalized.request_sha256}.projection-result.json",
        normalized.to_json_bytes(),
    )


def _load_request_path(path: Path) -> tuple[str, ProjectionRequest]:
    name = path.name
    suffix = ".projection.json"
    if not name.endswith(suffix):
        raise HumanProjectionError("projection request filename is invalid")
    digest = name[: -len(suffix)]
    _require_sha256(digest, label="projection request filename SHA")
    data = _read_exact_file(path)
    if sha256_bytes(data) != digest:
        raise HumanProjectionError("projection request artifact hash mismatch")
    return digest, parse_request(data)


def _existing_result(ai_root: Path, request_sha256: str) -> ProjectionResult | None:
    path = _result_dir(ai_root) / f"{request_sha256}.projection-result.json"
    if not os.path.lexists(path):
        return None
    result = parse_result(_read_exact_file(path))
    if result.request_sha256 != request_sha256:
        raise HumanProjectionError("projection result is bound to another request")
    return result


def _iter_requests(ai_root: Path) -> list[tuple[str, Path]]:
    root = ai_root.absolute() / REQUEST_STAGE
    _require_safe_directory(root, create=False)
    rows: list[tuple[str, Path]] = []
    for role in ROLE_NAMES:
        directory = root / role
        _require_safe_directory(directory, create=False)
        for path in sorted(directory.iterdir(), key=lambda item: item.name):
            if path.name.startswith("."):
                continue
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise HumanProjectionError("projection request queue contains unsafe entry")
            if not path.name.endswith(".projection.json"):
                continue
            rows.append((role, path))
    return rows


def _ensure_target_parent(
    *,
    base_url: str,
    request: ProjectionRequest,
    username: str,
    password: str,
    timeout: float,
    allow_http: bool,
) -> None:
    root = projection_root_from_target_path(request.target_path)
    expected_target = _projection_target(root, request.stage, request.case_id)
    if request.target_path != expected_target:
        raise HumanProjectionError("projection target_path is not deterministic")
    ensure_collection(
        base_url=base_url,
        target_path=root,
        username=username,
        password=password,
        timeout=timeout,
        allow_http=allow_http,
    )
    ensure_collection(
        base_url=base_url,
        target_path=f"{root}/{STAGE_FOLDERS[request.stage]}",
        username=username,
        password=password,
        timeout=timeout,
        allow_http=allow_http,
    )


def _apply_request_locked(
    ai_root: Path,
    fence_dir_fd: int,
    request_sha256: str,
    request: ProjectionRequest,
    *,
    base_url: str,
    username: str,
    password: str,
    timeout: float = 30.0,
    allow_http: bool = False,
    skip_recorded: bool = False,
) -> ProjectionResult | None:
    from .rejection_publication_fence import suppression_reason

    request_sha = _require_sha256(request_sha256, label="request_sha256")
    reason = suppression_reason(fence_dir_fd, request_sha, request)
    if reason is not None:
        raise HumanProjectionSuppressed(reason)
    if skip_recorded:
        existing = _existing_result(ai_root, request_sha)
        if existing is not None:
            if existing.result == "conflict":
                raise HumanProjectionConflict(f"projection conflict remains unresolved: {existing.target_path}")
            return None
    content = request.content.encode("utf-8")
    _ensure_target_parent(
        base_url=base_url,
        request=request,
        username=username,
        password=password,
        timeout=timeout,
        allow_http=allow_http,
    )
    try:
        conditional_create(
            base_url=base_url,
            target_path=request.target_path,
            content=content,
            username=username,
            password=password,
            timeout=timeout,
            allow_http=allow_http,
        )
        result = "created"
    except WebDAVTargetExists:
        observation = observe_remote(
            base_url=base_url,
            target_path=request.target_path,
            expected_content_sha256=request.content_sha256,
            username=username,
            password=password,
            timeout=timeout,
            allow_http=allow_http,
        )
        result = "already_matching" if observation.result == "matching" else "conflict"
    return ProjectionResult(
        request_sha256=request_sha,
        target_path=request.target_path,
        content_sha256=request.content_sha256,
        result=result,
        completed_at=_utc_now(),
    )


def apply_request(
    request_sha256: str, request: ProjectionRequest, *, ai_root: Path, base_url: str,
    username: str, password: str, timeout: float = 30.0, allow_http: bool = False,
) -> ProjectionResult:
    """Single request path uses the same mandatory durable guard as the batch publisher."""
    from .rejection_publication_fence import publication_gate

    raw = request.to_json_bytes()
    if sha256_bytes(raw) != request_sha256:
        raise HumanProjectionError("projection request digest mismatch")
    validated = parse_request(raw)
    with publication_gate(ai_root) as fd, canonical_io_lock(ai_root):
        result = _apply_request_locked(ai_root, fd, request_sha256, validated, base_url=base_url, username=username,
                                       password=password, timeout=timeout, allow_http=allow_http)
        assert result is not None  # only the queue runner can skip an existing publication result
        return result


def run_projection_sync(
    ai_root: Path,
    *,
    base_url: str,
    username: str,
    password: str,
    timeout: float = 30.0,
    max_requests: int = 16,
    allow_http: bool = False,
) -> dict[str, object]:
    from .rejection_publication_fence import publication_gate

    if type(max_requests) is not int or not 1 <= max_requests <= MAX_BATCH:
        raise HumanProjectionError(f"max_requests must be 1..{MAX_BATCH}")
    processed = 0
    matching = 0
    created = 0
    fenced = {"suppressed": 0, "conflict": 0, "unverified": 0}
    with publication_gate(ai_root) as fd, canonical_io_lock(ai_root):
        for _role, path in _iter_requests(ai_root):
            digest, request = _load_request_path(path)
            try:
                result = _apply_request_locked(ai_root, fd, digest, request, base_url=base_url,
                                               username=username, password=password,
                                               timeout=timeout, allow_http=allow_http, skip_recorded=True)
            except HumanProjectionSuppressed as exc:
                fenced[exc.reason] += 1
                continue
            if result is None:
                continue
            _store_result(ai_root, result)
            processed += 1
            if result.result == "conflict":
                raise HumanProjectionConflict(
                    f"projection target contains different bytes: {result.target_path}"
                )
            if result.result == "created":
                created += 1
            else:
                matching += 1
            if processed >= max_requests:
                break
    return {
        "event": "ai-human-projection-sync",
        "status": "blocked" if fenced["conflict"] or fenced["unverified"] else "completed",
        "processed": processed,
        "created": created,
        "already_matching": matching,
        **({"suppressed": fenced["suppressed"], "fence_conflicts": fenced["conflict"],
            "fence_unverified": fenced["unverified"]} if any(fenced.values()) else {}),
    }


def _proposal_fields(ai_root: Path, proposal_sha256: str) -> tuple[str, str]:
    digest = _require_sha256(proposal_sha256, label="proposal_sha256")
    path = ai_root.absolute() / "00-Untrusted" / f"{digest}.proposal.json"
    data = _read_exact_file(path)
    if sha256_bytes(data) != digest:
        raise HumanProjectionError("proposal artifact hash mismatch")
    value = _decode_json_object(data, label="projection proposal")
    required = {"contract_version", "operation", "mutation_id", "target", "content"}
    if (
        set(value) != required
        or value["contract_version"] != 1
        or value["operation"] != "create_note"
    ):
        raise HumanProjectionError("projection proposal is not create_note v1")
    target = value["target"]
    content = value["content"]
    if (
        not isinstance(target, dict)
        or set(target) != {"path"}
        or not isinstance(target.get("path"), str)
        or not isinstance(content, str)
        or not content
    ):
        raise HumanProjectionError("projection proposal fields are invalid")
    return target["path"], content


def emit_input_projection(
    ai_root: Path,
    *,
    case_id: str,
    selection_sha256: str,
    selection_policy: str,
    objective_policy: str,
    epoch: int,
    cycle: int,
    selected: Sequence[Mapping[str, object]],
    created_at: str,
) -> tuple[str, Path] | None:
    if not projection_enabled(ai_root):
        return None
    source = _require_sha256(selection_sha256, label="selection_sha256")
    lines = [
        f"Selection policy: {_inline_code(selection_policy)}",
        f"Objective: {_inline_code(objective_policy)}",
        f"Coverage epoch: {epoch}",
        f"Scheduler cycle: {cycle}",
        "",
        "## Sources",
    ]
    for item in selected:
        path = item.get("path")
        kind = item.get("source_kind")
        if not isinstance(path, str) or not isinstance(kind, str):
            raise HumanProjectionError("input selection entry is invalid")
        lines.append(f"- {_inline_code(path)} — {kind}")
    markdown = _projection_markdown(
        case_id=case_id,
        stage="input",
        source_kind="input_selection",
        source_sha256=source,
        created_at=created_at,
        title="AI Input",
        body="\n".join(lines),
    )
    return store_request(
        ai_root,
        role="reader",
        request=build_request(
            case_id=case_id,
            stage="input",
            source_kind="input_selection",
            source_sha256=source,
            content=markdown,
            created_at=created_at,
        ),
    )


def emit_context_projection(
    ai_root: Path,
    *,
    case_id: str,
    context_sha256: str,
    context: ContextBundle,
) -> tuple[str, Path] | None:
    if not projection_enabled(ai_root):
        return None
    source = _require_sha256(context_sha256, label="context_sha256")
    lines = [
        "## Query",
        "",
        _code_fence(context.query, "text"),
        "",
        "## Exact Sources",
    ]
    for item in context.sources:
        lines.append(
            f"- {_inline_code(item.path)} — {_inline_code(item.content_sha256)}"
        )
    markdown = _projection_markdown(
        case_id=case_id,
        stage="context",
        source_kind="context_bundle",
        source_sha256=source,
        created_at=context.created_at,
        title="Generation Context",
        body="\n".join(lines),
    )
    return store_request(
        ai_root,
        role="reader",
        request=build_request(
            case_id=case_id,
            stage="context",
            source_kind="context_bundle",
            source_sha256=source,
            content=markdown,
            created_at=context.created_at,
        ),
    )


def emit_semantic_objective_context_projection(
    ai_root: Path,
    *,
    case_id: str,
    context_sha256: str,
    context,
) -> tuple[str, Path] | None:
    if not projection_enabled(ai_root):
        return None
    source = _require_sha256(
        context_sha256,
        label="objective_context_sha256",
    )
    lines = [
        f"Objective: {_inline_code(context.objective_policy)}",
        f"Selection policy: {_inline_code(context.selection_policy)}",
        f"Selection: {_inline_code(context.selection_sha256)}",
        f"Semantic index: {_inline_code(context.semantic_index_sha256)}",
        "",
        "## Exact Selected Chunks",
    ]
    for item in context.sources:
        lines.append(
            "- "
            f"{_inline_code(item.path)} — {item.source_kind} — "
            f"chunk {_inline_code(item.chunk_id)} — "
            f"content {_inline_code(item.content_sha256)}"
        )
    markdown = _projection_markdown(
        case_id=case_id,
        stage="context",
        source_kind="semantic_objective_context",
        source_sha256=source,
        created_at=context.created_at,
        title="Semantic Generation Context",
        body="\n".join(lines),
        extra_frontmatter={
            "objective_policy": context.objective_policy,
            "selection_policy": context.selection_policy,
            "selection_sha256": context.selection_sha256,
            "semantic_index_sha256": context.semantic_index_sha256,
            "objective_context_sha256": source,
        },
    )
    return store_request(
        ai_root,
        role="reader",
        request=build_request(
            case_id=case_id,
            stage="context",
            source_kind="semantic_objective_context",
            source_sha256=source,
            content=markdown,
            created_at=context.created_at,
        ),
    )


def emit_generation_projection(
    ai_root: Path,
    *,
    case_id: str,
    generation_sha256: str,
    proposal_sha256: str,
) -> tuple[str, Path] | None:
    if not projection_enabled(ai_root):
        return None
    generation_digest = _require_sha256(generation_sha256, label="generation_sha256")
    proposal_digest = _require_sha256(proposal_sha256, label="proposal_sha256")
    record = load_generation_record(ai_root, generation_digest)
    if record.proposal_sha256 != proposal_digest:
        raise HumanProjectionError("generation projection proposal binding mismatch")
    target, candidate = _proposal_fields(ai_root, proposal_digest)
    semantic_frontmatter: dict[str, str | None] = {
        "proposal_sha256": proposal_digest,
        "target_path": target,
    }
    title = "Generated Knowledge Candidate"
    if record.semantic_objective is not None:
        semantic_frontmatter.update(
            {
                "objective_policy": record.semantic_objective.objective_policy,
                "selection_sha256": record.semantic_objective.selection_sha256,
                "semantic_index_sha256": (
                    record.semantic_objective.semantic_index_sha256
                ),
                "objective_generation_sha256": (
                    record.semantic_objective.objective_generation_sha256
                ),
                "objective_candidate_sha256": (
                    record.semantic_objective.objective_candidate_sha256
                ),
            }
        )
        title = "Generated Deep Knowledge Candidate"

    markdown = _projection_markdown(
        case_id=case_id,
        stage="generation",
        source_kind="generation_record",
        source_sha256=generation_digest,
        created_at=record.generated_at,
        title=title,
        body="\n".join(
            [
                f"Target: {_inline_code(target)}",
                "",
                "## Candidate",
                "",
                _code_fence(candidate),
            ]
        ),
        extra_frontmatter=semantic_frontmatter,
    )
    return store_request(
        ai_root,
        role="generator",
        request=build_request(
            case_id=case_id,
            stage="generation",
            source_kind="generation_record",
            source_sha256=generation_digest,
            content=markdown,
            created_at=record.generated_at,
        ),
    )


def emit_semantic_objective_generation_projection(
    ai_root: Path,
    *,
    case_id: str,
    objective_generation_sha256: str,
    candidate_sha256: str,
) -> tuple[str, Path] | None:
    if not projection_enabled(ai_root):
        return None
    generation_digest = _require_sha256(
        objective_generation_sha256,
        label="objective_generation_sha256",
    )
    candidate_digest = _require_sha256(
        candidate_sha256,
        label="objective_candidate_sha256",
    )
    generation = load_objective_generation(ai_root, generation_digest)
    candidate = load_objective_candidate(ai_root, candidate_digest)
    context = load_objective_context(
        ai_root,
        generation.objective_context_sha256,
    )
    if (
        generation.candidate_sha256 != candidate_digest
        or candidate.objective_context_sha256
        != generation.objective_context_sha256
        or candidate.selection_sha256 != generation.selection_sha256
        or candidate.semantic_index_sha256
        != generation.semantic_index_sha256
        or candidate.objective_policy != generation.objective_policy
        or context.selection_sha256 != generation.selection_sha256
    ):
        raise HumanProjectionError(
            "semantic objective generation projection binding mismatch"
        )

    title = {
        DEEP_KNOWLEDGE: "Generated Deep Knowledge Candidate",
        IDEA_DISCOVERY: "Generated Idea Candidate",
        PROJECT_ADOPTION: "Generated Project Adoption Proposal",
    }[generation.objective_policy]
    candidate_json = candidate.to_json_bytes().decode("utf-8").rstrip()
    lines = [
        f"Objective: {_inline_code(generation.objective_policy)}",
        f"Candidate kind: {_inline_code(generation.candidate_kind)}",
        f"Selection policy: {_inline_code(context.selection_policy)}",
        f"Selection: {_inline_code(generation.selection_sha256)}",
        f"Semantic index: {_inline_code(generation.semantic_index_sha256)}",
        "",
        "## Candidate",
        "",
        _code_fence(candidate_json, "json"),
    ]
    if generation.objective_policy == IDEA_DISCOVERY:
        lines.extend(
            [
                "",
                "Canonical action: **Human/Core save required**",
            ]
        )
    elif generation.objective_policy == PROJECT_ADOPTION:
        lines.extend(
            [
                "",
                "Canonical action: **Human/Core adoption required**",
            ]
        )
    else:
        lines.extend(
            [
                "",
                "Canonical action: **not created by this projection**",
            ]
        )

    markdown = _projection_markdown(
        case_id=case_id,
        stage="generation",
        source_kind="semantic_objective_generation",
        source_sha256=generation_digest,
        created_at=generation.generated_at,
        title=title,
        body="\n".join(lines),
        extra_frontmatter={
            "objective_policy": generation.objective_policy,
            "candidate_kind": generation.candidate_kind,
            "selection_sha256": generation.selection_sha256,
            "semantic_index_sha256": generation.semantic_index_sha256,
            "objective_context_sha256": generation.objective_context_sha256,
            "objective_candidate_sha256": candidate_digest,
        },
    )
    return store_request(
        ai_root,
        role="generator",
        request=build_request(
            case_id=case_id,
            stage="generation",
            source_kind="semantic_objective_generation",
            source_sha256=generation_digest,
            content=markdown,
            created_at=generation.generated_at,
        ),
    )


def _validation_record(
    ai_root: Path,
    proposal_sha256: str,
) -> tuple[str, object]:
    proposal = _require_sha256(proposal_sha256, label="proposal_sha256")
    path = ai_root.absolute() / "10-Validation" / f"{proposal}.validation.json"
    data = _read_exact_file(path)
    return sha256_bytes(data), parse_validation_record(data)


def emit_validation_projection(
    ai_root: Path,
    *,
    case_id: str,
    proposal_sha256: str,
) -> tuple[str, Path] | None:
    if not projection_enabled(ai_root):
        return None
    proposal = _require_sha256(proposal_sha256, label="proposal_sha256")
    source_sha, record = _validation_record(ai_root, proposal)
    target, _candidate = _proposal_fields(ai_root, proposal)
    lines = [
        f"Result: **{record.result}**",
        f"Target: {_inline_code(target)}",
    ]
    if record.reason is not None:
        lines.extend(["", "## Reason", "", _code_fence(record.reason, "text")])
    markdown = _projection_markdown(
        case_id=case_id,
        stage="validation",
        source_kind="validation_record",
        source_sha256=source_sha,
        created_at=record.validated_at,
        title="Deterministic Validation",
        body="\n".join(lines),
        extra_frontmatter={
            "proposal_sha256": proposal,
            "mutation_sha256": record.mutation_sha256,
            "target_path": target,
            "validation_result": record.result,
        },
    )
    return store_request(
        ai_root,
        role="validator",
        request=build_request(
            case_id=case_id,
            stage="validation",
            source_kind="validation_record",
            source_sha256=source_sha,
            content=markdown,
            created_at=record.validated_at,
        ),
    )


def _assessment_lines(record) -> list[str]:
    lines = [
        f"- Groundedness: **{record.assessment.groundedness}**",
    ]
    if record.assessment.knowledge_quality is not None:
        lines.append(
            f"- Knowledge quality: **{record.assessment.knowledge_quality}**"
        )
    if record.assessment.epistemic_status is not None:
        lines.append(
            f"- Epistemic status: **{record.assessment.epistemic_status}**"
        )
    lines.extend(
        [
            f"- Redundancy: **{record.assessment.redundancy}**",
            f"- Consistency: **{record.assessment.consistency}**",
            f"- Recommendation: **{record.assessment.recommendation}**",
        ]
    )
    if record.assessment.findings:
        lines.extend(["", "### Findings"])
        for finding in record.assessment.findings:
            lines.append(f"- {_assessment_inline(finding)}")
    conflicts = getattr(record.assessment, "conflicts", ())
    if conflicts:
        lines.extend(["", "### Consistency Conflicts"])
        ordered_conflicts = sorted(
            conflicts,
            key=lambda conflict: (
                str(conflict.candidate_path).casefold(),
                str(conflict.candidate_path),
                str(conflict.proposal_claim),
                str(conflict.candidate_claim),
                str(conflict.incompatibility),
            ),
        )
        for conflict in ordered_conflicts:
            lines.extend(
                [
                    f"- Candidate: {_assessment_inline(conflict.candidate_path)}",
                    f"  - Proposal claim: {_assessment_inline(conflict.proposal_claim)}",
                    f"  - Candidate claim: {_assessment_inline(conflict.candidate_claim)}",
                    f"  - Incompatibility: {_assessment_inline(conflict.incompatibility)}",
                ]
            )
    return lines


def emit_evaluation_and_review_projections(
    ai_root: Path,
    *,
    case_id: str,
    evaluation_sha256: str,
) -> tuple[tuple[str, Path], tuple[str, Path]] | None:
    if not projection_enabled(ai_root):
        return None
    evaluation = _require_sha256(evaluation_sha256, label="evaluation_sha256")
    record = load_evaluation_record(ai_root, evaluation)
    target, candidate = _proposal_fields(ai_root, record.proposal_sha256)
    source_sha, validation = _validation_record(ai_root, record.proposal_sha256)
    if (
        validation.result != "accepted"
        or validation.mutation_sha256 != record.mutation_sha256
    ):
        raise HumanProjectionError("review projection requires matching accepted validation")

    evaluation_markdown = _projection_markdown(
        case_id=case_id,
        stage="evaluation",
        source_kind="evaluation_record",
        source_sha256=evaluation,
        created_at=record.evaluated_at,
        title="AI Evaluation",
        body="\n".join(
            [
                f"Target: {_inline_code(target)}",
                "",
                "## Assessment",
                "",
                *_assessment_lines(record),
            ]
        ),
        extra_frontmatter={
            "proposal_sha256": record.proposal_sha256,
            "mutation_sha256": record.mutation_sha256,
            "evaluation_sha256": evaluation,
            "target_path": target,
            "recommendation": record.assessment.recommendation,
        },
    )
    evaluation_stored = store_request(
        ai_root,
        role="evaluator",
        request=build_request(
            case_id=case_id,
            stage="evaluation",
            source_kind="evaluation_record",
            source_sha256=evaluation,
            content=evaluation_markdown,
            created_at=record.evaluated_at,
        ),
    )

    review_markdown = _projection_markdown(
        case_id=case_id,
        stage="review",
        source_kind="evaluation_record",
        source_sha256=evaluation,
        created_at=record.evaluated_at,
        title="Human Review",
        body="\n".join(
            [
                f"Target: {_inline_code(target)}",
                "",
                "## Validation",
                "",
                "- Result: **accepted**",
                f"- Validation artifact: {_inline_code(source_sha)}",
                "",
                "## Evaluation",
                "",
                *_assessment_lines(record),
                "",
                "## Candidate",
                "",
                _code_fence(candidate),
                "",
                "## Decision",
                "",
                "Use the reviewed Core actions below to persist exactly one Human decision.",
                "",
                "```meta-bind-embed",
                "[[98-System/02-embed/01-button/ai-review-buttons|ai-review-buttons]]",
                "```",
                "",
                "Approve and Reject persist only the `review_request` frontmatter field through the Core-owned Review writer.",
                "Keep as Idea first creates/adopts a context-bound `05-Idea` note in the Human client and only then requests the terminal `keep_as_idea` disposition.",
                "",
                "The resulting `review_request` value is a Human request only. Authoritative Review is created separately after exact binding verification.",
            ]
        ),
        extra_frontmatter={
            "proposal_sha256": record.proposal_sha256,
            "mutation_sha256": record.mutation_sha256,
            "evaluation_sha256": evaluation,
            "target_path": target,
            "recommendation": record.assessment.recommendation,
            "review_request": None,
        },
    )
    review_stored = store_request(
        ai_root,
        role="evaluator",
        request=build_request(
            case_id=case_id,
            stage="review",
            source_kind="evaluation_record",
            source_sha256=evaluation,
            content=review_markdown,
            created_at=record.evaluated_at,
        ),
    )
    return evaluation_stored, review_stored



def _approved_review(ai_root: Path, mutation_sha256: str):
    mutation = _require_sha256(mutation_sha256, label="mutation_sha256")
    review = load_review_record(ai_root, mutation)
    if (
        review.record_version not in {2, 3}
        or review.evaluation_sha256 is None
        or review.decision != "approve"
    ):
        raise HumanProjectionError(
            "post-review projection requires an evaluation-bound Approve Review"
        )
    return review


def _post_review_artifact(
    ai_root: Path,
    *,
    directory: str,
    filename: str,
) -> tuple[bytes, str]:
    path = ai_root.absolute() / directory / filename
    data = _read_exact_file(path)
    return data, sha256_bytes(data)


def emit_execution_projection(
    ai_root: Path,
    *,
    case_id: str,
    mutation_sha256: str,
) -> tuple[str, Path] | None:
    if not projection_enabled(ai_root):
        return None
    mutation = _require_sha256(mutation_sha256, label="mutation_sha256")
    _approved_review(ai_root, mutation)

    data, source_sha = _post_review_artifact(
        ai_root,
        directory="25-Execution",
        filename=f"{mutation}.transport-request.json",
    )
    request = parse_transport_request(data)
    if request.mutation_sha256 != mutation:
        raise HumanProjectionError(
            "execution projection request is bound to another mutation"
        )

    markdown = _projection_markdown(
        case_id=case_id,
        stage="execution",
        source_kind="transport_request",
        source_sha256=source_sha,
        created_at=request.requested_at,
        title="Approved Knowledge Execution",
        body="\n".join(
            [
                "Human approval has been accepted by the authoritative Review stage.",
                "",
                f"Target: {_inline_code(request.target_path)}",
                f"Content SHA-256: {_inline_code(request.content_sha256)}",
                "",
                "The canonical write is prepared and waiting for Sync transport.",
            ]
        ),
        extra_frontmatter={
            "mutation_sha256": mutation,
            "target_path": request.target_path,
            "content_sha256": request.content_sha256,
        },
    )
    return store_request(
        ai_root,
        role="executor",
        request=build_request(
            case_id=case_id,
            stage="execution",
            source_kind="transport_request",
            source_sha256=source_sha,
            content=markdown,
            created_at=request.requested_at,
        ),
    )


def emit_transport_projection(
    ai_root: Path,
    *,
    case_id: str,
    mutation_sha256: str,
) -> tuple[str, Path] | None:
    if not projection_enabled(ai_root):
        return None
    mutation = _require_sha256(mutation_sha256, label="mutation_sha256")
    _approved_review(ai_root, mutation)

    request_data, request_sha = _post_review_artifact(
        ai_root,
        directory="25-Execution",
        filename=f"{mutation}.transport-request.json",
    )
    request = parse_transport_request(request_data)
    result_data, source_sha = _post_review_artifact(
        ai_root,
        directory="27-Transport",
        filename=f"{mutation}.transport-result.json",
    )
    result = parse_transport_result(result_data)

    if (
        request.mutation_sha256 != mutation
        or result.mutation_sha256 != mutation
        or result.request_sha256 != request_sha
        or result.result != "created_verified"
        or result.target_path != request.target_path
        or result.expected_content_sha256 != request.content_sha256
        or result.observed_content_sha256 != request.content_sha256
    ):
        raise HumanProjectionError(
            "transport projection artifacts do not form an exact verified chain"
        )

    markdown = _projection_markdown(
        case_id=case_id,
        stage="transport",
        source_kind="transport_result",
        source_sha256=source_sha,
        created_at=result.observed_at,
        title="Knowledge Transport Verified",
        body="\n".join(
            [
                "Sync transport verified the canonical remote bytes.",
                "",
                f"Target: {_inline_code(result.target_path)}",
                f"Content SHA-256: {_inline_code(result.expected_content_sha256)}",
                f"HTTP status: {result.http_status}",
                "",
                "Executor receipt finalization is pending.",
            ]
        ),
        extra_frontmatter={
            "mutation_sha256": mutation,
            "target_path": result.target_path,
            "content_sha256": result.expected_content_sha256,
        },
    )
    return store_request(
        ai_root,
        role="sync",
        request=build_request(
            case_id=case_id,
            stage="transport",
            source_kind="transport_result",
            source_sha256=source_sha,
            content=markdown,
            created_at=result.observed_at,
        ),
    )


def emit_completed_projection(
    ai_root: Path,
    *,
    case_id: str,
    mutation_sha256: str,
) -> tuple[str, Path] | None:
    if not projection_enabled(ai_root):
        return None
    mutation = _require_sha256(mutation_sha256, label="mutation_sha256")
    _approved_review(ai_root, mutation)

    request_data, request_sha = _post_review_artifact(
        ai_root,
        directory="25-Execution",
        filename=f"{mutation}.transport-request.json",
    )
    request = parse_transport_request(request_data)
    result_data, _result_sha = _post_review_artifact(
        ai_root,
        directory="27-Transport",
        filename=f"{mutation}.transport-result.json",
    )
    result = parse_transport_result(result_data)
    receipt_data, source_sha = _post_review_artifact(
        ai_root,
        directory="30-Receipts",
        filename=f"{mutation}.receipt.json",
    )
    receipt = _parse_receipt(receipt_data)

    if (
        request.mutation_sha256 != mutation
        or result.mutation_sha256 != mutation
        or result.request_sha256 != request_sha
        or result.result != "created_verified"
        or receipt.mutation_sha256 != mutation
        or receipt.target_path != request.target_path
        or receipt.target_path != result.target_path
        or receipt.content_sha256 != request.content_sha256
        or receipt.content_sha256 != result.expected_content_sha256
        or receipt.executed_at != result.observed_at
    ):
        raise HumanProjectionError(
            "completed projection artifacts do not form an exact receipt-bound chain"
        )

    markdown = _projection_markdown(
        case_id=case_id,
        stage="completed",
        source_kind="execution_receipt",
        source_sha256=source_sha,
        created_at=receipt.executed_at,
        title="Knowledge Note Completed",
        body="\n".join(
            [
                "The approved candidate has been committed to canonical Knowledge.",
                "",
                f"Target: {_inline_code(receipt.target_path)}",
                f"Content SHA-256: {_inline_code(receipt.content_sha256)}",
                "",
                "The execution receipt is authoritative and the case is terminal.",
            ]
        ),
        extra_frontmatter={
            "mutation_sha256": mutation,
            "target_path": receipt.target_path,
            "content_sha256": receipt.content_sha256,
        },
    )
    return store_request(
        ai_root,
        role="executor",
        request=build_request(
            case_id=case_id,
            stage="completed",
            source_kind="execution_receipt",
            source_sha256=source_sha,
            content=markdown,
            created_at=receipt.executed_at,
        ),
    )


def sync_main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="obsidian-ai-human-projection-sync")
    parser.add_argument("--ai-root", type=Path, required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--username", required=True)
    parser.add_argument("--password-file", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--max-requests", type=int, default=16)
    args = parser.parse_args(argv)
    try:
        password = _read_password(args.password_file)
        result = run_projection_sync(
            args.ai_root,
            base_url=args.base_url,
            username=args.username,
            password=password,
            timeout=args.timeout,
            max_requests=args.max_requests,
        )
    except (
        ArtifactLifecycleError,
        HumanProjectionError,
        ProductionIOError,
        WebDAVCreateError,
        OSError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 2 if result["status"] == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(sync_main())
