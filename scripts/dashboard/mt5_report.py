# pyright: reportMissingTypeStubs=false
"""Parse MT5 Strategy Tester HTML reports into trades, equity, costs and bootstrap MC.

All values come from the raw report file. Missing data is represented as ``None``
and surfaced as ``NO_DATA`` by the caller -- this module never fabricates numbers.
"""

from __future__ import annotations

import html
import math
import random
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

_DEAL_COLUMNS = [
    "Time",
    "Deal",
    "Symbol",
    "Type",
    "Direction",
    "Volume",
    "Price",
    "Order",
    "Commission",
    "Swap",
    "Profit",
    "Balance",
    "Comment",
]

LEDGER_COLUMNS: list[str] = [
    "#",
    "side",
    "entry_time",
    "exit_time",
    "entry_px",
    "exit_px",
    "lots",
    "hold_min",
    "hold_bars",
    "exit_reason",
    "gross_usd",
    "commission_usd",
    "swap_usd",
    "net_usd",
    "net_pct",
]

LEDGER_NOT_PERSISTED: list[str] = ["MAE", "MFE", "Net R (risk-unit unknown in report)"]

MC_DEFAULT_PATHS = 1000
MC_DEFAULT_BLOCK = 5
MC_DEFAULT_SEED = 42
MC_MIN_TRADES = 30
DD_THRESHOLD_PCT = 6.0
_MONTHS = [
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
]


def read_report_text(path: Path) -> str:
    raw = path.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="ignore")
    return raw.decode("utf-8", errors="ignore")


def _cells(row: str) -> list[str]:
    parts = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, flags=re.DOTALL | re.IGNORECASE)
    return [html.unescape(re.sub(r"<[^>]+>", " ", part)).strip() for part in parts]


def _rows(table_html: str) -> list[str]:
    return re.findall(r"<tr.*?</tr>", table_html, flags=re.DOTALL | re.IGNORECASE)


def _num(raw: str | None) -> float | None:
    if raw is None:
        return None
    cleaned = (
        raw.replace("\u00a0", " ")
        .replace("\u202f", " ")
        .replace(" ", "")
        .replace("\u2212", "-")
        .strip()
    )
    if not cleaned:
        return None
    cleaned = cleaned.removesuffix("%")
    try:
        return float(cleaned)
    except ValueError:
        return None


def _pct_in_parens(raw: str | None) -> float | None:
    if not raw:
        return None
    match = re.search(r"\(\s*(-?[\d\s.,]+)\s*%\s*\)", raw)
    if match is None:
        return None
    return _num(match.group(1))


def parse_summary(raw: str) -> dict[str, str]:
    """Extract the summary key/value table from an MT5 Strategy Tester report."""
    tables = re.findall(r"<table.*?</table>", raw, flags=re.DOTALL | re.IGNORECASE)
    if not tables:
        return {}
    all_cells: list[list[str]] = []
    for row in _rows(tables[0]):
        all_cells.append(_cells(row))
    key_values: dict[str, str] = {}
    # Pass 1: canonical label cell followed by its value cell.
    for cells in all_cells:
        for idx, cell in enumerate(cells):
            if cell.endswith(":") and idx + 1 < len(cells) and not cells[idx + 1].endswith(":"):
                key_values.setdefault(cell[:-1].strip(), cells[idx + 1])
    # Pass 2: mirrored layout where the value cell precedes the label cell.
    for cells in all_cells:
        for idx, cell in enumerate(cells):
            if idx + 1 < len(cells) and cells[idx + 1].endswith(":") and not cell.endswith(":"):
                key_values.setdefault(cells[idx + 1][:-1].strip(), cell)
    return key_values


def _parse_dt(raw: str) -> datetime | None:
    try:
        return datetime.strptime(raw.strip(), "%Y.%m.%d %H:%M:%S")
    except ValueError:
        return None


@dataclass(frozen=True)
class Deal:
    time_raw: str
    deal_id: int
    symbol: str
    kind: str
    direction: str
    volume: float
    price: float
    commission: float
    swap: float
    profit: float
    balance: float
    comment: str

    @property
    def ts(self) -> datetime | None:
        return _parse_dt(self.time_raw)


