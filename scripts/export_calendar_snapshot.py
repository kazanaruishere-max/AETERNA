"""Export USD, EUR, and JPY HIGH MQL5 calendar events into the AETERNA snapshot contract."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import requests

CALENDAR_URL = "https://www.mql5.com/en/economic-calendar"
DATA_URL = "https://www.mql5.com/en/economic-calendar/content"
OUTPUT_PATH = Path("data/calendar_snapshot.json")
HIGH_IMPORTANCE = 8
USD_CURRENCY = 1
EUR_CURRENCY = 2
JPY_CURRENCY = 4
CURRENCY_BITMASK_MAP: dict[str, int] = {
    "USD": USD_CURRENCY,
    "EUR": EUR_CURRENCY,
    "JPY": JPY_CURRENCY,
}
DEFAULT_CURRENCIES: tuple[str, ...] = ("USD", "EUR", "JPY")
DEFAULT_MAX_AGE_HOURS: float = 12.0
REQUIRED_EVENT_FIELDS: tuple[str, ...] = (
    "Id",
    "EventType",
    "EventName",
    "CurrencyCode",
    "Importance",
    "ReleaseDate",
)


def _iso_no_z(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S")


def resolve_currency_bitmask(currencies: tuple[str, ...]) -> int:
    """Compute explicit MQL5 currency bitmask; fail-closed on empty or unknown code."""
    if not currencies:
        raise ValueError("At least one currency must be specified")
    bitmask = 0
    for code in currencies:
        normalized = code.strip().upper()
        if normalized not in CURRENCY_BITMASK_MAP:
            raise ValueError(
                f"Unsupported currency '{code}'. Allowed: {sorted(CURRENCY_BITMASK_MAP)}"
            )
        bitmask |= CURRENCY_BITMASK_MAP[normalized]
    return bitmask


def fetch_events(
    session: requests.Session,
    currencies: tuple[str, ...] = DEFAULT_CURRENCIES,
) -> list[dict[str, Any]]:
    """Fetch raw MQL5 economic calendar events for the requested allowlisted currencies."""
    now = datetime.now(UTC)
    currency_mask = resolve_currency_bitmask(currencies)
    payload = {
        "date_mode": "1",
        "from": _iso_no_z(now - timedelta(days=1)),
        "to": _iso_no_z(now + timedelta(days=7)),
        "importance": str(HIGH_IMPORTANCE),
        "currencies": str(currency_mask),
    }
    headers = {
        "X-Requested-With": "XMLHttpRequest",
        "Referer": CALENDAR_URL,
    }
    response = session.post(DATA_URL, data=payload, headers=headers, timeout=30)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, list):
        raise TypeError("MQL5 calendar response is not a list")
    return cast(list[dict[str, Any]], data)


def _validate_raw_event(raw: object) -> dict[str, Any]:
    """Fail-closed validation that an API event object contains all required fields."""
    if not isinstance(raw, dict):
        raise TypeError(f"MQL5 event item must be a dict, got {type(raw).__name__}")
    event_dict = cast(dict[str, Any], raw)
    missing = [
        field
        for field in REQUIRED_EVENT_FIELDS
        if field not in event_dict
        or event_dict[field] is None
        or event_dict[field] == ""
    ]
    if missing:
        raise ValueError(f"MQL5 event missing required field(s): {', '.join(missing)}")
    return event_dict


def build_snapshot(
    raw_events: list[dict[str, Any]],
    allowed_currencies: tuple[str, ...] = DEFAULT_CURRENCIES,
) -> dict[str, Any]:
    """Build deterministic AETERNA calendar snapshot filtered to allowlisted currencies."""
    allowed_set = {code.strip().upper() for code in allowed_currencies}
    if not allowed_set or not allowed_set.issubset(CURRENCY_BITMASK_MAP):
        raise ValueError(f"Invalid allowed_currencies: {allowed_currencies}")
    events: list[dict[str, Any]] = []
    for raw in raw_events:
        validated = _validate_raw_event(raw)
        currency = str(validated["CurrencyCode"]).strip().upper()
        importance = str(validated["Importance"]).strip().lower()
        if currency not in allowed_set or importance != "high":
            continue
        released = datetime.fromtimestamp(int(validated["ReleaseDate"]) / 1000, tz=UTC)
        events.append(
            {
                "id": validated["Id"],
                "event_id": validated["EventType"],
                "name": validated["EventName"],
                "currency": currency,
                "impact": "HIGH",
                "timestamp_utc": released.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )
    events.sort(
        key=lambda event: (
            str(event["timestamp_utc"]),
            str(event["currency"]),
            str(event["id"]),
        )
    )
    return {
        "schema_version": 1,
        "source": "MQL5_CALENDAR",
        "source_timezone": "UTC",
        "export_method": "MQL5_WEB_CALENDAR_CONTENT_UTC",
        "exported_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "events": events,
    }


def is_snapshot_fresh(
    output_path: Path,
    *,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    currencies: tuple[str, ...] = DEFAULT_CURRENCIES,
) -> bool:
    """Return True when an existing snapshot passes fail-closed freshness and expiry checks."""
    from engine.runtime.news_sources import load_calendar_snapshot_result

    result = load_calendar_snapshot_result(
        output_path,
        currencies=currencies,
        max_age_hours=max_age_hours,
    )
    return not result.is_fail_closed


def refresh_calendar_snapshot(
    output_path: Path = OUTPUT_PATH,
    *,
    currencies: tuple[str, ...] = DEFAULT_CURRENCIES,
    if_stale: bool = False,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
) -> dict[str, Any] | None:
    """Fetch and atomically write the MQL5 calendar snapshot JSON.

    When ``if_stale=True`` and ``output_path`` is already fresh with future events,
    skips network fetch and returns ``None``.
    """
    if if_stale and is_snapshot_fresh(
        output_path, max_age_hours=max_age_hours, currencies=currencies
    ):
        return None
    session = requests.Session()
    resp = session.get(CALENDAR_URL, timeout=30)
    resp.raise_for_status()
    snapshot = build_snapshot(
        fetch_events(session, currencies=currencies), allowed_currencies=currencies
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(output_path)
    return snapshot


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export USD+EUR+JPY HIGH MQL5 calendar snapshot (explicit UTC)."
    )
    parser.add_argument(
        "--currencies",
        nargs="+",
        default=list(DEFAULT_CURRENCIES),
        help="Allowlisted currencies to export (default: USD EUR JPY).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=OUTPUT_PATH,
        help="Destination JSON path (default: data/calendar_snapshot.json).",
    )
    parser.add_argument(
        "--if-stale",
        action="store_true",
        help="Skip fetch if existing snapshot is still valid, fresh, and unexpired.",
    )
    parser.add_argument(
        "--max-age-hours",
        type=float,
        default=DEFAULT_MAX_AGE_HOURS,
        help="Freshness threshold in hours for --if-stale (default: 12.0).",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    currencies = tuple(str(c).strip().upper() for c in args.currencies)
    output_path: Path = args.output
    snapshot = refresh_calendar_snapshot(
        output_path=output_path,
        currencies=currencies,
        if_stale=bool(args.if_stale),
        max_age_hours=float(args.max_age_hours),
    )
    if snapshot is None:
        print(f"CALENDAR_STATUS=FRESH_SKIP OUTPUT={output_path}")
        return 0
    print(f"CALENDAR_EVENTS={len(snapshot['events'])}")
    print(f"CURRENCIES={','.join(currencies)}")
    print(f"OUTPUT={output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
