"""Exness MT5 Data Ingestion Client (Windows Native).

Ingests M1, M15, H1, and H4 OHLCV bars plus tick volume via the official MetaTrader5
Python package. Maps broker data into immutable CandleRecord objects.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from engine.models import CandleRecord, Timeframe

logger = logging.getLogger("aeterna.ingestion.exness")

# Mapping of engine timeframes to MetaTrader5 constants
TIMEFRAME_MAP: dict[Timeframe, str] = {
    "M1": "TIMEFRAME_M1",
    "M15": "TIMEFRAME_M15",
    "H1": "TIMEFRAME_H1",
    "H4": "TIMEFRAME_H4",
}


class ExnessIngestionError(Exception):
    """Raised when Exness MT5 ingestion fails or terminal is unresponsive."""


class ExnessClient:
    """Handles communication with local MetaTrader 5 terminal for Exness."""

    def __init__(
        self,
        login: int | None = None,
        password: Any | None = None,
        server: str | None = None,
        symbol: str = "XAUUSD",
        expected_trade_mode: int | None = None,
    ) -> None:
        self.login = login
        self.password = password
        self.server = server
        self.symbol = symbol
        self.expected_trade_mode = expected_trade_mode
        self._connected = False
        self._mt5: Any = None
        self._lock = threading.RLock()

    @property
    def lock(self) -> threading.RLock:
        """Reentrant lock protecting MT5 C-extension access across threads."""
        return self._lock

    def get_lock(self) -> threading.RLock:
        """Helper to obtain MT5 mutual exclusion lock."""
        return self._lock

    @staticmethod
    def route_candidates(symbol: str) -> list[str]:
        """Return ordered broker symbol candidates without mutating caller input."""
        clean = symbol.strip()
        if not clean:
            return []
        if clean.endswith(("m", "c")):
            return [clean]
        return [clean, f"{clean}m", f"{clean}c"]

    @property
    def connected(self) -> bool:
        """Return connection state to MT5 terminal."""
        return self._connected

    @connected.setter
    def connected(self, value: bool) -> None:
        """Set connection state."""
        self._connected = value

    @property
    def mt5(self) -> Any:
        """Return MT5 module reference."""
        return self._mt5

    @mt5.setter
    def mt5(self, value: Any) -> None:
        """Set MT5 module reference."""
        self._mt5 = value

    def _account_matches_guard(self, acc: Any) -> tuple[bool, str]:
        """Verify MT5 account login, server, and trade_mode against configured guards."""
        if acc is None:
            return False, "account_info_missing"
        if self.login is not None and getattr(acc, "login", None) != int(self.login):
            return False, f"login_mismatch:{getattr(acc, 'login', None)}"
        if self.server is not None and self.server.strip():
            actual_server = str(getattr(acc, "server", "") or "").strip()
            if actual_server.lower() != self.server.strip().lower():
                return False, f"server_mismatch:{actual_server}"
        if self.expected_trade_mode is not None:
            actual_mode = getattr(acc, "trade_mode", None)
            if actual_mode != int(self.expected_trade_mode):
                return False, f"trade_mode_mismatch:{actual_mode}"
        return True, "ok"

    def is_terminal_alive(self) -> bool:
        """Check MT5 terminal connection health; reset _connected=False on failure."""
        with self._lock:
            if not self._connected or self._mt5 is None:
                return False
            if hasattr(self._mt5, "terminal_info"):
                try:
                    tinfo = self._mt5.terminal_info()
                except Exception:
                    self._connected = False
                    return False
                if tinfo is not None and not bool(getattr(tinfo, "connected", False)):
                    logger.warning(
                        "MT5 terminal disconnected; resetting connected=False."
                    )
                    self._connected = False
                    return False
            return True

    def connect(self) -> bool:
        """Initialize connection to local MetaTrader 5 terminal with strict guards."""
        with self._lock:
            self._connected = False
            try:
                import MetaTrader5 as mt5  # type: ignore

                self._mt5 = mt5
            except ImportError:
                logger.warning(
                    "MetaTrader5 package not available in current environment."
                )
                return False

            if not self._mt5.initialize():
                err = self._mt5.last_error()
                logger.error("MT5 initialize() failed with error: %s", err)
                return False

            # Check if terminal is already authorized with the exact target account/server/mode
            already_authorized = False
            if hasattr(self._mt5, "account_info"):
                acc = self._mt5.account_info()
                if acc is not None and self.login is not None:
                    ok, reason = self._account_matches_guard(acc)
                    if ok:
                        already_authorized = True
                        logger.info(
                            "MT5 terminal already active and authorized for account %s (%s)",
                            self.login,
                            getattr(acc, "server", ""),
                        )
                    else:
                        logger.warning(
                            "Active MT5 account rejected by guard (%s); attempting explicit login.",
                            reason,
                        )
                elif acc is not None and self.login is None:
                    ok, reason = self._account_matches_guard(acc)
                    if not ok:
                        logger.error(
                            "MT5 account guard failed (fail-closed): %s", reason
                        )
                        return False

            if (
                not already_authorized
                and self.login is not None
                and not (self.password and self.server)
            ):
                logger.error(
                    "MT5 active account does not match login=%s and credentials are incomplete (fail-closed).",
                    self.login,
                )
                return False

            if not already_authorized and self.login and self.password and self.server:
                get_secret = getattr(self.password, "get_secret_value", None)
                pass_str: str = (
                    str(get_secret()) if callable(get_secret) else str(self.password)
                )
                try:
                    authorized = bool(
                        self._mt5.login(
                            login=int(self.login),
                            password=pass_str,
                            server=str(self.server),
                        )
                    )
                finally:
                    del pass_str

                if not authorized:
                    err = self._mt5.last_error()
                    logger.error("MT5 login failed: %s", err)
                    return False

                if hasattr(self._mt5, "account_info"):
                    post_acc = self._mt5.account_info()
                    ok, reason = self._account_matches_guard(post_acc)
                    if not ok:
                        logger.error(
                            "Post-login MT5 account guard failed (fail-closed): %s",
                            reason,
                        )
                        return False

            if (
                hasattr(self._mt5, "symbol_info")
                and self._mt5.symbol_info(self.symbol) is None
            ):
                logger.error(
                    "Exact symbol '%s' not found on broker (fallback/auto-suffix forbidden per ADR-032/ADR-037)",
                    self.symbol,
                )
                return False

            self._connected = True
            logger.info(
                "Successfully connected to MT5 (Symbol: %s, Server: %s)",
                self.symbol,
                self.server or "active",
            )
            return True

    def disconnect(self) -> None:
        """Shutdown MT5 terminal connection."""
        with self._lock:
            if self._mt5 and self._connected:
                self._mt5.shutdown()
                self._connected = False

    def ensure_symbols_selected(self, symbols: Iterable[str]) -> dict[str, bool]:
        """Call mt5.symbol_select(sym, True) for every active symbol under lock."""
        results: dict[str, bool] = {}
        with self._lock:
            if not self._connected or self._mt5 is None:
                logger.warning("ensure_symbols_selected called while MT5 disconnected.")
                for sym in symbols:
                    clean = str(sym).strip()
                    if clean:
                        results[clean] = False
                return results
            if not hasattr(self._mt5, "symbol_select"):
                logger.warning("MT5 module missing symbol_select attribute.")
                for sym in symbols:
                    clean = str(sym).strip()
                    if clean:
                        results[clean] = False
                return results
            for sym in symbols:
                clean = str(sym).strip()
                if not clean:
                    continue
                try:
                    ok = bool(self._mt5.symbol_select(clean, True))
                except Exception as exc:  # noqa: BLE001
                    logger.error("mt5.symbol_select(%r, True) raised: %s", clean, exc)
                    ok = False
                if not ok:
                    logger.error(
                        "mt5.symbol_select(%r, True) returned False after connect/reconnect.",
                        clean,
                    )
                results[clean] = ok
        return results

    @staticmethod
    def compute_backoff_delay(
        attempt: int,
        *,
        base_seconds: float = 2.0,
        max_seconds: float = 60.0,
    ) -> float:
        """Compute capped exponential backoff delay in seconds."""
        if base_seconds <= 0.0:
            raise ValueError("base_seconds must be positive")
        if max_seconds < base_seconds:
            raise ValueError("max_seconds must be >= base_seconds")
        exp = max(0, int(attempt))
        # Clamp exponent to avoid overflow on long offline periods.
        delay = base_seconds * (2 ** min(exp, 20))
        return float(min(max_seconds, delay))

    def fetch_recent_candles(
        self,
        timeframe: Timeframe,
        count: int = 100,
    ) -> list[CandleRecord]:
        """Fetch latest closed/open bars from MT5 and transform into CandleRecord list."""
        with self._lock:
            if not self._connected or not self._mt5:
                raise ExnessIngestionError("MT5 terminal is not connected.")

            tf_attr = TIMEFRAME_MAP.get(timeframe)
            if not tf_attr or not hasattr(self._mt5, tf_attr):
                raise ExnessIngestionError(f"Unsupported timeframe: {timeframe}")

            mt5_tf = getattr(self._mt5, tf_attr)
            rates = self._mt5.copy_rates_from_pos(self.symbol, mt5_tf, 0, count)

            if rates is None or len(rates) == 0:
                err = self._mt5.last_error()
                self._connected = False
                raise ExnessIngestionError(
                    f"Failed to copy rates for {self.symbol} ({timeframe}): {err}"
                )

            return self.transform_rates_to_candles(rates, timeframe, self.symbol)

    @staticmethod
    def transform_rates_to_candles(
        rates: Any,
        timeframe: Timeframe,
        symbol: str = "XAUUSD",
    ) -> list[CandleRecord]:
        """Transform numpy structured array from MT5 to domain CandleRecord list."""
        candles: list[CandleRecord] = []
        for bar in rates:
            # MT5 time is epoch integer in UTC
            dt = datetime.fromtimestamp(bar["time"], tz=timezone.utc)
            timestamp_utc = dt.strftime("%Y-%m-%dT%H:%M:%SZ")

            candles.append(
                CandleRecord(
                    pair=symbol,
                    timeframe=timeframe,
                    timestamp_utc=timestamp_utc,
                    source="exness_mt5",
                    open=float(bar["open"]),
                    high=float(bar["high"]),
                    low=float(bar["low"]),
                    close=float(bar["close"]),
                    tick_volume=int(bar["tick_volume"]),
                )
            )
        return candles

    def get_current_spread_pips(self, pip_size: float = 0.1) -> float:
        """Retrieve real-time bid/ask and return spread normalized by pip_size."""
        if pip_size <= 0.0:
            raise ValueError(f"pip_size must be positive, got {pip_size}")
        with self._lock:
            if not self._connected or not self._mt5:
                raise ExnessIngestionError("MT5 terminal is not connected.")

            tick = self._mt5.symbol_info_tick(self.symbol)
            if tick is None:
                raise ExnessIngestionError(f"Failed to fetch tick for {self.symbol}")

            spread_price = float(tick.ask - tick.bid)
            return round(spread_price / pip_size, 2)