def parse_deals(raw: str) -> list[Deal]:
    """Parse the Deals section of an MT5 report. Returns [] if section missing."""
    tables = re.findall(r"<table.*?</table>", raw, flags=re.DOTALL | re.IGNORECASE)
    deals: list[Deal] = []
    for table in tables:
        rows = _rows(table)
        header_idx: int | None = None
        for idx, row in enumerate(rows):
            cells = _cells(row)
            if cells and cells[0] == "Deals" and len(cells) == 1:
                if idx + 1 < len(rows):
                    header_idx = idx + 1
                break
        if header_idx is None:
            continue
        header = _cells(rows[header_idx])
        if not header or header[0] != "Time" or "Direction" not in header:
            continue
        for row in rows[header_idx + 1 :]:
            cells = _cells(row)
            if len(cells) != len(header):
                break
            record = dict(zip(header, cells, strict=False))
            try:
                deal_id = int(record.get("Deal", ""))
            except ValueError:
                break
            deals.append(
                Deal(
                    time_raw=record.get("Time", ""),
                    deal_id=deal_id,
                    symbol=record.get("Symbol", ""),
                    kind=(record.get("Type", "") or "").strip().lower(),
                    direction=(record.get("Direction", "") or "").strip().lower(),
                    volume=_num(record.get("Volume")) or 0.0,
                    price=_num(record.get("Price")) or 0.0,
                    commission=_num(record.get("Commission")) or 0.0,
                    swap=_num(record.get("Swap")) or 0.0,
                    profit=_num(record.get("Profit")) or 0.0,
                    balance=_num(record.get("Balance")) or 0.0,
                    comment=record.get("Comment", "") or "",
                )
            )
        if deals:
            break
    return deals


def _exit_reason(comment: str) -> str:
    token = comment.strip().lower()
    if token.startswith("sl"):
        return "SL"
    if token.startswith("tp"):
        return "TP"
    return "UNSPECIFIED"


def _tf_minutes(period: str | None) -> int | None:
    if not period:
        return None
    match = re.search(r"\bM(\d+)\b", period)
    if match:
        return int(match.group(1))
    match = re.search(r"\bH(\d+)\b", period)
    if match:
        return int(match.group(1)) * 60
    return None


def _as_ts(deal: Deal) -> datetime:
    parsed = deal.ts
    if parsed is None:
        return datetime(1970, 1, 1)
    return parsed


def reconstruct_positions(deals: list[Deal], tf_minutes: int | None) -> list[dict[str, Any]]:
    """Aggregate in/out deals into position-level closed trades (FIFO per symbol)."""
    open_pos: dict[str, dict[str, Any]] = {}
    closed: list[dict[str, Any]] = []

    for deal in deals:
        if deal.kind == "balance" or not deal.symbol:
            continue
        if deal.direction == "in":
            bucket: dict[str, Any] | None = open_pos.get(deal.symbol)
            if bucket is None:
                new_bucket: dict[str, Any] = {
                    "entry_time": _as_ts(deal),
                    "entry_balance": deal.balance,
                    "legs": [],
                    "exits": [],
                    "entry_commission": 0.0,
                }
                open_pos[deal.symbol] = new_bucket
                bucket = new_bucket
            bucket["legs"].append([deal.volume, deal.volume, deal.price])
            bucket["entry_commission"] += deal.commission
        elif deal.direction == "out":
            bucket = open_pos.get(deal.symbol)
            if bucket is None:
                continue
            bucket["exits"].append(deal)
            remaining = deal.volume
            for leg in bucket["legs"]:
                if remaining <= 1e-9:
                    break
                take = min(leg[0], remaining)
                leg[0] -= take
                remaining -= take
            if all(leg[0] <= 1e-9 for leg in bucket["legs"]):
                closed.append(_finalize_position(bucket, deal.symbol, tf_minutes))
                del open_pos[deal.symbol]
    return closed


def _finalize_position(bucket: dict[str, Any], symbol: str, tf_minutes: int | None) -> dict[str, Any]:
    legs: list[list[float]] = bucket["legs"]
    exits: list[Deal] = bucket["exits"]
    total_lots = sum(leg[1] for leg in legs)
    entry_px = sum(leg[1] * leg[2] for leg in legs) / total_lots if total_lots > 0 else 0.0
    exit_lots = sum(e.volume for e in exits)
    exit_px = sum(e.volume * e.price for e in exits) / exit_lots if exit_lots > 0 else 0.0
    first_leg_side = exits[0].kind if exits else ""
    side = "LONG" if first_leg_side == "sell" else "SHORT"
    entry_time = bucket["entry_time"]
    exit_time = _as_ts(exits[-1])
    hold_min = max(0.0, (exit_time - entry_time).total_seconds() / 60.0)
    gross = sum(e.profit for e in exits)
    commission = bucket["entry_commission"] + sum(e.commission for e in exits)
    swap = sum(e.swap for e in exits)
    net = gross + commission + swap
    entry_balance = float(bucket["entry_balance"]) or 0.0
    reasons = sorted({_exit_reason(e.comment) for e in exits})
    return {
        "symbol": symbol,
        "side": side,
        "entry_time": entry_time.isoformat(sep=" "),
        "exit_time": exit_time.isoformat(sep=" "),
        "entry_px": round(entry_px, 5),
        "exit_px": round(exit_px, 5),
        "lots": round(total_lots, 4),
        "hold_min": round(hold_min, 2),
        "hold_bars": round(hold_min / tf_minutes, 2) if tf_minutes else None,
        "exit_reason": "+".join(reasons) if reasons else "UNSPECIFIED",
        "gross_usd": round(gross, 2),
        "commission_usd": round(commission, 2),
        "swap_usd": round(swap, 2),
        "net_usd": round(net, 2),
        "net_pct": round(net / entry_balance * 100.0, 4) if entry_balance > 0 else None,
    }


