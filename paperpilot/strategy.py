"""Signal logic for the 200-day-average rule, at a weekly or daily cadence.

Rule: on a signal session, compare that session's close with the simple
average of the last ``window`` closes (including that close). Close strictly
above the average -> hold SPY; otherwise -> hold cash. The resulting target is
acted on at the *next* session's open, never at the signal close.

Cadence decides which sessions are signal sessions:

- ``weekly``: the last trading session of each calendar (ISO) week.
- ``daily``: every trading session.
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


CADENCES = ("weekly", "daily")


def signal_flags(dates: list[date], cadence: str = "weekly") -> list[bool]:
    """True where a session is a signal session for ``cadence``.

    As for the weekly flags, the final session in the data is never flagged:
    there is no next open in the data at which its signal could be filled.
    """
    if cadence == "weekly":
        return week_end_flags(dates)
    if cadence == "daily":
        return [i < len(dates) - 1 for i in range(len(dates))]
    raise ValueError(f"unknown cadence {cadence!r}; expected one of {', '.join(CADENCES)}")


def rule_signals(bars: list[Bar], window: int = 200, cadence: str = "weekly") -> dict[int, bool]:
    """Map signal session index -> target (True = hold SPY, False = cash).

    Only signal sessions with a full ``window`` of closes are included.
    """
    closes = [b.close for b in bars]
    avg = sma(closes, window)
    flags = signal_flags([b.date for b in bars], cadence)
    return {
        i: closes[i] > avg[i]  # type: ignore[operator]
        for i in range(len(bars))
        if flags[i] and avg[i] is not None
    }


def weekly_signals(bars: list[Bar], window: int = 200) -> dict[int, bool]:
    """Week-end session index -> target (the weekly cadence of ``rule_signals``)."""
    return rule_signals(bars, window, "weekly")


def daily_signals(bars: list[Bar], window: int = 200) -> dict[int, bool]:
    """Session index -> target for every session (the daily cadence of ``rule_signals``)."""
    return rule_signals(bars, window, "daily")
