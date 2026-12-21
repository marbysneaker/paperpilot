"""Deterministic SYNTHETIC minute bars for demos and tests. Not market data."""

from __future__ import annotations

import math
import random
from datetime import date, timedelta

from paperpilot.exchange_calendar import REGULAR_OPEN, session_close, sessions_between
from paperpilot.intraday.bars import MinuteBar, SymbolData, at

DEMO_SYMBOLS = {"SPY": 600.0, "QQQ": 520.0, "AAPL": 230.0, "NVDA": 140.0, "TSLA": 330.0, "AMD": 150.0}


def synthetic_symbol(symbol: str, start_price: float, days: list[date], seed: int) -> SymbolData:
    rng = random.Random(f"{seed}-{symbol}")
    vol = 0.0006 if symbol in ("SPY", "QQQ") else 0.0012  # per-minute volatility
    base_volume = 40_000 if symbol in ("SPY", "QQQ") else 25_000
    price = start_price
    out: dict[date, list[MinuteBar]] = {}
    for d in days:
        gap = rng.gauss(0.0003, 0.006 if vol < 0.001 else 0.012)
        hot = rng.random() < 0.15  # some sessions trade with unusual volume and drift
        # Zero-mean drift: some sessions trend up, some down, none on average.
        drift = rng.gauss(0.0, 0.00002) * (3 if hot else 1)
        vol_mult = rng.uniform(2.0, 4.0) if hot else rng.uniform(0.7, 1.3)
        price *= math.exp(gap)
        n = int((at(d, session_close(d)) - at(d, REGULAR_OPEN)).total_seconds() // 60)
        bars = []
        for m in range(n):
            ts = at(d, REGULAR_OPEN) + timedelta(minutes=m)
            o = price
            c = o * math.exp(drift + rng.gauss(0, vol))
            hi = max(o, c) * math.exp(abs(rng.gauss(0, vol / 2)))
            lo = min(o, c) * math.exp(-abs(rng.gauss(0, vol / 2)))
            u = 1.0 + 2.5 * ((m - n / 2) / (n / 2)) ** 2  # U-shaped intraday volume
            v = base_volume * u * vol_mult * rng.uniform(0.6, 1.4)
            bars.append(MinuteBar(ts, round(o, 4), round(hi, 4), round(lo, 4), round(c, 4), round(v)))
            price = c
        out[d] = bars
    return SymbolData(symbol, out, synthetic=True)


def synthetic_universe(start: date = date(2026, 1, 2), end: date = date(2026, 12, 18),
                       symbols: dict[str, float] | None = None, seed: int = 20261221) -> dict[str, SymbolData]:
    days = sessions_between(start, end)
    return {s: synthetic_symbol(s, p, days, seed) for s, p in (symbols or DEMO_SYMBOLS).items()}
