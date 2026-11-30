"""In-memory #596 batch plan for Task v3. No discovery, clock, JS or writer."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from hashlib import sha256
import json
import re
import unicodedata

from .recurring_occurrences import RecurringDefinition, RecurringPlanError, normalize_recurring_definition


TASK_ROOT = "02-Task"  # dedicated scope, not a seventh #584 role
DEFINITIONS_ROOT = TASK_ROOT + "/Recurring"
TASK_TEMPLATE_SHA256 = "6fcdb0cf6b2bce3041dc559bb133f38c44224957b30a43aadaca8f81a65927fc"
_MAX_DEFINITIONS = 512
_MAX_TASKS = 2048
_MAX_PLAN_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class PlannedRecurringTask:
    """Proposed bytes; does not imply the destination is absent or safe to write."""
    path: str
    source_path: str
    uid: str
    occurrence: date
    created: date
    start: date | None
    due: date
    content: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class RecurringTarget:
    uid: str
    occurrence: date

    def __post_init__(self) -> None:
        if (type(self.uid) is not str or not re.fullmatch(r"rct_[A-Za-z0-9-]+", self.uid)
                or type(self.occurrence) is not date or self.occurrence.year < 100):
            raise RecurringPlanError("invalid_recurring_target")
        if len(f"{self.occurrence.isoformat().replace('-', '')}-R-{self.uid}.md") > 255:
            raise RecurringPlanError("task_filename_too_long")

    @property
    def path(self) -> str:
        day = self.occurrence.isoformat()
        return f"{TASK_ROOT}/{day[:4]}/{day[5:7]}/{day.replace('-', '')}-R-{self.uid}.md"


def _bounded_text(value: object, code: str, limit: int) -> str:
    if type(value) is not str or len(value) > limit:
        raise RecurringPlanError(code)
    try:
        if len(value.encode("utf-8")) > limit:
            raise RecurringPlanError(code)
    except UnicodeEncodeError:
        raise RecurringPlanError(code) from None
    return value


def _source_link(path: str) -> str:
    path = _bounded_text(path, "invalid_definition_path", 1024)
    if (not path.startswith(DEFINITIONS_ROOT + "/") or not path.endswith(".md")
            or any(not part or part.startswith(".") or part != part.strip() or len(part.encode()) > 255
                   for part in path.split("/"))
            or any(c in '\\:*?"<>|[]#^' or unicodedata.category(c) in ("Cc", "Zl", "Zp") for c in path)):
        raise RecurringPlanError("invalid_definition_path")
    stem = path[:-3]
    # Explicit full-path Wikilink + file basename alias, as in Core's generator
    # contract fixture. Do not guess an Obsidian client's shortest-link setting.
    return f"[[{stem}|{stem.rsplit('/', 1)[-1]}]]"


def _optional_entity(raw: object, field_name: str) -> str:
    if raw is None:
        return ""
    text = _bounded_text(raw, f"invalid_{field_name}", 4096)
    return json.dumps(text, ensure_ascii=False) if text else ""


def _template_parts(template: bytes) -> tuple[str, str]:
    if (type(template) is not bytes or len(template) != 445
            or sha256(template).hexdigest() != TASK_TEMPLATE_SHA256):
        raise RecurringPlanError("task_template_revision_mismatch")
    # This exact Core blob has LF frontmatter and one __TITLE__ in the body.
    body = template.decode("utf-8").partition("\n---\n")[2]
    before, _, after = body.partition("__TITLE__")
    return before, after


def _task_body(parts: tuple[str, str], title: str) -> str:
    before, after = parts
    # Core readTaskTemplate uses JS string replaceAll (not a callback).
    # Its four literal substitution tokens matter even for a plain-text title.
    substitutions = {"$": "$", "&": "__TITLE__", "`": before, "'": after}
    inserted = re.sub(r"\$([$&`'])", lambda m: substitutions[m[1]], title)
    return before + inserted + after


def _shift(day: date, offset: int) -> date:
    try:
        result = day + timedelta(days=offset)
    except OverflowError:
        raise RecurringPlanError("unsupported_task_date") from None
    if result.year < 100:
        raise RecurringPlanError("unsupported_task_date")
    return result


def _plan_one(source_path: str, source: str, definition: RecurringDefinition,
              workspace: str, project: str, body: str, today: date, occurrence: date) -> PlannedRecurringTask:
    dest = RecurringTarget(definition.uid, occurrence).path
    due = _shift(occurrence, definition.due_offset_days)
    start = None if definition.start_offset_days is None else _shift(occurrence, definition.start_offset_days)
    if start is not None and start > due:
        raise RecurringPlanError("start_after_due")
    # Core buildTaskContent: include spaces after empty scalar keys where the
    # original does. Do not YAML-dump or trim the final LF.
    content = "\n".join((
        "---", "type: task", f"title: {json.dumps(definition.title, ensure_ascii=False)}",
        f"source: {json.dumps(source, ensure_ascii=False)}", f"created: {today.isoformat()}", "completed:",
        f"start: {start.isoformat() if start is not None else ''}", f"due: {due.isoformat()}",
        f"workspace: {workspace}", f"project: {project}", "status: todo", f"priority: {definition.priority or ''}",
        "triaged: true", "backlog: false", "depends_on: []", "---", body,
    )).encode("utf-8")
    return PlannedRecurringTask(dest, source_path, definition.uid, occurrence, today, start, due, content)


def plan_recurring_tasks(definitions: dict[str, dict[str, object]], *, today: date,
                         task_template: bytes) -> tuple[PlannedRecurringTask, ...]:
    """Plan from one snapshot of logical Definition paths/frontmatter and reviewed template bytes.

    Inspect every UID before considering enablement or the occurrence window.
    Refuse the *whole* batch on ambiguity or invalid data; no partial iterator.
    """
    if type(today) is not date or today.year < 100:
        raise RecurringPlanError("invalid_today")
    if type(definitions) is not dict or len(definitions) > _MAX_DEFINITIONS:
        raise RecurringPlanError("invalid_recurring_batch")

    prepared: list[tuple[str, str, RecurringDefinition, str, str]] = []
    uids: set[str] = set()
    paths: set[str] = set()
    for path, raw in definitions.items():
        source = _source_link(path)
        definition = normalize_recurring_definition(raw)
        # UID grammar is ASCII. Case-only variants could name the same Task on
        # another client even when these particular occurrence windows differ.
        key = definition.uid.lower()
        if key in uids:
            raise RecurringPlanError("duplicate_recurring_uid")
        uids.add(key)
        path_key = unicodedata.normalize("NFKC", path).casefold()
        if path_key in paths:
            raise RecurringPlanError("ambiguous_definition_path")
        paths.add(path_key)
        if len(f"20000101-R-{definition.uid}.md") > 255:
            raise RecurringPlanError("task_filename_too_long")
        _bounded_text(definition.title, "invalid_title", 4096)
        prepared.append((path, source, definition, _optional_entity(raw.get("workspace"), "workspace"),
                         _optional_entity(raw.get("project"), "project")))

    tasks: list[PlannedRecurringTask] = []
    total_bytes = 0
    template_parts = None
    for path, source, definition, workspace, project in prepared:
        dates = definition.occurrences(today)
        if not dates:
            continue
        if len(tasks) + len(dates) > _MAX_TASKS:
            raise RecurringPlanError("recurring_plan_too_large")
        if template_parts is None:
            template_parts = _template_parts(task_template)
        body = _task_body(template_parts, definition.title)
        for occurrence in dates:
            task = _plan_one(path, source, definition, workspace, project, body, today, occurrence)
            total_bytes += len(task.content)
            if total_bytes > _MAX_PLAN_BYTES:
                raise RecurringPlanError("recurring_plan_too_large")
            tasks.append(task)
    return tuple(sorted(tasks, key=lambda task: task.path))
