"""Signal logic for the weekly 200-day-average rule.

Rule: on the last trading session of each calendar (ISO) week, compare that
session's close with the simple average of the last ``window`` closes
(including that close). Close strictly above the average -> hold SPY;
otherwise -> hold cash. The resulting target is acted on at the *next*
session's open, never at the signal close.
"""

from __future__ import annotations

from datetime import date

from paperpilot.data import Bar


def sma(values: list[float], window: int) -> list[float | None]:
    """Trailing simple moving average; None until ``window`` values exist."""
    if window <= 0:
        raise ValueError("window must be positive")
    out: list[float | None] = [None] * len(values)
    running = 0.0
    for i, v in enumerate(values):
        running += v
        if i >= window:
            running -= values[i - window]
        if i >= window - 1:
            out[i] = running / window
    return out


def _week_key(d: date) -> tuple[int, int]:
    iso = d.isocalendar()
    return (iso[0], iso[1])


def week_end_flags(dates: list[date]) -> list[bool]:
    """True where a session is the last trading session of its ISO week.

    A session is the week's last when the next session in the data falls in a
    different ISO week. This handles holiday-shortened weeks (e.g. Good Friday
    closed -> Thursday is the week's last session). The final session in the
    data is never flagged: whether the week continues is unknown, and there is
    no next open at which a signal could be filled anyway.

    This relies on ``dates`` being complete exchange sessions: a missing
    regular session would look like a holiday. ``paperpilot.data`` rejects such
    gaps against the exchange calendar, and ``run_period`` re-checks them.
    """
    flags = [False] * len(dates)
    for i in range(len(dates) - 1):
        flags[i] = _week_key(dates[i + 1]) != _week_key(dates[i])
    return flags


def weekly_signals(bars: list[Bar], window: int = 200) -> dict[int, bool]:
    """Map week-end session index -> target (True = hold SPY, False = cash).

    Only week-ends with a full ``window`` of closes are included.
    """
    closes = [b.close for b in bars]
    avg = sma(closes, window)
    flags = week_end_flags([b.date for b in bars])
    return {
        i: closes[i] > avg[i]  # type: ignore[operator]
        for i in range(len(bars))
        if flags[i] and avg[i] is not None
    }
