"""Read cycle-based LIVE health without contacting the broker or changing state."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

MAX_CYCLE_AGE_SECONDS = 120
# Hard ceiling, independent of the writer: stale broker evidence is never healthy (D2).
MAX_BROKER_READ_AGE_SECONDS = 300


def read_live_health(root: Path, *, now: datetime | None = None) -> dict[str, object]:
    """Evaluate completion age at read time, even if the writer is hung."""
    path = Path(root) / "state" / "live-health.json"
    try:
        if path.is_symlink():
            raise ValueError("redirected heartbeat")
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise ValueError("invalid heartbeat")
    except (OSError, ValueError):
        return {"status": "UNHEALTHY", "mode": "LIVE", "reason": "CYCLE_EVIDENCE_UNAVAILABLE"}
    record["recorded_status"] = record.get("status")
    current = now if now is not None else datetime.now(UTC)
    try:
        completed = datetime.fromisoformat(str(record["last_completed_cycle_at_utc"]))
        if completed.utcoffset() is None or current.utcoffset() is None:
            raise ValueError("offset required")
        age = (current - completed).total_seconds()
    except (KeyError, TypeError, ValueError, OverflowError):
        record.update(status="UNHEALTHY", reason="CYCLE_EVIDENCE_UNAVAILABLE")
        return record
    record["cycle_age_seconds"] = age
    if not 0 <= age <= MAX_CYCLE_AGE_SECONDS:
        record.update(status="UNHEALTHY", reason="DISPATCHER_CYCLE_STALE")
        return record
    if record.get("status") == "RUNNING":
        try:
            read_at = datetime.fromisoformat(str(record["last_successful_broker_read_at_utc"]))
            read_age = (current - read_at).total_seconds()
        except (KeyError, TypeError, ValueError, OverflowError):
            read_age = None
        record["broker_read_age_seconds"] = read_age
        if read_age is None or not 0 <= read_age <= MAX_BROKER_READ_AGE_SECONDS:
            record.update(status="DEGRADED", reason="BROKER_READ_STALE")
    return record