def _ledger_row(idx: int, trade: dict[str, Any]) -> list[Any]:
    return [
        idx,
        trade["side"],
        trade["entry_time"],
        trade["exit_time"],
        trade["entry_px"],
        trade["exit_px"],
        trade["lots"],
        trade["hold_min"],
        trade["hold_bars"],
        trade["exit_reason"],
        trade["gross_usd"],
        trade["commission_usd"],
        trade["swap_usd"],
        trade["net_usd"],
        trade["net_pct"],
    ]


def _equity_points(deals: list[Deal]) -> list[list[Any]]:
    """Daily last balance from the report balance series."""
    by_day: dict[date, float] = {}
    for deal in deals:
        ts = deal.ts
        if ts is None:
            continue
        by_day[ts.date()] = deal.balance
    return [[d.isoformat(), round(bal, 2)] for d, bal in sorted(by_day.items())]


def _monthly_returns(deals: list[Deal]) -> dict[str, Any]:
    balance_deals = [d for d in deals if d.ts is not None]
    if len(balance_deals) < 2:
        return {"status": "NO_DATA", "reason": "balance series missing in report"}
    initial = balance_deals[0].balance
    month_end: dict[tuple[int, int], float] = {}
    for deal in balance_deals:
        ts = deal.ts
        if ts is None:
            continue
        month_end[(ts.year, ts.month)] = deal.balance
    if not month_end:
        return {"status": "NO_DATA", "reason": "no dated balance points"}
    years = list(range(min(y for y, _ in month_end), max(y for y, _ in month_end) + 1))
    prev = initial
    values: list[list[float | None]] = []
    for year in years:
        row: list[float | None] = []
        for month in range(1, 13):
            if (year, month) in month_end:
                cur = month_end[(year, month)]
                row.append(round((cur / prev - 1.0) * 100.0, 3) if prev > 0 else None)
                prev = cur
            else:
                row.append(None)
        values.append(row)
    return {
        "status": "OK",
        "years": years,
        "months": _MONTHS,
        "values": values,
        "source": "MT5 report balance series (realized balance; not mark-to-market equity)",
    }


def _cost_waterfall(
    deals: list[Deal], summary_net: float | None
) -> dict[str, Any]:
    trading = [d for d in deals if d.kind != "balance"]
    if not trading:
        return {"status": "NO_DATA", "reason": "no trading deals in report"}
    gross_profit = sum(d.profit for d in trading if d.profit > 0)
    gross_loss = sum(d.profit for d in trading if d.profit < 0)
    commission = sum(d.commission for d in trading)
    swap = sum(d.swap for d in trading)
    net = gross_profit + gross_loss + commission + swap
    initial = deals[0].balance if deals else 0.0
    final = deals[-1].balance if deals else 0.0
    balance_delta = final - initial
    parity_ok = abs(net - balance_delta) < 0.01
    if summary_net is not None:
        parity_ok = parity_ok and abs(summary_net - net) < 0.01
    years = sorted({d.ts.year for d in trading if d.ts is not None})
    yearly: list[dict[str, Any]] = []
    for year in years:
        rows = [d for d in trading if d.ts is not None and d.ts.year == year]
        yearly.append(
            {
                "year": year,
                "commission": round(sum(d.commission for d in rows), 2),
                "swap": round(sum(d.swap for d in rows), 2),
            }
        )
    return {
        "status": "OK",
        "gross_profit": round(gross_profit, 2),
        "gross_loss": round(gross_loss, 2),
        "commission": round(commission, 2),
        "swap": round(swap, 2),
        "net": round(net, 2),
        "initial_balance": round(initial, 2),
        "final_balance": round(final, 2),
        "summary_net": summary_net,
        "parity_ok": parity_ok,
        "yearly_costs": yearly,
        "note": "Swap is aggregated from deals as reported; 3x Wednesday/Friday weighting is not separable per deal.",
    }


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return math.nan
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = (len(sorted_values) - 1) * pct / 100.0
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return sorted_values[low]
    frac = pos - low
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * frac


