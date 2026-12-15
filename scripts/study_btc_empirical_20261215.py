# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportOperatorIssue=false
# pyright: reportAttributeAccessIssue=false
# pyright: reportArgumentType=false
# pyright: reportCallIssue=false
# pyright: reportUnknownLambdaType=false
# pyright: reportIndexIssue=false
# pyright: reportMissingTypeArgument=false
"""BTCUSDT empirical behavior study (descriptive only, no strategy/PnL)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

DB_PATH = Path("data/market_data.db")
FEE_RT_FRAC = 0.0010  # 10 bps roundtrip taker-only lower bound (5 bps/side)
ATR_PERIOD = 14
HORIZONS = (30, 60, 120)
TRAIL_WINDOW = 1440
MIN_TRAIN = 500
SESSION_EDGES = ((0, 7, "ASIA"), (7, 13, "EU"), (13, 20, "US"), (20, 24, "LATE"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def audit_db(db_path: Path = DB_PATH) -> dict[str, object]:
    logical = {
        "klines": "MISSING_NO_KLINE_TABLE (derivable from aggTrades_m1 only)",
        "aggTrades": "PARTIAL (aggregated M1 only; raw aggTrades not stored)",
        "bookTicker": "MISSING",
        "openInterest": "MISSING",
        "funding": "MISSING",
        "liquidations": "MISSING",
    }
    tables: dict[str, object] = {}
    if not db_path.exists():
        return {"ok": False, "error": "DB_MISSING", "tables": tables, "logical": logical}
    with sqlite3.connect(db_path) as conn:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        for name in names:
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({name})")]
            ts_col = next((c for c in cols if "ts_" in c or c in {"timestamp_utc", "ts_minute_utc"}), None)
            count = int(conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0])
            rng: dict[str, object] = {"rows": count, "ts_col": ts_col}
            if ts_col:
                rng["min_ts"] = conn.execute(f"SELECT MIN({ts_col}) FROM {name}").fetchone()[0]
                rng["max_ts"] = conn.execute(f"SELECT MAX({ts_col}) FROM {name}").fetchone()[0]
            tables[name] = rng
    main = tables.get("binance_aggtrades_m1", {})
    rows = int(main.get("rows", 0)) if isinstance(main, dict) else 0  # type: ignore[arg-type]
    return {"ok": True, "tables": tables, "logical": logical, "m1_rows": rows}


def load_m1(db_path: Path = DB_PATH) -> pd.DataFrame:
    with sqlite3.connect(db_path) as conn:
        df = pd.read_sql_query(
            """
            SELECT ts_minute_utc, open, high, low, close, volume,
                   trade_count, taker_buy_qty, taker_sell_qty, cvd_qty
            FROM binance_aggtrades_m1 ORDER BY ts_minute_utc
            """,
            conn,
            parse_dates=["ts_minute_utc"],
        )
    df = df.rename(columns={"ts_minute_utc": "ts"})
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    return df.sort_values("ts").drop_duplicates("ts").reset_index(drop=True)


def _atr(df: pd.DataFrame) -> np.ndarray:
    prev = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)
    return tr.rolling(ATR_PERIOD).mean().to_numpy(dtype=float)


def resample_bars(df: pd.DataFrame, minutes: int) -> pd.DataFrame:
    if minutes == 1:
        out = df.copy()
    else:
        out = (
            df.set_index("ts")
            .resample(f"{minutes}min", label="left", closed="left")
            .agg(
                open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"),
                volume=("volume", "sum"), trade_count=("trade_count", "sum"),
                taker_buy_qty=("taker_buy_qty", "sum"), taker_sell_qty=("taker_sell_qty", "sum"),
                cvd_qty=("cvd_qty", "sum"),
            )
            .dropna(subset=["open"])
            .reset_index()
        )
    out["atr14"] = _atr(out)
    return out.reset_index(drop=True)


def fee_only_cost_stats(atr_frac: np.ndarray) -> dict[str, object]:
    x = atr_frac[np.isfinite(atr_frac) & (atr_frac > 0)]
    if len(x) == 0:
        return {"median_cost_r_fee_only": None, "p90_cost_r_fee_only": None, "floor_pass_median_le_0.20": False}
    cost = FEE_RT_FRAC / (1.5 * x)
    med = float(np.median(cost))
    return {
        "median_cost_r_fee_only": med,
        "p90_cost_r_fee_only": float(np.percentile(cost, 90)),
        "floor_pass_median_le_0.20": bool(med <= 0.20),
        "floor_pass_median_le_0.15": bool(med <= 0.15),
    }


def autocorr(x: pd.Series, lag: int) -> float | None:
    s = x.dropna()
    if len(s) <= lag + 10:
        return None
    v = float(s.corr(s.shift(lag)))
    return v if np.isfinite(v) else None


def trailing_quantile(values: np.ndarray, q: float) -> np.ndarray:
    s = pd.Series(values, dtype=float)
    return s.shift(1).rolling(TRAIL_WINDOW, min_periods=MIN_TRAIN).quantile(q).to_numpy(dtype=float)


def session_name(hour: int) -> str:
    for lo, hi, name in SESSION_EDGES:
        if lo <= hour < hi:
            return name
    return "LATE"


def mfe_mae(df: pd.DataFrame, idx: int, direction: str, horizon: int) -> dict[str, float] | None:
    atr = float(df.at[idx, "atr14"]) if "atr14" in df else float("nan")
    if not np.isfinite(atr) or atr <= 0 or idx + horizon >= len(df):
        return None
    ref = float(df.at[idx, "close"])
    if ref <= 0:
        return None
    fut_hi = float(df.iloc[idx + 1 : idx + horizon + 1]["high"].max())
    fut_lo = float(df.iloc[idx + 1 : idx + horizon + 1]["low"].min())
    if direction == "LONG":
        mfe_bps = (fut_hi - ref) / ref * 10000.0
        mae_bps = (fut_lo - ref) / ref * 10000.0
        mfe_atr = (fut_hi - ref) / atr
        mae_atr = (fut_lo - ref) / atr
    else:
        mfe_bps = (ref - fut_lo) / ref * 10000.0
        mae_bps = (ref - fut_hi) / ref * 10000.0
        mfe_atr = (ref - fut_lo) / atr
        mae_atr = (ref - fut_hi) / atr
    return {"mfe_bps": float(mfe_bps), "mae_bps": float(mae_bps), "mfe_atr": float(mfe_atr), "mae_atr": float(mae_atr)}


def event_diagnostics(df: pd.DataFrame) -> dict[str, object]:
    d = df.copy().reset_index(drop=True)
    if "atr14" not in d:
        d["atr14"] = _atr(d)
    vol = d["volume"].to_numpy(dtype=float)
    disp = np.abs(d["close"].to_numpy(dtype=float) - d["open"].to_numpy(dtype=float))
    imb = np.where(vol > 0, d["cvd_qty"].to_numpy(dtype=float) / np.where(vol == 0, np.nan, vol), np.nan)
    vol_q95 = trailing_quantile(vol, 0.95)
    disp_q25 = trailing_quantile(disp, 0.25)
    imb_q95 = trailing_quantile(np.abs(imb), 0.95)
    atr_q30 = trailing_quantile(d["atr14"].to_numpy(dtype=float), 0.30)
    classes: dict[str, list[int]] = {"burst_cont": [], "burst_fade": [], "absorption_fade": [], "compression_break_cont": [], "compression_break_fade": []}
    dirs: dict[tuple[str, int], str] = {}
    n = len(d)
    for i in range(TRAIL_WINDOW, n - 1):
        if not np.isfinite(vol_q95[i]) or not np.isfinite(disp_q25[i]) or not np.isfinite(imb_q95[i]) or not np.isfinite(atr_q30[i]):
            continue
        cvd = float(d.at[i, "cvd_qty"])
        hour = int(d.at[i, "ts"].hour)
        is_burst = vol[i] >= vol_q95[i] and np.isfinite(imb[i]) and abs(float(imb[i])) >= imb_q95[i]
        is_absorb = vol[i] >= vol_q95[i] and disp[i] <= disp_q25[i] and cvd != 0
        if is_burst:
            cont = "LONG" if cvd > 0 else "SHORT"
            classes["burst_cont"].append(i); dirs[("burst_cont", i)] = cont
            classes["burst_fade"].append(i); dirs[("burst_fade", i)] = "SHORT" if cont == "LONG" else "LONG"
        if is_absorb:
            fade_dir = "SHORT" if cvd > 0 else "LONG"
            classes["absorption_fade"].append(i); dirs[("absorption_fade", i)] = fade_dir
        is_compressed = float(d.at[i, "atr14"]) <= atr_q30[i]
        is_overlap = 7 <= hour < 20
        body = float(d.at[i, "close"]) - float(d.at[i, "open"])
        if is_compressed and is_overlap and body != 0:
            cont = "LONG" if body > 0 else "SHORT"
            classes["compression_break_cont"].append(i); dirs[("compression_break_cont", i)] = cont
            classes["compression_break_fade"].append(i); dirs[("compression_break_fade", i)] = "SHORT" if cont == "LONG" else "LONG"
    out: dict[str, object] = {}
    for name, idxs in classes.items():
        entry: dict[str, object] = {"n": len(idxs)}
        for hz in HORIZONS:
            vals = []
            for i in idxs:
                direction = dirs[(name, i)]
                m = mfe_mae(d, i, direction, hz)
                if m is not None:
                    vals.append(m)
            if vals:
                mfe_bps = np.array([v["mfe_bps"] for v in vals], dtype=float)
                mae_bps = np.array([v["mae_bps"] for v in vals], dtype=float)
                mfe_atr = np.array([v["mfe_atr"] for v in vals], dtype=float)
                mae_atr = np.array([v["mae_atr"] for v in vals], dtype=float)
                entry[f"{hz}m"] = {
                    "n": len(vals),
                    "mfe_bps": {
                        "p25": float(np.percentile(mfe_bps, 25)),
                        "median": float(np.median(mfe_bps)),
                        "p75": float(np.percentile(mfe_bps, 75)),
                    },
                    "mae_bps": {
                        "p25": float(np.percentile(mae_bps, 25)),
                        "median": float(np.median(mae_bps)),
                        "p75": float(np.percentile(mae_bps, 75)),
                    },
                    "mfe_atr": {
                        "p25": float(np.percentile(mfe_atr, 25)),
                        "median": float(np.median(mfe_atr)),
                        "p75": float(np.percentile(mfe_atr, 75)),
                    },
                    "mae_atr": {
                        "p25": float(np.percentile(mae_atr, 25)),
                        "median": float(np.median(mae_atr)),
                        "p75": float(np.percentile(mae_atr, 75)),
                    },
                    "mfe_r_1r_1p5atr": {
                        "p25": float(np.percentile(mfe_atr, 25) / 1.5),
                        "median": float(np.median(mfe_atr) / 1.5),
                        "p75": float(np.percentile(mfe_atr, 75) / 1.5),
                    },
                    "mae_r_1r_1p5atr": {
                        "p25": float(np.percentile(mae_atr, 25) / 1.5),
                        "median": float(np.median(mae_atr) / 1.5),
                        "p75": float(np.percentile(mae_atr, 75) / 1.5),
                    },
                }
            else:
                entry[f"{hz}m"] = {"n": 0}
        out[name] = entry
    return out


def main() -> int:
    audit = audit_db(DB_PATH)
    m1 = load_m1(DB_PATH)
    cost: dict[str, object] = {}
    ac: dict[str, object] = {}
    for minutes, label in ((1, "M1"), (5, "M5"), (15, "M15"), (60, "H1")):
        bars = resample_bars(m1, minutes)
        atr_frac = bars["atr14"].to_numpy(dtype=float) / bars["close"].to_numpy(dtype=float)
        cost[label] = {"bars": len(bars), "median_atr_bps": float(np.nanmedian(atr_frac) * 10000) if len(bars) else None, **fee_only_cost_stats(atr_frac)}
        rets = np.log(bars["close"].astype(float)).diff()
        ac[label] = {f"lag{lag}": autocorr(rets, lag) for lag in (1, 2, 4, 8)}
    # session + ATR-state lag1 on M15 (descriptive)
    m15 = resample_bars(m1, 15)
    rets15 = np.log(m15["close"].astype(float)).diff()
    sess: dict[str, object] = {}
    for lo, hi, name in SESSION_EDGES:
        mask = (m15["ts"].dt.hour >= lo) & (m15["ts"].dt.hour < hi)
        sess[name] = {"n_bars": int(mask.sum()), "lag1": autocorr(rets15[mask], 1)}
    fund_mask = ((m15["ts"].dt.hour * 60 + m15["ts"].dt.minute - 0) % 480)
    fund_mask = np.minimum(fund_mask, 480 - fund_mask) <= 30
    atr_pct = pd.Series(m15["atr14"].to_numpy(dtype=float)).rolling(500, min_periods=100).rank(pct=True).to_numpy(dtype=float)
    def _lag1(mask: np.ndarray) -> float | None:
        return autocorr(rets15[mask], 1) if int(mask.sum()) > 30 else None

    regime = {
        "sessions_lag1": sess,
        "funding_window_lag1": _lag1(fund_mask),
        "non_funding_lag1": _lag1(~fund_mask),
        "atr_compressed_lag1": _lag1(atr_pct <= 0.30),
        "atr_expanding_lag1": _lag1(atr_pct >= 0.70),
    }
    events = event_diagnostics(m1)
    result = {
        "ok": True,
        "symbol": "BTCUSDT",
        "venue": "binance_futures_usdt_m (archive)",
        "db_sha256": sha256_file(DB_PATH) if DB_PATH.exists() else None,
        "audit": audit,
        "cost_floor_fee_only": cost,
        "autocorr": ac,
        "regime_m15": regime,
        "events": events,
        "backfill_needed": {
            "klines": "derive from aggTrades_m1 if needed; separate table not present",
            "bookTicker_openInterest_funding_liquidations": "MISSING - external backfill required before forced-flow claims",
            "min_days_for_payer_gate": ">=60-90 days recommended; current 7 days is descriptive only",
        },
    }
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
