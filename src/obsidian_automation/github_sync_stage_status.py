"""Bounded historical projection of verified local B3 Writer readback."""
from __future__ import annotations

import math
from datetime import datetime, timezone

from .webui_b3_journal_read import B3JournalReadAdapter


_UNKNOWN = {
    "scope": "project_status_and_overview_in_vault",
    "last_pair_completed_at": None,
    "freshness": "unknown",
    "has_unconfirmed": None,
}
_DETAIL_KEYS = {
    "watcher", "mirror", "writer", "lastWriterPairAt",
    "unconfirmed", "pipelineSuccess", "cas",
}


def project_writer_pair(port, *, now: datetime) -> dict:
    """Project the existing read port's one detail observation, never run a writer."""
    if type(port) is not B3JournalReadAdapter:
        return dict(_UNKNOWN)
    if not isinstance(now, datetime) or now.tzinfo is None:
        return dict(_UNKNOWN)
    try:
        detail = port.detail()
    except Exception:
        return dict(_UNKNOWN)
    if type(detail) is not dict or set(detail) != _DETAIL_KEYS:
        return dict(_UNKNOWN)
    if (detail["watcher"] != "not_observed"
            or detail["mirror"] != "not_observed"
            or detail["cas"] != "not_observed"
            or detail["pipelineSuccess"] is not None):
        return dict(_UNKNOWN)
    unconfirmed = detail["unconfirmed"]
    writer = detail["writer"]
    stamp = detail["lastWriterPairAt"]
    if type(unconfirmed) is not bool:
        return dict(_UNKNOWN)
    if writer == "not_observed" and stamp is None:
        return _UNKNOWN | {"has_unconfirmed": unconfirmed}
    if writer != "local_pair_observed" or type(stamp) not in (int, float):
        return dict(_UNKNOWN)
    try:
        if not math.isfinite(stamp) or stamp < 0:
            return dict(_UNKNOWN)
        instant = datetime.fromtimestamp(stamp, timezone.utc)
        current = now.astimezone(timezone.utc)
    except (OverflowError, OSError, ValueError):
        return dict(_UNKNOWN)
    if instant > current:
        return dict(_UNKNOWN)
    age = current - instant
    return {
        "scope": "project_status_and_overview_in_vault",
        # workflow_read_observation returns r.completed, not the start of the two GETs.
        "last_pair_completed_at": instant.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        "freshness": "fresh" if age.total_seconds() <= 24 * 60 * 60 else "stale",
        "has_unconfirmed": unconfirmed,
    }
