"""MQL5 Economic Calendar snapshot loader (fail-closed).

Module: engine.runtime.news_sources
Responsibility: Load and validate economic calendar snapshots exported by MQL5,
    filtering for USD/EUR/JPY HIGH impact events and converting to UTC datetimes.
    Fails closed when snapshot is missing, corrupted, stale, or entirely expired.
Owner: aeterna-architect
Tier: Tier A
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, cast

logger = logging.getLogger("aeterna.runtime.news_sources")

_EXPECTED_SCHEMA_VERSION = 1
_EXPECTED_SOURCE = "MQL5_CALENDAR"
_EXPECTED_SOURCE_TIMEZONES = {"TRADE_SERVER", "UTC"}
DEFAULT_CURRENCIES: tuple[str, ...] = ("USD", "EUR", "JPY")
DEFAULT_MAX_AGE_HOURS: float = 24.0
_REQUIRED_IMPACT = "HIGH"

SnapshotStatus = Literal["OK", "FAIL_CLOSED"]


class CalendarSnapshotError(RuntimeError):
    """Raised when calendar snapshot validation fails in strict fail-closed mode."""

    def __init__(self, reason: str, message: str | None = None) -> None:
        self.reason = reason
        super().__init__(message or f"Calendar snapshot fail-closed: {reason}")


@dataclass(frozen=True)
class CalendarSnapshotResult:
    """Explicit fail-closed result of loading an economic calendar snapshot."""

    events: list[datetime]
    status: SnapshotStatus
    reason: str | None = None
    exported_at_utc: datetime | None = None
    source_timezone: str | None = None

    @property
    def is_fail_closed(self) -> bool:
        """True when entries must be blocked due to invalid, stale, or expired snapshot."""
        return self.status != "OK"


def _fail_closed(reason: str, log_detail: str = "") -> CalendarSnapshotResult:
    suffix = f" {log_detail}" if log_detail else ""
    logger.warning(
        "NEWS_SOURCE=NONE NEWS_STATUS=FAIL_CLOSED reason=%s%s", reason, suffix
    )
    return CalendarSnapshotResult(events=[], status="FAIL_CLOSED", reason=reason)


def load_calendar_snapshot_result(
    path: str | Path | None,
    currencies: Sequence[str] | None = None,
    *,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    now_utc: datetime | None = None,
) -> CalendarSnapshotResult:
    """Load, validate, and enforce freshness on an MQL5 calendar JSON snapshot."""
    if max_age_hours <= 0.0:
        raise ValueError(f"max_age_hours must be positive, got {max_age_hours}")
    eval_now = (
        datetime.now(UTC)
        if now_utc is None
        else (
            now_utc.replace(tzinfo=UTC)
            if now_utc.tzinfo is None
            else now_utc.astimezone(UTC)
        )
    )

    if path is None:
        return _fail_closed("path_none")
    file_path = Path(path)
    if not file_path.is_file():
        return _fail_closed("file_missing", f"path={file_path}")
    try:
        content = file_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return _fail_closed("read_error", f"error={exc}")
    if not content:
        return _fail_closed("file_empty", f"path={file_path}")
    try:
        raw_data: object = json.loads(content)
    except json.JSONDecodeError as exc:
        return _fail_closed("json_decode_error", f"error={exc}")
    if not isinstance(raw_data, dict):
        return _fail_closed("invalid_root_type")

    payload = cast(dict[str, object], raw_data)
    schema_ver = payload.get("schema_version")
    if (
        not isinstance(schema_ver, int)
        or isinstance(schema_ver, bool)
        or schema_ver != _EXPECTED_SCHEMA_VERSION
    ):
        return _fail_closed("invalid_schema_version", f"schema_version={schema_ver}")

    source_val = payload.get("source")
    if not isinstance(source_val, str) or source_val != _EXPECTED_SOURCE:
        return _fail_closed("invalid_source", f"source={source_val}")

    source_tz = payload.get("source_timezone")
    if not isinstance(source_tz, str) or source_tz not in _EXPECTED_SOURCE_TIMEZONES:
        return _fail_closed(
            "invalid_or_missing_source_timezone",
            f"source_timezone={source_tz}",
        )

    raw_exported_at = payload.get("exported_at_utc")
    if not raw_exported_at:
        return _fail_closed("missing_exported_at_utc")
    try:
        exported_at_utc = _parse_utc_datetime(raw_exported_at)
    except (ValueError, TypeError) as exc:
        return _fail_closed("invalid_exported_at_utc", f"error={exc}")

    age = eval_now - exported_at_utc
    if age > timedelta(hours=max_age_hours):
        return _fail_closed(
            "snapshot_stale",
            f"exported_at_utc={exported_at_utc.isoformat()} age_hours={age.total_seconds() / 3600.0:.2f} max_age_hours={max_age_hours}",
        )

    raw_offset_h = payload.get("source_timezone_offset_hours", 0)
    offset_hours = (
        float(raw_offset_h)
        if isinstance(raw_offset_h, (int, float)) and not isinstance(raw_offset_h, bool)
        else 0.0
    )

    events_raw = payload.get("events")
    if not isinstance(events_raw, list):
        return _fail_closed("events_not_a_list")

    allowed_currencies = {
        str(c).strip().upper()
        for c in (currencies if currencies is not None else DEFAULT_CURRENCIES)
        if str(c).strip()
    }
    valid_events: list[datetime] = []
    for item in cast(list[object], events_raw):
        if not isinstance(item, dict):
            continue
        ev = cast(dict[str, object], item)
        currency = str(ev.get("currency") or "").strip().upper()
        impact = str(ev.get("impact") or "").strip().upper()
        if currency not in allowed_currencies or impact != _REQUIRED_IMPACT:
            continue
        raw_ts = ev.get("timestamp_utc") or ev.get("timestamp") or ev.get("time")
        if not raw_ts:
            continue
        try:
            dt = _parse_utc_datetime(raw_ts, offset_hours=offset_hours)
            valid_events.append(dt)
        except (ValueError, TypeError) as exc:
            logger.warning("NEWS_EVENT_PARSE_REJECTED reason=%s", exc)
            continue

    valid_events.sort()
    if not valid_events or valid_events[-1] < eval_now:
        last_ev = valid_events[-1].isoformat() if valid_events else "NONE"
        return _fail_closed(
            "all_events_expired",
            f"event_count={len(valid_events)} last_event_utc={last_ev}",
        )

    logger.info("NEWS_TIMEZONE_CONVERTED source_timezone=%s", source_tz)
    logger.info(
        "NEWS_SOURCE=MQL5_SNAPSHOT NEWS_STATUS=OK event_count=%d",
        len(valid_events),
    )
    return CalendarSnapshotResult(
        events=valid_events,
        status="OK",
        reason=None,
        exported_at_utc=exported_at_utc,
        source_timezone=source_tz,
    )


def load_calendar_snapshot(
    path: str | Path | None,
    currencies: Sequence[str] | None = None,
    *,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    now_utc: datetime | None = None,
    raise_on_error: bool = False,
) -> list[datetime]:
    """Load, validate, and extract UTC event timestamps from an MQL5 calendar JSON snapshot.

    When ``raise_on_error=True``, raises ``CalendarSnapshotError`` on any fail-closed
    condition (missing, corrupted, stale, or all events expired).
    """
    result = load_calendar_snapshot_result(
        path,
        currencies=currencies,
        max_age_hours=max_age_hours,
        now_utc=now_utc,
    )
    if result.is_fail_closed and raise_on_error:
        raise CalendarSnapshotError(result.reason or "unknown")
    return result.events


def _parse_utc_datetime(raw: object, *, offset_hours: float = 0.0) -> datetime:
    """Parse raw timestamp into timezone-aware UTC datetime, failing fast on invalid format."""
    naive_tz = timezone(timedelta(hours=offset_hours)) if offset_hours != 0.0 else UTC
    if isinstance(raw, datetime):
        return (
            raw.replace(tzinfo=naive_tz).astimezone(UTC)
            if raw.tzinfo is None
            else raw.astimezone(UTC)
        )
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(raw, tz=UTC)
    if isinstance(raw, str):
        val = raw.strip()
        if not val:
            raise ValueError("Empty timestamp string")
        if val.endswith("Z"):
            val = val[:-1] + "+00:00"
        dt = datetime.fromisoformat(val)
        return (
            dt.replace(tzinfo=naive_tz).astimezone(UTC)
            if dt.tzinfo is None
            else dt.astimezone(UTC)
        )
    raise TypeError(f"Unsupported timestamp type: {type(raw)}")
