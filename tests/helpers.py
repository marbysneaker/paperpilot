from __future__ import annotations

from datetime import date, timedelta

from paperpilot.data import Bar


def weekdays(start: date, count: int, skip: set[date] | frozenset = frozenset()) -> list[date]:
    out, d = [], start
    while len(out) < count:
        if d.weekday() < 5 and d not in skip:
            out.append(d)
        d += timedelta(days=1)
    return out


def make_bars(dates: list[date], closes: list[float], opens: list[float] | None = None,
              dividends: dict[date, float] | None = None) -> list[Bar]:
    opens = opens or [c * 1.001 for c in closes]  # distinct from close so fills are identifiable
    dividends = dividends or {}
    return [Bar(date=d, open=o, close=c, dividend=dividends.get(d, 0.0))
            for d, o, c in zip(dates, opens, closes)]
