"""
Module: scripts.export_mt5_history
Responsibility: Read-only export of MT5 historical OHLCV bars to data/historical/<symbol>_<tf>.parquet.
Owner: aeterna-data
Tier: B
"""

from __future__ import annotations

import argparse
import importlib
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_HISTORY_DIR = Path("data/historical")
DEFAULT_BARS = 50000
ALLOWED_TIMEFRAMES: tuple[str, ...] = ("M1", "M5", "M15", "M30", "H1", "H4", "D1")


def _sanitize_symbol_stem(symbol: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_]", "", symbol.strip().lower())
    if not cleaned:
        raise ValueError(f"Invalid symbol for filename: {symbol!r}")
    return cleaned


def resolve_default_output_path(symbol: str, timeframe: str) -> Path:
    """Return safe default parquet path under data/historical/."""
    tf_norm = timeframe.strip().upper()
    if tf_norm not in ALLOWED_TIMEFRAMES:
        raise ValueError(
            f"Unsupported timeframe '{timeframe}'. Allowed: {ALLOWED_TIMEFRAMES}"
        )
    return (
        DEFAULT_HISTORY_DIR
        / f"{_sanitize_symbol_stem(symbol)}_{tf_norm.lower()}.parquet"
    )


def _parse_utc_datetime(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _rates_to_dataframe(rates: Any) -> Any:
    pd: Any = importlib.import_module("pandas")
    df: Any = pd.DataFrame(rates)
    required_cols = {"time", "open", "high", "low", "close", "tick_volume"}
    missing = required_cols - set(df.columns)
    if missing:
        raise ValueError(f"MT5 rates missing required columns: {sorted(missing)}")
    df["timestamp_utc"] = pd.to_datetime(df["time"], unit="s", utc=True).dt.strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    cols = ["timestamp_utc", "open", "high", "low", "close", "tick_volume"]
    for optional_col in ("spread", "real_volume"):
        if optional_col in df.columns:
            cols.append(optional_col)
    out: Any = df[cols].sort_values("timestamp_utc").reset_index(drop=True)
    if out.empty:
        raise ValueError("Converted DataFrame is empty")
    return out


def _write_dataset(df: Any, output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        df.to_parquet(output_path, index=False, compression="snappy")
        return output_path
    except ImportError as exc:
        csv_path = output_path.with_suffix(".csv")
        print(
            f"[WARN] Parquet engine unavailable ({exc}); writing CSV fallback: {csv_path}"
        )
        df.to_csv(csv_path, index=False)
        return csv_path


def export_history(
    symbol: str,
    timeframe: str,
    start: datetime | None = None,
    end: datetime | None = None,
    bars: int | None = None,
    output_path: Path | None = None,
) -> Path:
    """Connect read-only to MT5, fetch historical bars, and write parquet (or CSV fallback)."""
    tf_norm = timeframe.strip().upper()
    if tf_norm not in ALLOWED_TIMEFRAMES:
        raise ValueError(
            f"Unsupported timeframe '{timeframe}'. Allowed: {ALLOWED_TIMEFRAMES}"
        )
    if not symbol.strip():
        raise ValueError("Symbol must be non-empty")

    mt5: Any = importlib.import_module("MetaTrader5")
    mt5_tf = getattr(mt5, f"TIMEFRAME_{tf_norm}", None)
    if mt5_tf is None:
        raise ValueError(f"MT5 timeframe constant missing for {tf_norm}")

    dest = (
        output_path
        if output_path is not None
        else resolve_default_output_path(symbol, tf_norm)
    )
    if not mt5.initialize():
        raise RuntimeError(f"MT5 initialize() failed: {mt5.last_error()}")

    try:
        if mt5.symbol_info(symbol) is None:
            raise ValueError(
                f"MT5 symbol not found (fail-closed, no fallback): {symbol}"
            )
        if not mt5.symbol_select(symbol, True):
            raise RuntimeError(
                f"MT5 symbol_select('{symbol}', True) failed: {mt5.last_error()}"
            )

        if start is not None:
            end_utc = end if end is not None else datetime.now(UTC)
            if start >= end_utc:
                raise ValueError(
                    f"start ({start.isoformat()}) must be before end ({end_utc.isoformat()})"
                )
            rates: Any = mt5.copy_rates_range(symbol, mt5_tf, start, end_utc)
        else:
            count = bars if bars is not None else DEFAULT_BARS
            if count <= 0:
                raise ValueError(f"bars must be > 0, got {count}")
            rates = mt5.copy_rates_from_pos(symbol, mt5_tf, 0, count)

        if rates is None or len(rates) == 0:
            raise RuntimeError(
                f"MT5 returned 0 bars for {symbol} {tf_norm}: {mt5.last_error()}"
            )

        df = _rates_to_dataframe(rates)
        return _write_dataset(df, dest)
    finally:
        mt5.shutdown()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only MT5 historical bar exporter."
    )
    parser.add_argument(
        "--symbol",
        default="EURUSDm",
        help="Exact MT5 broker symbol (default: EURUSDm).",
    )
    parser.add_argument(
        "--timeframe",
        default="M15",
        choices=ALLOWED_TIMEFRAMES,
        help="Timeframe to export (default: M15).",
    )
    parser.add_argument(
        "--start", default=None, help="UTC start ISO date/datetime (e.g. 2024-12-01)."
    )
    parser.add_argument(
        "--end", default=None, help="UTC end ISO date/datetime (default: now UTC)."
    )
    parser.add_argument(
        "--bars",
        type=int,
        default=None,
        help=f"Number of recent bars (default: {DEFAULT_BARS}).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional output path under data/historical/.",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    if args.start is not None and args.bars is not None:
        raise SystemExit("[ERROR] --start and --bars are mutually exclusive.")
    start_dt = _parse_utc_datetime(args.start) if args.start is not None else None
    end_dt = _parse_utc_datetime(args.end) if args.end is not None else None
    written = export_history(
        symbol=args.symbol,
        timeframe=args.timeframe,
        start=start_dt,
        end=end_dt,
        bars=args.bars,
        output_path=args.output,
    )
    print(f"SYMBOL={args.symbol}")
    print(f"TIMEFRAME={args.timeframe}")
    print(f"OUTPUT={written}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
