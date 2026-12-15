# pyright: reportMissingTypeStubs=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportOperatorIssue=false
# pyright: reportAttributeAccessIssue=false
# pyright: reportArgumentType=false
# pyright: reportCallIssue=false
# pyright: reportMissingTypeArgument=false
# pyright: reportUnknownLambdaType=false
"""Tier B deterministic 1-month HS rules-compliance replay (XAUUSD VB_H1).

Replays reproduced VB_H1 trades (ca6a467) chronologically on a simulated
$50,000 High Stakes account: daily loss 5%, max loss 10% (static-from-initial
assumed; trailing UNVERIFIED), targets +10%/+5% with >=3 profitable days per
phase, max 5 trades/day, and a strict news proxy (ALL scheduled USD events
blocked +/-2 min because calendar impact labels are UNKNOWN — stricter than
the official high-impact-only rule). This is a RULES-COMPLIANCE test only;
it is NOT evidence of edge or payout expectancy.

See .handoff/tasks/TASK-THE5ERS-DEMO-SIM-01.md.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.walkforward_xauusd_vb_h1 import load_h1_and_causal_h4, run_variant

ACCOUNT = 50_000.0
RISK = 0.005
DAILY_LOSS_USD = -0.05 * ACCOUNT
MAX_LOSS_BALANCE = ACCOUNT * 0.90
STEP1_BALANCE = ACCOUNT * 1.10
STEP2_BALANCE = ACCOUNT * 1.15
PROFITABLE_DAY_USD = 0.005 * ACCOUNT
MAX_TRADES_DAY = 5
MONTH_TRADING_DAYS = 22
NEWS_WINDOW_MIN = 2
CALENDAR = Path("data/calendar_archive/usd_official_schedule_2022_2026.csv")


@dataclass
class ReplayLog:
    outcome: str = "END_OF_DATA"
    month_snapshot: str = "not reached"
    blocked_news: int = 0
    skipped_quota: int = 0
    trades_taken: int = 0
    profitable_1: int = 0
    profitable_2: int = 0
    final_balance: float = ACCOUNT
    end_index: int = 0
    events: list[str] = field(default_factory=list)


def load_news_minutes() -> np.ndarray:
    cal = pd.read_csv(CALENDAR)
    col = "scheduled_at_utc" if "scheduled_at_utc" in cal.columns else str(cal.columns[1])
    times = pd.to_datetime(cal[col], utc=True, errors="coerce").dropna()
    epoch: pd.Series = times.map(lambda x: int(pd.Timestamp(x).timestamp()) // 60)  # pyright: ignore[reportUnknownLambdaType]
    out: np.ndarray = epoch.to_numpy(dtype="int64")
    return out


def news_blocked(exec_minute: int, news_minutes_sorted: np.ndarray) -> bool:
    lo = exec_minute - NEWS_WINDOW_MIN
    hi = exec_minute + NEWS_WINDOW_MIN
    left = int(np.searchsorted(news_minutes_sorted, lo))
    if left >= len(news_minutes_sorted):
        return False
    return int(news_minutes_sorted[left]) <= hi


def replay(
    ts_s: np.ndarray,
    net_r_base: np.ndarray,
    news_minutes: np.ndarray,
    *,
    stop_at_month: bool = False,
) -> ReplayLog:
    log = ReplayLog()
    balance = ACCOUNT
    phase: int = 1
    current_day: date | None = None
    day_pnl = 0.0
    day_trades = 0
    trading_days_seen = 0
    sorted_news = np.sort(news_minutes)

    def close_day() -> str:
        nonlocal day_pnl, log, balance, phase
        if day_pnl >= PROFITABLE_DAY_USD:
            if phase == 1:
                log.profitable_1 += 1
            else:
                log.profitable_2 += 1
        if phase == 1 and balance >= STEP1_BALANCE and log.profitable_1 >= 3:
            phase = 2
            log.events.append("STEP1_PASS_CANDIDATE")
        return ""

    for i in range(len(ts_s)):
        exec_ts = int(ts_s[i]) + 3600  # H1 close = simulated execution minute anchor
        exec_minute = exec_ts // 60
        day: date = pd.Timestamp(exec_ts, unit="s", tz="UTC").date()  # type: ignore[assignment]
        if current_day is None:
            current_day = day
        if day != current_day:
            close_day()
            phase_now: int = int(phase)
            if phase_now == 2 and balance >= STEP2_BALANCE and log.profitable_2 >= 3:  # pyright: ignore[reportUnnecessaryComparison]
                log.outcome = "PASS_STEP2"
                log.final_balance = balance
                log.end_index = i
                return log
            current_day = day
            day_pnl = 0.0
            day_trades = 0
            trading_days_seen += 1
            if stop_at_month and trading_days_seen > MONTH_TRADING_DAYS:
                log.outcome = "MONTH1_SNAPSHOT"
                log.final_balance = balance
                log.month_snapshot = (
                    f"after {MONTH_TRADING_DAYS} trading days: balance=${balance:,.2f} "
                    f"phase={phase} profitable1={log.profitable_1} profitable2={log.profitable_2} "
                    f"blocked_news={log.blocked_news} skipped_quota={log.skipped_quota} "
                    f"trades={log.trades_taken}"
                )
                log.end_index = i
                return log
        if news_blocked(exec_minute, sorted_news):
            log.blocked_news += 1
            continue
        if day_trades >= MAX_TRADES_DAY:
            log.skipped_quota += 1
            continue
        pnl = balance * RISK * float(net_r_base[i])
        balance += pnl
        day_pnl += pnl
        day_trades += 1
        log.trades_taken += 1
        if day_pnl <= DAILY_LOSS_USD:
            log.outcome = "BREACH_DAILY"
            log.final_balance = balance
            log.end_index = i
            return log
        if balance <= MAX_LOSS_BALANCE:
            log.outcome = "BREACH_MAX"
            log.final_balance = balance
            log.end_index = i
            return log
    close_day()
    phase_now2: int = int(phase)
    if phase_now2 == 2 and balance >= STEP2_BALANCE and log.profitable_2 >= 3:  # pyright: ignore[reportUnnecessaryComparison]
        log.outcome = "PASS_STEP2"
    log.final_balance = balance
    log.end_index = len(ts_s)
    return log


def self_check() -> None:
    days = pd.bdate_range("2025-01-06", periods=30, tz="UTC")
    stamps = [d + pd.Timedelta(hours=h) for d in days for h in (8, 9, 10, 11, 12)]
    ts_s = np.array([int(t.timestamp()) for t in stamps], dtype="int64")
    net = np.full(len(stamps), 0.5)
    log = replay(ts_s, net, np.array([], dtype="int64"))
    assert log.outcome == "PASS_STEP2" and log.trades_taken <= len(stamps), log
    assert log.trades_taken >= 40, log
    bad = replay(ts_s, np.full(len(stamps), -2.0), np.array([], dtype="int64"))
    assert bad.outcome in ("BREACH_DAILY", "BREACH_MAX"), bad
    print("self-check PASS")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args()
    if args.self_check:
        self_check()
        return

    h1, reg = load_h1_and_causal_h4()
    trades, _ = run_variant(h1, reg, partial_r=None)
    ts_s = np.array([t.ts_s for t in trades], dtype="int64")
    news = load_news_minutes()
    print(f"trades={len(trades)} calendar_events={len(news)} (ALL scheduled USD blocked = strict proxy)")
    for mult in (1.0, 3.0):
        net_r = np.array([t.gross_r - mult * t.base_cost_r for t in trades], dtype=float)
        month = replay(ts_s, net_r, news, stop_at_month=True)
        full = replay(ts_s, net_r, news)
        print(f"\n=== HS50K demo cost={mult:.0f}x S1 ===")
        print(f"MONTH-1 CHECKPOINT: {month.month_snapshot or month.outcome} outcome={month.outcome}")
        print(
            f"FULL REPLAY: outcome={full.outcome} final=${full.final_balance:,.2f} "
            f"trades={full.trades_taken} blocked_news={full.blocked_news} "
            f"skipped_quota={full.skipped_quota} profitable1={full.profitable_1} "
            f"profitable2={full.profitable_2} events={full.events}"
        )
    print("\nREADING: rules-compliance replay only — NOT payout/edge evidence.")


if __name__ == "__main__":
    main()
