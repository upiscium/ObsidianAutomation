"""Reviewed, create-only Periodic Notes planning (#596). No writer or scheduler.

Paths are relative to a *role*, not to a server or a caller-supplied root.
The eventual Job must verify the active Vault and physical folder identities
before using a plan. A dry-run observation is not write authority.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from hashlib import sha256
from typing import Callable, Literal
from zoneinfo import ZoneInfo


CORE_REVISION = "b447e0cdedaf44333a2655eff312f4785edd1efa"
_TEMPLATE_SHA256 = {
    "daily": "62286dd52a6ec79613f3e8f804f2a7c0583a5c59e5c2d3ffd3640d1a3eb89241",
    "monthly": "d4739ccae0aa8debd7de4826c6ae2a3a7f37a22d07bd74503091cfdd97e93669",
}
Kind = Literal["daily", "monthly"]


class PeriodicNoteError(ValueError):
    """Fixed diagnosis safe to report without the template or a user's note."""


@dataclass(frozen=True)
class PeriodicTarget:
    role: Kind
    day: date

    def __post_init__(self) -> None:
        if self.role not in _TEMPLATE_SHA256 or type(self.day) is not date:
            raise PeriodicNoteError("invalid_periodic_target")
        if self.role == "monthly" and self.day.day != 1:
            raise PeriodicNoteError("monthly_target_not_canonical")

    @property
    def title(self) -> str:
        iso = self.day.isoformat()
        return iso if self.role == "daily" else iso[:7]

    @property
    def note_path(self) -> str:
        """Relative to the corresponding daily or monthly folder."""
        folder = self.title[:7].replace("-", "/") if self.role == "daily" else self.title[:4]
        return f"{folder}/{self.title}.md"

    @property
    def template_path(self) -> str:
        """Relative to the system folder (not the note's role)."""
        return f"03-template/01-note/{self.role}-note-template.md"


def periodic_targets(now: datetime, *, b4_previous_day: bool = False) -> tuple[PeriodicTarget, ...]:
    if not isinstance(now, datetime) or now.utcoffset() is None or type(b4_previous_day) is not bool:
        raise PeriodicNoteError("invalid_periodic_clock_or_scope")
    today = now.astimezone(ZoneInfo("Asia/Tokyo")).date()
    targets = (PeriodicTarget("daily", today), PeriodicTarget("monthly", today.replace(day=1)))
    if b4_previous_day:
        # Exactly one missing Daily may be ensured for B4, never a backfill
        # of previous months or an unbounded loop over missed scheduler ticks.
        targets += (PeriodicTarget("daily", today - timedelta(days=1)),)
    return targets


@dataclass(frozen=True)
class PeriodicNotePlan:
    target: PeriodicTarget
    action: Literal["preserve", "create_if_absent"]
    template_sha256: str | None = None
    content: bytes | None = field(default=None, repr=False)

    def preview(self) -> dict[str, str | None]:
        return {
            "role": self.target.role, "relative_path": self.target.note_path,
            "action": self.action, "template_revision": CORE_REVISION if self.content is not None else None,
            "template_sha256": self.template_sha256,
            "content_sha256": sha256(self.content).hexdigest() if self.content is not None else None,
        }


def plan_periodic_note(
    target: PeriodicTarget, *, observed_kind: str, read_system_template: Callable[[str], bytes],
) -> PeriodicNotePlan:
    """Preserve existing files; render exact reviewed Core template bytes only."""
    if observed_kind == "file":
        return PeriodicNotePlan(target, "preserve")
    if observed_kind != "absent":
        # Includes collection, alias, failed/unauthorized read and unknown.
        raise PeriodicNoteError("periodic_target_not_confirmed_absent")
    template = read_system_template(target.template_path)
    if type(template) is not bytes or not 0 < len(template) <= 64 * 1024:
        raise PeriodicNoteError("invalid_periodic_template")
    digest = sha256(template).hexdigest()
    if digest != _TEMPLATE_SHA256[target.role]:
        raise PeriodicNoteError("periodic_template_revision_mismatch")
    # The pin includes whitespace, frontmatter and plugin fences. No eval,
    # regex over arbitrary plugins, independent runtime copy, or local clock.
    title = target.title.encode("ascii")
    if target.role == "daily":
        result = template.replace(b"<% moment(tp.file.title, 'YYYY-MM-DD').format('YYYY') %>", title[:4])
        result = result.replace(b"<% moment(tp.file.title, 'YYYY-MM-DD').format('YYYY-MM') %>", title[:7])
    else:
        result = template.replace(b"<% tp.file.title %>", title)
    if b"<%" in result or b"%>" in result:
        raise PeriodicNoteError("unsupported_periodic_template_expression")
    return PeriodicNotePlan(target, "create_if_absent", digest, result)
