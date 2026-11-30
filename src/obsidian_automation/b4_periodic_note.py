"""Internal prerequisite for B4's section-only writer; no clock, CLI or Job of its own."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
import re
from typing import Callable

from .github_daily_job import DailyStageFailure
from .github_daily_progress import DailyProgressConflict, SectionPrecondition
from .periodic_note_create import ObservedPeriodicFile, PeriodicCreateResult, ensure_periodic_note
from .periodic_note_dav import PeriodicDavTransport, PeriodicVault, QualifiedCreateScope
from .periodic_notes import PeriodicNoteError, PeriodicTarget
from .vault_format_writer import _strong_etag
from .webdav_create import build_target_url


def _baseline(result: PeriodicCreateResult) -> ObservedPeriodicFile:
    """Only a positive observation of this file, not 'a PUT was attempted'."""
    if type(result) is PeriodicCreateResult:
        if result.status == "conflict":
            raise DailyStageFailure("publication", "daily_note_conflict")
        if type(result.observed) is ObservedPeriodicFile and (
            (result.status == "preserved" and result.reason == "existing_note"
             and result.put_status is None and result.verified_sha256 is None)
            or (result.status in ("created_verified", "reconciled") and result.reason == "matching_readback"
                and (result.status != "created_verified" or result.put_status == 201)
                and type(result.verified_sha256) is str and re.fullmatch("[0-9a-f]{64}", result.verified_sha256))
        ):
            return result.observed
    raise DailyStageFailure("publication", "daily_note_unconfirmed")


@dataclass(frozen=True)
class B4DailyPrerequisite:
    fence: object  # Reentrant dashboard Job fence; held through the section readback.
    qualified_scope: QualifiedCreateScope | None = field(default=None, kw_only=True)
    transport_factory: Callable = field(default=PeriodicDavTransport, kw_only=True)

    @contextmanager
    def handoff(self, store, day: str, source: dict, section_url: str):
        # day came from B4's verified Standard capture. Never consult today's
        # clock again (midnight may have passed) or ensure a Monthly here.
        target = PeriodicTarget("daily", date.fromisoformat(day))
        with self.fence.quiesced() as busy:
            if busy is not False:
                raise DailyStageFailure("publication", "daily_note_unconfirmed")
            try:
                vault = PeriodicVault(store, target, factory=self.transport_factory,
                                      qualified_scope=self.qualified_scope)
                expected_url = build_target_url(source["webdav_url"],
                    f"{vault.pin.path}/{vault.folders['daily']}/{target.note_path}")
                if store.load_nextcloud() != source or section_url != expected_url:
                    raise PeriodicNoteError("b4_destination_changed")
                result = ensure_periodic_note(store, self.fence, target, enabled=True,
                                              qualified_scope=self.qualified_scope,
                                              transport_factory=self.transport_factory)
                witness = _baseline(result)
                parent, row, tag = vault.destination()
                if (parent is None or row is None or vault.scope_digest(parent) != witness.scope_sha256
                        or row.resource_id != witness.resource_id or row.etag != witness.etag
                        or _strong_etag(witness.etag) is None or _strong_etag(tag) is None):
                    raise PeriodicNoteError("b4_daily_changed")
                # Tie the observed parent ETag to its ancestry before using it
                # in the existing section writer's conditional PUT.
                if vault.directory("daily", target.note_path.rpartition("/")[0]) != parent:
                    raise PeriodicNoteError("b4_parent_changed")
                vault.current()
            except (ValueError, OSError):
                raise DailyStageFailure("publication", "daily_note_unconfirmed") from None
            yield SectionPrecondition(witness.etag, tag, result.verified_sha256)
            # A section write may already have happened. Do not turn a lost
            # scope here into either a prerequisite refusal or a green receipt.
            again, after, _ = vault.destination()
            if again != parent or after is None or after.resource_id != witness.resource_id:
                raise DailyProgressConflict("Daily identity changed during section publication")