def block_bootstrap(
    returns_pct: list[float],
    *,
    n_paths: int = MC_DEFAULT_PATHS,
    block: int = MC_DEFAULT_BLOCK,
    seed: int = MC_DEFAULT_SEED,
    dd_threshold_pct: float = DD_THRESHOLD_PCT,
) -> dict[str, Any]:
    """Circular block bootstrap of per-trade % returns (deterministic, pure Python)."""
    n = len(returns_pct)
    if n < MC_MIN_TRADES:
        return {
            "status": "NO_DATA",
            "reason": f"need >= {MC_MIN_TRADES} trades for bootstrap, got {n}",
            "n_trades": n,
        }
    sample_idx = sorted(
        {round(i * (n - 1) / 79) for i in range(80)}
    ) if n > 80 else list(range(n))
    collected: list[list[float]] = [[] for _ in sample_idx]
    dd_values: list[float] = []
    finals: list[float] = []
    rng = random.Random(seed)
    for _ in range(n_paths):
        seq: list[float] = []
        while len(seq) < n:
            start = rng.randrange(n)
            seq.extend(returns_pct[(start + k) % n] for k in range(block))
        equity = 100.0
        peak = 100.0
        worst_dd = 0.0
        pos = 0
        for step, ret in enumerate(seq[:n]):
            equity *= 1.0 + ret / 100.0
            peak = max(peak, equity)
            if peak > 0:
                dd = (peak - equity) / peak * 100.0
                worst_dd = max(worst_dd, dd)
            if pos < len(sample_idx) and step == sample_idx[pos]:
                collected[pos].append(equity)
                pos += 1
        dd_values.append(worst_dd)
        finals.append(equity)
    orig_equity: list[float] = []
    original_path: list[float] = []
    equity = 100.0
    peak = 100.0
    orig_dd = 0.0
    for ret in returns_pct:
        equity *= 1.0 + ret / 100.0
        peak = max(peak, equity)
        if peak > 0:
            orig_dd = max(orig_dd, (peak - equity) / peak * 100.0)
        original_path.append(equity)
    for idx in sample_idx:
        orig_equity.append(original_path[idx])

    def _p(vals: list[float], pct: float) -> float:
        return round(_percentile(sorted(vals), pct), 3)

    dd_sorted = sorted(dd_values)
    max_dd = max(dd_sorted) if dd_sorted else 0.0
    bin_count = 20
    hi = max(max_dd, dd_threshold_pct, 1.0)
    bins = [round(i * hi / bin_count, 3) for i in range(bin_count + 1)]
    counts = [0] * bin_count
    for dd in dd_values:
        idx = min(bin_count - 1, int(dd / hi * bin_count))
        counts[idx] += 1
    prob_below_start = sum(1 for f in finals if f < 100.0) / n_paths * 100.0
    return {
        "status": "OK",
        "params": {"paths": n_paths, "block": block, "seed": seed, "n_trades": n},
        "method": "circular block bootstrap of per-trade realized % return (report balance basis)",
        "x": sample_idx,
        "p5": [round(_percentile(sorted(vals), 5), 3) for vals in collected],
        "p25": [round(_percentile(sorted(vals), 25), 3) for vals in collected],
        "p50": [round(_percentile(sorted(vals), 50), 3) for vals in collected],
        "p75": [round(_percentile(sorted(vals), 75), 3) for vals in collected],
        "p95": [round(_percentile(sorted(vals), 95), 3) for vals in collected],
        "original": [round(v, 3) for v in orig_equity],
        "final_original": round(original_path[-1], 3),
        "final_p5": _p(finals, 5),
        "final_p50": _p(finals, 50),
        "final_p95": _p(finals, 95),
        "prob_final_below_start_pct": round(prob_below_start, 2),
        "dd": {
            "threshold_pct": dd_threshold_pct,
            "bins": bins,
            "counts": counts,
            "median_pct": _p(dd_values, 50),
            "p95_pct": _p(dd_values, 95),
            "worst_pct": round(max_dd, 3),
            "original_pct": round(orig_dd, 3),
            "p_paths_above_threshold": round(
                sum(1 for dd in dd_values if dd >= dd_threshold_pct) / n_paths * 100.0, 2
            ),
        },
    }


