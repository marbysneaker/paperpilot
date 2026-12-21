"""One-minute bars: loading, validation and per-day grouping.

File contract (one file per symbol, ``<dir>/<SYMBOL>.csv``)::

    # REAL minute bars. Source: ...        (or a line containing SYNTHETIC)
    Timestamp,Open,High,Low,Close,Volume
    2026-12-18T14:30:00Z,671.20,671.95,670.88,671.50,812345

``Timestamp`` is the bar's start minute, ISO-8601 (UTC ``Z`` or an offset).
Lines starting with ``#`` are comments; a comment containing "SYNTHETIC" marks
the file as synthetic. Bars outside regular hours (09:30 to that session's
close, 13:00 on early-close days) are dropped on load. Bars on days the
exchange is closed are an error, as are out-of-order or malformed bars.
Missing minutes are allowed (thinly traded minutes have no bar).
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Iterable

from paperpilot.exchange_calendar import REGULAR_OPEN, is_session, session_close

try:
    from zoneinfo import ZoneInfo

    NEW_YORK = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    raise RuntimeError("intraday research needs IANA time zone data (pip install tzdata)")

COLUMNS = ["Timestamp", "Open", "High", "Low", "Close", "Volume"]


class BarError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class MinuteBar:
    ts: datetime  # New York time, bar start
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class SymbolData:
    symbol: str
    days: dict[date, list[MinuteBar]]  # regular-hours bars per session, in time order
    synthetic: bool = False
    cache: dict = field(default_factory=dict, repr=False, compare=False)

    @property
    def dates(self) -> list[date]:
        if self.cache.get("dates_n") != len(self.days):
            self.cache["dates"] = sorted(self.days)
            self.cache["dates_n"] = len(self.days)
        return self.cache["dates"]


def parse_ts(text: str) -> datetime:
    t = text.strip()
    if t.endswith("Z"):
        t = t[:-1] + "+00:00"
    dt = datetime.fromisoformat(t)
    if dt.tzinfo is None:
        raise BarError(f"timestamp {text!r} has no time zone (use UTC 'Z' or an offset)")
    return dt.astimezone(NEW_YORK)


def in_regular_hours(ts: datetime) -> bool:
    d = ts.date()
    return REGULAR_OPEN <= ts.time() < session_close(d)


def group_bars(symbol: str, bars: Iterable[MinuteBar], extra_closures=(), synthetic: bool = False) -> SymbolData:
    days: dict[date, list[MinuteBar]] = {}
    prev: datetime | None = None
    for b in bars:
        if prev is not None and b.ts <= prev:
            raise BarError(f"{symbol}: bars out of order or duplicated at {b.ts.isoformat()}")
        prev = b.ts
        d = b.ts.date()
        if not is_session(d, extra_closures):
            raise BarError(f"{symbol}: bar on {d}, which is not an exchange session")
        if not in_regular_hours(b.ts):
            continue
        if min(b.open, b.high, b.low, b.close) <= 0 or b.volume < 0:
            raise BarError(f"{symbol}: non-positive price or negative volume at {b.ts.isoformat()}")
        if b.high < max(b.open, b.close) or b.low > min(b.open, b.close):
            raise BarError(f"{symbol}: high/low inconsistent with open/close at {b.ts.isoformat()}")
        days.setdefault(d, []).append(b)
    return SymbolData(symbol=symbol, days=days, synthetic=synthetic)


def load_symbol_csv(path: str | Path, symbol: str | None = None, extra_closures=()) -> SymbolData:
    p = Path(path)
    symbol = symbol or p.stem.upper()
    synthetic = False
    rows: list[MinuteBar] = []
    with p.open(newline="", encoding="utf-8") as fh:
        lines = []
        for line in fh:
            if line.lstrip().startswith("#"):
                synthetic = synthetic or "SYNTHETIC" in line.upper()
                continue
            if line.strip():
                lines.append(line)
    reader = csv.DictReader(lines)
    missing = [c for c in COLUMNS if c not in (reader.fieldnames or [])]
    if missing:
        raise BarError(f"{p}: missing column(s) {', '.join(missing)}")
    for n, r in enumerate(reader, start=2):
        try:
            rows.append(MinuteBar(parse_ts(r["Timestamp"]), float(r["Open"]), float(r["High"]),
                                  float(r["Low"]), float(r["Close"]), float(r["Volume"])))
        except (ValueError, TypeError) as exc:
            raise BarError(f"{p}: bad row {n}: {exc}") from None
    if not rows:
        raise BarError(f"{p}: no bars")
    return group_bars(symbol, rows, extra_closures, synthetic)


def load_dir(directory: str | Path, symbols: Iterable[str], extra_closures=()) -> dict[str, SymbolData]:
    d = Path(directory)
    out = {}
    for s in symbols:
        f = d / f"{s.upper()}.csv"
        if not f.is_file():
            raise BarError(f"no minute data for {s} (expected {f}); run scripts/download_minute_bars.py")
        out[s.upper()] = load_symbol_csv(f, s.upper(), extra_closures)
    return out


def write_symbol_csv(path: str | Path, data: SymbolData, header_comment: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", newline="", encoding="utf-8") as fh:
        fh.write(f"# {header_comment}\n")
        w = csv.writer(fh)
        w.writerow(COLUMNS)
        for d in data.dates:
            for b in data.days[d]:
                w.writerow([b.ts.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            f"{b.open:.4f}", f"{b.high:.4f}", f"{b.low:.4f}", f"{b.close:.4f}", f"{b.volume:.0f}"])


def at(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=NEW_YORK)


def minutes_after(d: date, t: time, minutes: int) -> datetime:
    return at(d, t) + timedelta(minutes=minutes)
