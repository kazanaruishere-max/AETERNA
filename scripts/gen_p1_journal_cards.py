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
"""Generator deterministik 60 kartu REGIME_SESSION XAUUSD + linter kepatuhan.

Keluaran: .handoff/journal/p1_regime_cards.md (gitignored).
Kartu R01: rezim H4 dari ADX14 + EMA50/200 deterministik.
Kartu R02: zona ekstrem harian M15 + jadwal blackout USD terjadwal.
Semua kartu berkunci INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW.
Ini konteks observasi (CONTEXT_ONLY), bukan bukti edge dan bukan publikasi.

Lihat .handoff/tasks/TASK-P1-JOURNAL-GEN-01.md.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from engine.analysis_engine.python.indicators import (
    calculate_adx,
    calculate_atr,
    calculate_ema,
)

H4_PATH = Path("data/historical/xauusdm_h4.parquet")
M15_PATH = Path("data/historical/xauusdm_m15.parquet")
NEWS_CSV = Path("data/calendar_archive/usd_official_schedule_2022_2026.csv")
OUT_PATH = Path(".handoff/journal/p1_regime_cards.md")
N_PER_VARIANT = 30
STATE = "INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW"
FIELDS = (
    "instrument_id",
    "venue",
    "session",
    "mechanism",
    "observation_window",
    "structure_note",
    "evidence_ref",
    "measured_facts",
    "evidence_label",
    "status_evidence",
    "structural_invalidation",
    "plain_summary",
    "publication_state",
)
BANNED = re.compile(
    r"\b(lot|equity|tiket|ticket|kronos|buy|sell|belilah|juallah)\b", re.IGNORECASE
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def gigo_print(path: Path, df: pd.DataFrame) -> None:
    ts = pd.to_datetime(df["timestamp_utc"], utc=True)
    dup = int(ts.duplicated().sum())
    gap = int((ts.diff().dt.total_seconds() > 900).sum())
    print(
        f"GIGO {path}: sha256={sha256_file(path)[:12]} rows={len(df)} "
        f"dup={dup} gap>15m={gap} span={ts.min()}..{ts.max()}"
    )


def card_block(card_id: str, fields: dict[str, str]) -> str:
    lines = [f"### {card_id}", ""]
    for key in FIELDS:
        lines.append(f"- {key}: {fields[key]}")
    return "\n".join(lines)


def regime_label(
    adx: float,
    ema50: float,
    ema200: float,
    close: float,
    atr: float,
) -> tuple[str, str]:
    """Return (code, plain Indonesian descriptive summary), no imperative language."""
    if not np.isfinite(adx) or not np.isfinite(ema50) or not np.isfinite(ema200):
        return "UNDEFINED", (
            "Data indikator belum lengkap untuk hari ini. "
            "Kartu ini hanya mencatat ketidaktersediaan data."
        )
    trend_up = ema50 > ema200
    strong = adx >= 25.0
    volatility = "lebar" if np.isfinite(atr) and atr > 0 and abs(close) / atr < 200 else "wajar"
    if strong and trend_up:
        return "TREND_UP", (
            f"Kerangka empat jam memperlihatkan penataan naik terukur dengan amplitudo {volatility}. "
            "Ini deskripsi struktur, bukan penilaian atau anjuran tindakan."
        )
    if strong and not trend_up:
        return "TREND_DOWN", (
            f"Kerangka empat jam memperlihatkan penataan turun terukur dengan amplitudo {volatility}. "
            "Ini deskripsi struktur, bukan penilaian atau anjuran tindakan."
        )
    side = "di atas" if close >= ema50 else "di bawah"
    return "RANGE", (
        f"Kerangka empat jam berada dalam penataan menyamping; harga tercatat {side} "
        f"rata-rata 50-periode dengan amplitudo {volatility}. Ini bukan anjuran tindakan."
    )


def lint_cards(text: str) -> tuple[bool, list[str]]:
    problems: list[str] = []
    blocks = re.split(r"^### ", text, flags=re.MULTILINE)[1:]
    cards = [b for b in blocks if b.startswith("OBS-")]
    for block in cards:
        cid = block.splitlines()[0].strip()
        if BANNED.search(block):
            problems.append(f"{cid}: banned token")
        for field in FIELDS:
            if f"- {field}:" not in block:
                problems.append(f"{cid}: missing field {field}")
        if f"- publication_state: {STATE}" not in block:
            problems.append(f"{cid}: publication_state not locked")
    return len(problems) == 0, problems


def self_check() -> None:
    good = card_block(
        "OBS-XAU-RTEST",
        {
            "instrument_id": "XAUUSDm",
            "venue": "Exness MT5",
            "session": "test",
            "mechanism": "test",
            "observation_window": "test",
            "structure_note": "test",
            "evidence_ref": "test",
            "measured_facts": "n=- | cost_r_med=- | ctrl=- | verdict=CONTEXT_ONLY",
            "evidence_label": "EVIDENCE",
            "status_evidence": "OBSERVATION_CONTEXT (bukan hasil uji)",
            "structural_invalidation": "tidak ada",
            "plain_summary": "Ringkasan deskriptif uji.",
            "publication_state": STATE,
        },
    )
    ok, probs = lint_cards(good)
    assert ok, probs
    bad_text = good.replace("Exness MT5", "kronos")
    bad_ok, _ = lint_cards(bad_text)
    assert not bad_ok
    print("self-check PASS")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args()
    if args.self_check:
        self_check()
        return

    h4 = pd.read_parquet(H4_PATH)
    m15 = pd.read_parquet(M15_PATH)
    gigo_print(H4_PATH, h4)
    gigo_print(M15_PATH, m15)

    h4 = h4.copy()
    h4["ts"] = pd.to_datetime(h4["timestamp_utc"], utc=True)
    h4 = h4.sort_values("ts").reset_index(drop=True)
    _, _, _, adx_s = calculate_adx(h4["high"], h4["low"], h4["close"], period=14)
    adx = adx_s.to_numpy(dtype="float64")
    ema50 = calculate_ema(h4["close"], period=50).to_numpy(dtype="float64")
    ema200 = calculate_ema(h4["close"], period=200).to_numpy(dtype="float64")
    close = h4["close"].to_numpy(dtype="float64")
    atr = calculate_atr(h4["high"], h4["low"], h4["close"], period=14).to_numpy(dtype="float64")

    # Latest N_PER_VARIANT trading days that have an H4 close (deterministic order).
    h4["date"] = h4["ts"].dt.date
    last_by_day = h4.groupby("date").tail(1).copy()
    last_by_day = last_by_day.sort_values("date").tail(N_PER_VARIANT).reset_index(drop=True)
    h4_pos = {int(t.timestamp()): n for n, t in enumerate(h4["ts"])}
    cards: list[str] = []

    for _, row in last_by_day.iterrows():
        # Map by exact timestamp: groupby.tail keeps original labels, not positions.
        pos: int = h4_pos[int(row["ts"].timestamp())]
        code, summary = regime_label(
            float(adx[pos]), float(ema50[pos]), float(ema200[pos]), float(close[pos]), float(atr[pos])
        )
        day = str(row["date"])
        cid = f"OBS-XAU-R{day.replace('-', '')}-01"
        cards.append(card_block(cid, {
            "instrument_id": "XAUUSDm",
            "venue": "Exness MT5, data historis H4",
            "session": f"{day} (UTC, bar H4 terakhir hari itu)",
            "mechanism": "Rezim H4 deterministik ADX/EMA (konteks observasi)",
            "observation_window": f"H4 bar terakhir {row['ts']}",
            "structure_note": f"Klasifikasi terukur: {code}; ADX14={float(adx[pos]):.2f}, EMA50/200={float(ema50[pos]):.2f}/{float(ema200[pos]):.2f}.",
            "evidence_ref": "scripts/gen_p1_journal_cards.py; data/historical/xauusdm_h4.parquet",
            "measured_facts": "n=- | cost_r_med=- | ctrl=- | verdict=CONTEXT_ONLY",
            "evidence_label": "EVIDENCE",
            "status_evidence": "OBSERVATION_CONTEXT (bukan hasil uji)",
            "structural_invalidation": "Perubahan konfigurasi ADX/EMA atau DST venue membatalkan ringkasan.",
            "plain_summary": summary,
            "publication_state": STATE,
        }))

    # ---- R02: daily extremes from M15 + scheduled USD blackout windows ----
    m15 = m15.copy()
    m15["ts"] = pd.to_datetime(m15["timestamp_utc"], utc=True)
    m15 = m15.sort_values("ts").reset_index(drop=True)
    m15["date"] = m15["ts"].dt.date
    daily = (
        m15.groupby("date")
        .agg(dhigh=("high", "max"), dlow=("low", "min"), first_ts=("ts", "min"), last_ts=("ts", "max"))
        .reset_index()
        .sort_values("date")
        .tail(N_PER_VARIANT * 2)  # carry head-room; trimmed below by date match
    )
    news = pd.read_csv(NEWS_CSV)
    news_times = pd.to_datetime(news["timestamp_utc"], utc=True, errors="coerce").dropna()
    news_by_day: dict[object, list[pd.Timestamp]] = {}
    for t in news_times:
        news_by_day.setdefault(t.date(), []).append(t)

    produced = 0
    for _, drow in daily.iterrows():
        if produced >= N_PER_VARIANT:
            break
        day = drow["date"]
        day_events = news_by_day.get(day, [])
        window_text = (
            "Jendela rilis USD terjadwal: "
            + ", ".join(t.strftime("%H:%M") for t in sorted(day_events))
            if day_events
            else "Tidak ada rilis USD terjadwal pada kalender ini."
        )
        cid = f"OBS-XAU-R{str(day).replace('-', '')}-02"
        cards.append(card_block(cid, {
            "instrument_id": "XAUUSDm",
            "venue": "Exness MT5, data historis M15",
            "session": f"{day} (UTC)",
            "mechanism": "Zona ekstrem harian + jendela blackout USD terjadwal (konteks)",
            "observation_window": f"{drow['first_ts']} .. {drow['last_ts']}",
            "structure_note": (
                f"Ekstrem harian terukur: tinggi {float(drow['dhigh']):.2f}, "
                f"rendah {float(drow['dlow']):.2f}. {window_text}"
            ),
            "evidence_ref": "scripts/gen_p1_journal_cards.py; data/historical/xauusdm_m15.parquet; data/calendar_archive/usd_official_schedule_2022_2026.csv",
            "measured_facts": "n=- | cost_r_med=- | ctrl=- | verdict=CONTEXT_ONLY",
            "evidence_label": "EVIDENCE (kalender) / UNVERIFIED (label dampak)",
            "status_evidence": "OBSERVATION_CONTEXT (bukan hasil uji)",
            "structural_invalidation": "Perubahan jadwal rilis atau konfigurasi sesi broker.",
            "plain_summary": (
                "Kartu ini mencatat rentang ekstrem hari tersebut dan kapan jendela "
                "pengumuman terjadwal berlangsung. Label dampak berita masih belum "
                "terverifikasi; kartu ini tidak menyarankan tindakan apa pun."
            ),
            "publication_state": STATE,
        }))
        produced += 1

    text = (
        "# Kartu REGIME_SESSION XAUUSD — smoke internal (belum diterbitkan)\n\n"
        "Status: `INTERNAL_SMOKE_ONLY_PENDING_MANUAL_COMPLIANCE_REVIEW`. "
        "Konteks observasi saja; bukan bukti kinerja dan bukan panduan tindakan.\n\n"
        + "\n\n".join(cards)
        + "\n"
    )
    ok, problems = lint_cards(text)
    n_r01 = sum(1 for c in cards if "-02" not in c.splitlines()[0] and "-01" in c.splitlines()[0])
    print(f"cards_total={len(cards)} r01_approx={n_r01} r02={produced}")
    print(f"output_sha256={hashlib.sha256(text.encode()).hexdigest()}")
    if not ok:
        print("LINT FAIL:")
        for p in problems[:20]:
            print(" -", p)
        sys.exit(1)
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(text, encoding="utf-8")
    print(f"LINT PASS -> {OUT_PATH}")


if __name__ == "__main__":
    main()
