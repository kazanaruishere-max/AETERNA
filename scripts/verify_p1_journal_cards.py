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
"""Verifier batch P1 jurnal kartu 60: reproduksi + audit akurasi level.

Membaca .handoff/journal/p1_regime_cards.md hasil generator, memilih sampel
deterministik (seed tetap) 5 kartu R01 + 5 kartu R02, dan menghitung ulang
nilai struktur_note dari data mentah:
  R01: ADX14/EMA50/EMA200 dari bar H4 yang sudah tutup pada timestamp kartu,
       dibandingkan full-series vs truncated-series (anti-lookahead).
  R02: high/low harian dari M15 dan daftar HH:MM blackout USD dari kalender.
Skrip hanya membaca data; tidak mengubah kartu maupun data.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from engine.analysis_engine.python.indicators import calculate_adx, calculate_ema

H4_PATH = Path("data/historical/xauusdm_h4.parquet")
M15_PATH = Path("data/historical/xauusdm_m15.parquet")
NEWS_CSV = Path("data/calendar_archive/usd_official_schedule_2022_2026.csv")
CARDS_PATH = Path(".handoff/journal/p1_regime_cards.md")
EXPECTED_SHA256 = "bc159bfdd6c52736c3597d071477fad75cc19d2d4f3bac224b07f43166f56a64"
SEED = 20261216
PER_VARIANT = 5


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def gigo_print(label: str, path: Path, df: pd.DataFrame) -> None:
    ts = pd.to_datetime(df["timestamp_utc"], utc=True)
    dup = int(ts.duplicated().sum())
    gap = int((ts.diff().dt.total_seconds() > 900).sum())
    print(
        f"GIGO {label}: sha256={sha256_file(path)[:12]} rows={len(df)} "
        f"dup={dup} gap>15m={gap} span={ts.min()}..{ts.max()}"
    )


def parse_cards(text: str) -> dict[str, str]:
    blocks = re.split(r"^### ", text, flags=re.MULTILINE)[1:]
    out: dict[str, str] = {}
    for b in blocks:
        if b.startswith("OBS-"):
            cid = b.splitlines()[0].strip()
            out[cid] = "### " + b.rstrip()
    return out


def field_of(block: str, name: str) -> str:
    m = re.search(rf"^- {re.escape(name)}: (.*)$", block, flags=re.MULTILINE)
    return m.group(1).strip() if m else ""


def indicators_at(h4: pd.DataFrame, upto_ts: pd.Timestamp, *, truncated: bool) -> tuple[float, float, float]:
    """ADX14/EMA50/EMA200 untuk bar yang timestamp-nya = upto_ts (bar sudah tutup)."""
    frame = h4[h4["ts"] <= upto_ts].copy() if truncated else h4
    if frame.empty:
        return float("nan"), float("nan"), float("nan")
    pos = int(frame.index[frame["ts"] == upto_ts][0])
    # calculate_* bekerja pada Series posisi-nol; potong penuh secara posisional.
    sub = frame.reset_index(drop=True)
    _, _, _, adx_s = calculate_adx(sub["high"], sub["low"], sub["close"], period=14)
    ema50 = calculate_ema(sub["close"], period=50).to_numpy(dtype="float64")
    ema200 = calculate_ema(sub["close"], period=200).to_numpy(dtype="float64")
    local = int(sub.index[sub["ts"] == upto_ts][0])
    return float(adx_s.iloc[local]), float(ema50[local]), float(ema200[local])


def audit_r01(block: str, h4: pd.DataFrame) -> tuple[bool, str]:
    window = field_of(block, "observation_window")  # "H4 bar terakhir YYYY-MM-DD HH:MM:SS+00:00"
    m_ts = re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\+00:00)", window)
    m_vals = re.search(r"ADX14=([0-9]+\.[0-9]{2}|nan), EMA50/200=([0-9]+\.[0-9]{2})/([0-9]+\.[0-9]{2})", field_of(block, "structure_note"))
    if m_ts is None or m_vals is None:
        return False, "parse gagal (timestamp/nilai)"
    ts = pd.Timestamp(m_ts.group(1))
    card_vals = tuple(float(x) for x in m_vals.groups())
    full = indicators_at(h4, ts, truncated=False)
    trunc = indicators_at(h4, ts, truncated=True)
    def fmt(trio: tuple[float, float, float]) -> str:
        return f"{trio[0]:.2f}/{trio[1]:.2f}/{trio[2]:.2f}"
    match_full = all(abs(c - f) <= 0.011 for c, f in zip(card_vals, full))
    match_trunc = all(abs(c - t) <= 0.011 for c, t in zip(card_vals, trunc))
    lookahead_free = all(abs(f - t) <= 0.011 for f, t in zip(full, trunc))
    ok = match_full and match_trunc and lookahead_free
    detail = (
        f"card={card_vals} full={fmt(full)} truncated={fmt(trunc)} "
        f"match={match_full}/{match_trunc} anti_lookahead={lookahead_free}"
    )
    return ok, detail


def audit_r02(block: str, m15: pd.DataFrame, news_by_day: dict[object, list[pd.Timestamp]]) -> tuple[bool, str]:
    window = field_of(block, "observation_window")  # "YYYY-MM-DD HH:MM:SS+00:00 .. ..."
    m_day = re.search(r"(\d{4}-\d{2}-\d{2})", window)
    m_vals = re.search(r"tinggi ([0-9]+\.[0-9]{2}), rendah ([0-9]+\.[0-9]{2})", field_of(block, "structure_note"))
    if m_day is None or m_vals is None:
        return False, "parse gagal (tanggal/nilai)"
    day = pd.Timestamp(m_day.group(1)).date()
    day_bars = m15[m15["ts"].dt.date == day]
    if day_bars.empty:
        return False, f"tidak ada bar M15 pada {day}"
    hi = float(day_bars["high"].max()); lo = float(day_bars["low"].min())
    card_hi, card_lo = float(m_vals.group(1)), float(m_vals.group(2))
    levels_ok = abs(card_hi - hi) <= 0.011 and abs(card_lo - lo) <= 0.011
    expected_times = sorted(t.strftime("%H:%M") for t in news_by_day.get(day, []))
    m_win = re.search(r"Jendela rilis USD terjadwal: (.*)", field_of(block, "structure_note"))
    if expected_times:
        card_times = [x.strip() for x in m_win.group(1).split(",")] if m_win else []
        blackout_ok = card_times == expected_times
    else:
        blackout_ok = "Tidak ada rilis USD terjadwal pada kalender ini." in field_of(block, "structure_note")
    ok = levels_ok and blackout_ok
    detail = (
        f"day={day} card_hi/lo={card_hi:.2f}/{card_lo:.2f} raw={hi:.2f}/{lo:.2f} "
        f"levels_ok={levels_ok} blackout_ok={blackout_ok} n_events={len(expected_times)}"
    )
    return ok, detail


def self_check() -> None:
    idx = pd.date_range("2025-01-06", periods=300, freq="4h", tz="UTC")
    close = 100.0 + np.arange(300) * 0.05
    h4 = pd.DataFrame({"ts": idx, "high": close + 1.0, "low": close - 1.0, "close": close})
    h4["timestamp_utc"] = idx
    ts = idx[250]
    full = indicators_at(h4, ts, truncated=False)
    trunc = indicators_at(h4, ts, truncated=True)
    assert all(abs(f - t) <= 0.011 for f, t in zip(full, trunc)), (full, trunc)
    sample = (
        "### OBS-XAU-RTEST-01\n\n"
        f"- observation_window: H4 bar terakhir {ts}\n"
        f"- structure_note: Klasifikasi terukur: RANGE; ADX14={full[0]:.2f}, "
        f"EMA50/200={full[1]:.2f}/{full[2]:.2f}.\n"
    )
    ok, detail = audit_r01(sample, h4)
    assert ok, detail
    print("self-check PASS")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args()
    if args.self_check:
        self_check()
        return

    if not CARDS_PATH.exists():
        print(f"BLOCKED: tidak menemukan {CARDS_PATH}; jalankan generator dulu.")
        sys.exit(2)
    text = CARDS_PATH.read_text(encoding="utf-8")
    file_hash = sha256_file(CARDS_PATH)
    print(f"OUTPUT_SHA256_FILE={file_hash.upper()}")
    print(f"OUTPUT_SHA256_MATCH={'PASS' if file_hash.lower() == EXPECTED_SHA256 else 'FAIL'}")

    h4 = pd.read_parquet(H4_PATH); gigo_print("H4", H4_PATH, h4)
    m15 = pd.read_parquet(M15_PATH); gigo_print("M15", M15_PATH, m15)
    h4 = h4.copy(); h4["ts"] = pd.to_datetime(h4["timestamp_utc"], utc=True)
    h4 = h4.sort_values("ts").reset_index(drop=True)
    m15 = m15.copy(); m15["ts"] = pd.to_datetime(m15["timestamp_utc"], utc=True)
    m15 = m15.sort_values("ts").reset_index(drop=True)
    news = pd.read_csv(NEWS_CSV)
    news_times = pd.to_datetime(news["timestamp_utc"], utc=True, errors="coerce").dropna()
    news_by_day: dict[object, list[pd.Timestamp]] = {}
    for t in news_times:
        news_by_day.setdefault(t.date(), []).append(t)
    print(f"GIGO NEWS: rows={len(news)} span={news_times.min()}..{news_times.max()} impact=UNKNOWN (strict proxy)")

    cards = parse_cards(text)
    assert len(cards) == 60, f"expected 60 cards, found {len(cards)}"
    r01_ids = sorted(cid for cid in cards if cid.endswith("-01"))
    r02_ids = sorted(cid for cid in cards if cid.endswith("-02"))
    rng = np.random.default_rng(SEED)
    pick01 = sorted(rng.choice(r01_ids, size=PER_VARIANT, replace=False).tolist())
    pick02 = sorted(rng.choice(r02_ids, size=PER_VARIANT, replace=False).tolist())

    fails = 0
    for cid in pick01:
        ok, detail = audit_r01(cards[cid], h4)
        print(f"{'PASS' if ok else 'FAIL'} {cid} :: {detail}")
        fails += int(not ok)
    for cid in pick02:
        ok, detail = audit_r02(cards[cid], m15, news_by_day)
        print(f"{'PASS' if ok else 'FAIL'} {cid} :: {detail}")
        fails += int(not ok)

    hash_ok = file_hash.lower() == EXPECTED_SHA256
    verdict = (
        "BATCH_VERIFIED_PENDING_OPERATOR_SIGNATURE"
        if hash_ok and fails == 0
        else "BATCH_VERIFICATION_FAIL"
    )
    print(f"\nAUDIT_SUMMARY: sampled=10 (5 R01 + 5 R02) fails={fails} hash_ok={hash_ok}")
    print(f"VERDICT: {verdict}")
    print("\n--- CONTOH KARTU R01 (untuk inspeksi bahasa) ---")
    print(cards[pick01[0]])
    print("\n--- CONTOH KARTU R02 (untuk inspeksi bahasa) ---")
    print(cards[pick02[0]])
    if verdict != "BATCH_VERIFIED_PENDING_OPERATOR_SIGNATURE":
        sys.exit(1)


if __name__ == "__main__":
    main()
