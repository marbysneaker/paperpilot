"""NYSE full-day trading calendar (stdlib only), used to validate daily data.

Covers the regular holiday rules from 1990 onward plus the known unscheduled
full-day closures listed in ``SPECIAL_CLOSURES``. Closures that this module
does not know about (e.g. a future national day of mourning) can be supplied
by the caller as ``extra_closures``.

NYSE observance rules: a holiday on Sunday is observed on Monday; on Saturday
it is observed on the preceding Friday, except New Year's Day, which is then
not observed at all (e.g. Fri 2021-12-31 was a normal session).
"""

from __future__ import annotations

from datetime import date, time, timedelta
from functools import lru_cache
from typing import Iterable

FIRST_SUPPORTED_YEAR = 1990

# Unscheduled full-day closures (not covered by the regular rules).
SPECIAL_CLOSURES: frozenset[date] = frozenset({
    date(1994, 4, 27),   # President Nixon funeral
    date(2001, 9, 11), date(2001, 9, 12), date(2001, 9, 13), date(2001, 9, 14),  # 9/11
    date(2004, 6, 11),   # President Reagan funeral
    date(2007, 1, 2),    # President Ford funeral
    date(2012, 10, 29), date(2012, 10, 30),  # Hurricane Sandy
    date(2018, 12, 5),   # President G.H.W. Bush funeral
    date(2025, 1, 9),    # President Carter funeral
})


def easter(year: int) -> date:
    """Gregorian Easter Sunday (anonymous algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    d = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: date) -> date | None:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


@lru_cache(maxsize=None)
def holidays(year: int) -> frozenset[date]:
    """Regular NYSE full-day holidays (and special closures) in ``year``."""
    if year < FIRST_SUPPORTED_YEAR:
        raise ValueError(f"calendar supports {FIRST_SUPPORTED_YEAR} onward, not {year}")
    hol: set[date] = set()
    ny = date(year, 1, 1)
    if ny.weekday() == 6:
        hol.add(ny + timedelta(days=1))
    elif ny.weekday() < 5:
        hol.add(ny)
    # (Saturday New Year's Day: not observed.)
    if year >= 1998:
        hol.add(_nth_weekday(year, 1, 0, 3))      # Martin Luther King Jr. Day
    hol.add(_nth_weekday(year, 2, 0, 3))          # Washington's Birthday
    hol.add(easter(year) - timedelta(days=2))     # Good Friday
    hol.add(_last_weekday(year, 5, 0))            # Memorial Day
    if year >= 2022:
        hol.add(_observed(date(year, 6, 19)))     # Juneteenth
    hol.add(_observed(date(year, 7, 4)))          # Independence Day
    hol.add(_nth_weekday(year, 9, 0, 1))          # Labor Day
    hol.add(_nth_weekday(year, 11, 3, 4))         # Thanksgiving
    hol.add(_observed(date(year, 12, 25)))        # Christmas
    hol |= {d for d in SPECIAL_CLOSURES if d.year == year}
    return frozenset(hol)


def is_session(d: date, extra_closures: Iterable[date] = ()) -> bool:
    return d.weekday() < 5 and d not in holidays(d.year) and d not in set(extra_closures)


def sessions_between(start: date, end: date, extra_closures: Iterable[date] = ()) -> list[date]:
    """All NYSE sessions in [start, end], inclusive."""
    extra = set(extra_closures)
    out, d = [], start
    while d <= end:
        if d.weekday() < 5 and d not in holidays(d.year) and d not in extra:
            out.append(d)
        d += timedelta(days=1)
    return out


def calendar_mismatches(
    dates: list[date], extra_closures: Iterable[date] = ()
) -> tuple[list[date], list[date]]:
    """Return (missing sessions, rows on non-session days) for sorted ``dates``."""
    if not dates:
        return [], []
    expected = sessions_between(dates[0], dates[-1], extra_closures)
    have, want = set(dates), set(expected)
    return sorted(want - have), sorted(have - want)


# --------------------------------------------------------------------------- early closes

REGULAR_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)


@lru_cache(maxsize=None)
def early_closes(year: int) -> frozenset[date]:
    """Sessions that close at 13:00 New York (current NYSE rules).

    - the day after Thanksgiving
    - Christmas Eve, when it is a weekday session (when Christmas falls on a
      Saturday, Dec 24 is the observed holiday instead)
    - July 3, when it is Monday to Thursday (Independence Day on Tuesday to
      Friday); when July 4 is a Saturday, July 3 is the observed holiday

    These are the rules NYSE has used in recent years; older years had
    occasional extra early closes this does not list.
    """
    out = {_nth_weekday(year, 11, 3, 4) + timedelta(days=1)}
    for d in (date(year, 12, 24), date(year, 7, 3)):
        if d.month == 7 and d.weekday() > 3:
            continue
        if is_session(d):
            out.add(d)
    return frozenset(out)


def session_close(d: date) -> time:
    """Regular-hours close for session ``d`` (13:00 on early-close days, else 16:00)."""
    return EARLY_CLOSE if d in early_closes(d.year) else REGULAR_CLOSE