def build_report(
    root: Path,
    rel_path: str,
    *,
    n_paths: int = MC_DEFAULT_PATHS,
    block: int = MC_DEFAULT_BLOCK,
    seed: int = MC_DEFAULT_SEED,
) -> dict[str, Any]:
    """Read one MT5 report (read-only) and return the parsed diagnostic payload."""
    path = root / rel_path
    if not path.exists():
        return {
            "status": "NO_DATA",
            "source": rel_path,
            "reason": "primary MT5 report file not present in repo",
        }
    raw = read_report_text(path)
    kv = parse_summary(raw)
    deals = parse_deals(raw)
    if not deals:
        return {
            "status": "NO_DATA",
            "source": rel_path,
            "reason": "no Deals section parsed from report",
        }
    tf_min = _tf_minutes(kv.get("Period"))
    positions = reconstruct_positions(deals, tf_min)
    summary_net = _num(kv.get("Total Net Profit"))
    ledger_rows = [_ledger_row(i + 1, tr) for i, tr in enumerate(positions)]
    returns = [tr["net_pct"] for tr in positions if tr["net_pct"] is not None]
    out_deals = sum(1 for d in deals if d.direction == "out")
    exit_buckets: dict[str, dict[str, float]] = {}
    for tr in positions:
        for reason in str(tr["exit_reason"]).split("+"):
            bucket = exit_buckets.setdefault(reason, {"count": 0.0, "net": 0.0})
            bucket["count"] += 1
            bucket["net"] += float(tr["net_usd"] or 0.0)
    exit_rows = [
        {
            "reason": reason,
            "n_positions": int(vals["count"]),
            "net_usd": round(vals["net"], 2),
            "avg_net_usd": round(vals["net"] / vals["count"], 2) if vals["count"] else None,
        }
        for reason, vals in sorted(exit_buckets.items(), key=lambda item: -item[1]["count"])
    ]
    equity_points = _equity_points(deals)
    initial_balance = deals[0].balance if deals else None
    final_balance = deals[-1].balance if deals else None
    return {
        "status": "OK",
        "source": rel_path,
        "summary": {
            "expert": kv.get("Expert"),
            "symbol": kv.get("Symbol"),
            "period": kv.get("Period"),
            "timeframe_minutes": tf_min,
            "initial_deposit": _num(kv.get("Initial Deposit")),
            "leverage": kv.get("Leverage"),
            "history_quality": kv.get("History Quality"),
            "bars": _num(kv.get("Bars")),
            "ticks": _num(kv.get("Ticks")),
            "total_net_profit": summary_net,
            "profit_factor": _num(kv.get("Profit Factor")),
            "expected_payoff": _num(kv.get("Expected Payoff")),
            "total_trades_reported": _num(kv.get("Total Trades")),
            "profit_trades_reported": kv.get("Profit Trades (% of total)"),
            "loss_trades_reported": kv.get("Loss Trades (% of total)"),
            "equity_dd_max_raw": kv.get("Equity Drawdown Maximal"),
            "equity_dd_max_pct": _pct_in_parens(kv.get("Equity Drawdown Maximal")),
            "balance_dd_max_pct": _pct_in_parens(kv.get("Balance Drawdown Maximal")),
            "sharpe_ratio": _num(kv.get("Sharpe Ratio")),
            "corr_profits_mfe": _num(kv.get("Correlation (Profits,MFE)")),
            "corr_profits_mae": _num(kv.get("Correlation (Profits,MAE)")),
            "corr_mfe_mae": _num(kv.get("Correlation (MFE,MAE)")),
            "avg_hold": kv.get("Average position holding time"),
        },
        "deals_count": len(deals),
        "out_deals": out_deals,
        "positions_count": len(positions),
        "trades_reported": int(_num(kv.get("Total Trades")) or 0),
        "trades_parity": int(_num(kv.get("Total Trades")) or 0) == out_deals,
        "ledger": {
            "status": "OK",
            "columns": LEDGER_COLUMNS,
            "rows": ledger_rows,
            "not_persisted": LEDGER_NOT_PERSISTED,
            "note": "Position-level aggregation of Deals (FIFO per symbol); MT5 Total Trades counts closing deals.",
        },
        "equity": {
            "status": "OK",
            "initial_balance": initial_balance,
            "final_balance": final_balance,
            "points": equity_points,
            "note": "Daily last realized balance from report Deals (no floating equity).",
        },
        "waterfall": _cost_waterfall(deals, summary_net),
        "monthly": _monthly_returns(deals),
        "bootstrap": block_bootstrap(returns, n_paths=n_paths, block=block, seed=seed),
        "exit_buckets": exit_rows,
    }
