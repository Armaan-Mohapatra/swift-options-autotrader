"""Read cycle and broker liveness evidence without contacting the broker."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

MAX_CYCLE_AGE_SECONDS = 120
MAX_BROKER_READ_AGE_SECONDS = 300
STARTUP_GRACE_SECONDS = 180


def _age(value: object, current: datetime) -> float | None:
    try:
        stamp = datetime.fromisoformat(str(value))
        if stamp.utcoffset() is None or current.utcoffset() is None:
            return None
        age = (current - stamp).total_seconds()
        return age if age >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def read_live_health(root: Path, *, now: datetime | None = None) -> dict[str, object]:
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
    cycle_age = _age(record.get("last_completed_cycle_at_utc"), current)
    broker_age = _age(record.get("last_successful_broker_read_at_utc"), current)
    start_age = _age(record.get("worker_started_at_utc"), current)
    record["cycle_age_seconds"] = cycle_age
    record["broker_read_age_seconds"] = broker_age
    broker_stale = broker_age is None or broker_age > MAX_BROKER_READ_AGE_SECONDS
    cycle_stale = cycle_age is None or cycle_age > MAX_CYCLE_AGE_SECONDS
    record["broker_health"] = "STALE" if broker_stale else "FRESH"
    record["cycle_health"] = "STALE" if cycle_stale else "FRESH"
    # Preserve explicit terminal/reauth/reconnect reasons even when timestamps age.
    if record.get("reason") == "BROKER_REAUTH_REQUIRED":
        record.update(status="UNHEALTHY")
    elif record.get("status") in {"FAILED", "STOPPED"}:
        if cycle_age is None or cycle_age > MAX_CYCLE_AGE_SECONDS:
            record.update(status="UNHEALTHY", reason="DISPATCHER_CYCLE_STALE")
    elif (record.get("status") == "STARTING" and cycle_age is None
          and start_age is not None and start_age <= STARTUP_GRACE_SECONDS):
        record.update(status="STARTING")
    elif broker_stale and (cycle_age is not None or broker_age is not None
                           or (start_age is not None and start_age > MAX_BROKER_READ_AGE_SECONDS)):
        # Keep both independent health dimensions, but surface the broker-specific
        # cause even when a prolonged brokerage outage also stalls dispatch cycles.
        record.update(status="UNHEALTHY", reason="BROKER_READ_STALE")
    elif cycle_stale:
        record.update(status="UNHEALTHY", reason="DISPATCHER_CYCLE_STALE")
    return record
