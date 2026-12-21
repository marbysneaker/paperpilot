"""Load and validate daily OHLC price data from CSV.

Accepted format: a header row with (case-insensitive) columns ``Date``, ``Open``,
``Close`` and optionally ``High``, ``Low``, ``Dividend``. Lines starting with ``#``
are comments; a comment containing the word ``SYNTHETIC`` marks the file as
synthetic data, and the CLI prints a warning banner for it.
"""

from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path


@dataclass(frozen=True)
class Bar:
    date: date
    open: float
    close: float
    high: float | None = None
    low: float | None = None
    # Cash dividend per share whose ex-date is this session (0 if none).
    dividend: float = 0.0


@dataclass
class PriceData:
    bars: list[Bar]
    has_dividend_column: bool = False
    synthetic: bool = False
    comments: list[str] = field(default_factory=list)

    def slice(self, end_inclusive: int) -> "PriceData":
        """Return a copy truncated to bars[0..end_inclusive] (nothing later is visible)."""
        return PriceData(
            bars=self.bars[: end_inclusive + 1],
            has_dividend_column=self.has_dividend_column,
            synthetic=self.synthetic,
            comments=list(self.comments),
        )


class DataError(ValueError):
    pass


_ALIASES = {
    "date": "date",
    "open": "open",
    "high": "high",
    "low": "low",
    "close": "close",
    "dividend": "dividend",
    "dividends": "dividend",
}


def _num(raw: str | None, *, row: int, col: str, required: bool) -> float | None:
    if raw is None or raw.strip() == "" or raw.strip().lower() in {"null", "nan", "na"}:
        if required:
            raise DataError(f"row {row}: missing value for {col!r}")
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise DataError(f"row {row}: bad number {raw!r} for {col!r}") from exc
    if math.isnan(value) or math.isinf(value):
        raise DataError(f"row {row}: non-finite value for {col!r}")
    return value


def parse_csv_text(text: str) -> PriceData:
    comments: list[str] = []
    body_lines: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            comments.append(line.lstrip()[1:].strip())
        elif line.strip():
            body_lines.append(line)
    if not body_lines:
        raise DataError("CSV has no header/data rows")

    reader = csv.DictReader(io.StringIO("\n".join(body_lines)))
    if reader.fieldnames is None:
        raise DataError("CSV has no header row")
    colmap: dict[str, str] = {}
    for name in reader.fieldnames:
        key = _ALIASES.get(name.strip().lower())
        if key and key not in colmap:
            colmap[key] = name
    for needed in ("date", "open", "close"):
        if needed not in colmap:
            raise DataError(f"CSV is missing required column {needed!r}; found {reader.fieldnames}")
    has_div = "dividend" in colmap

    bars: list[Bar] = []
    for rownum, row in enumerate(reader, start=2):
        try:
            d = date.fromisoformat(row[colmap["date"]].strip()[:10])
        except (ValueError, AttributeError) as exc:
            raise DataError(f"row {rownum}: bad date {row.get(colmap['date'])!r}") from exc
        o = _num(row.get(colmap["open"]), row=rownum, col="open", required=True)
        c = _num(row.get(colmap["close"]), row=rownum, col="close", required=True)
        h = _num(row.get(colmap["high"]), row=rownum, col="high", required=False) if "high" in colmap else None
        lo = _num(row.get(colmap["low"]), row=rownum, col="low", required=False) if "low" in colmap else None
        dv = _num(row.get(colmap["dividend"]), row=rownum, col="dividend", required=False) if has_div else None
        if o <= 0 or c <= 0:
            raise DataError(f"row {rownum}: prices must be positive")
        if dv is not None and dv < 0:
            raise DataError(f"row {rownum}: dividend must be >= 0")
        bars.append(Bar(date=d, open=o, close=c, high=h, low=lo, dividend=dv or 0.0))

    validate_bars(bars)
    synthetic = any("SYNTHETIC" in c.upper() for c in comments)
    return PriceData(bars=bars, has_dividend_column=has_div, synthetic=synthetic, comments=comments)


def validate_bars(bars: list[Bar]) -> None:
    if not bars:
        raise DataError("no price rows")
    for prev, cur in zip(bars, bars[1:]):
        if cur.date <= prev.date:
            raise DataError(f"dates must be strictly increasing: {prev.date} then {cur.date}")
    for b in bars:
        if b.date.weekday() >= 5:
            raise DataError(f"{b.date} is a weekend; expected trading sessions only")


def load_csv(path: str | Path) -> PriceData:
    return parse_csv_text(Path(path).read_text(encoding="utf-8"))
