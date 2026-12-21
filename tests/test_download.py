from __future__ import annotations

import importlib.util
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from paperpilot.data import load_csv
from paperpilot.exchange_calendar import sessions_between

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("download_spy", ROOT / "scripts" / "download_spy.py")
dl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dl)

NY = ZoneInfo("America/New_York")


def ny(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=NY)


def yahoo_payload(days: list[date]) -> dict:
    """Shape of Yahoo's chart response; every bar (even a live one) has open and close."""
    ts = [int(datetime(d.year, d.month, d.day, 9, 30, tzinfo=NY).timestamp()) for d in days]
    n = len(days)
    return {"chart": {"result": [{
        "meta": {"gmtoffset": -18000},
        "timestamp": ts,
        "indicators": {"quote": [{
            "open": [400.0 + i for i in range(n)], "high": [402.0 + i for i in range(n)],
            "low": [399.0 + i for i in range(n)], "close": [401.0 + i for i in range(n)],
        }]},
        "events": {"dividends": {}},
    }]}}


def test_mid_session_download_drops_todays_unfinished_bar(tmp_path, monkeypatch):
    days = sessions_between(date(2025, 6, 2), date(2026, 12, 21))  # ends Monday 2026-12-21
    payload = yahoo_payload(days)
    raw = dl.parse_yahoo(payload)
    assert raw[-1][0] == date(2026, 12, 21) and raw[-1][4] is not None  # live bar looks complete

    monkeypatch.setattr(dl, "from_yahoo", lambda start: (dl.parse_yahoo(payload), "mock"))
    out = tmp_path / "spy.csv"
    assert dl.main([str(out), "--source", "yahoo"], now=ny(2026, 12, 21, 11, 0)) == 0
    data = load_csv(out)
    assert data.bars[-1].date == date(2026, 12, 18)
    assert len(data.bars) == len(days) - 1

    # after the close (plus margin) the same bar is kept
    assert dl.main([str(out), "--source", "yahoo"], now=ny(2026, 12, 21, 16, 30)) == 0
    assert load_csv(out).bars[-1].date == date(2026, 12, 21)


def test_completed_only_handles_early_close_and_future_rows():
    rows = [(date(2026, 11, 25), 1, 1, 1, 1, 0.0),
            (date(2026, 11, 27), 1, 1, 1, 1, 0.0),   # day after Thanksgiving: early close 13:00
            (date(2026, 11, 30), 1, 1, 1, 1, 0.0)]   # a future-dated row must never be kept
    kept = dl.completed_only(rows, ny(2026, 11, 27, 12, 0))
    assert [r[0] for r in kept] == [date(2026, 11, 25)]
    kept = dl.completed_only(rows, ny(2026, 11, 27, 16, 20))
    assert [r[0] for r in kept] == [date(2026, 11, 25), date(2026, 11, 27)]


def test_completed_only_uses_new_york_time_not_utc():
    rows = [(date(2026, 12, 21), 1, 1, 1, 1, 0.0)]
    # 21:00 UTC is 16:00 in New York: still before the completion cutoff
    assert dl.completed_only(rows, datetime(2026, 12, 21, 21, 0, tzinfo=timezone.utc)) == []
    assert dl.completed_only(rows, datetime(2026, 12, 21, 21, 30, tzinfo=timezone.utc)) == rows


def test_stooq_rows_are_filtered_the_same_way():
    text = "Date,Open,High,Low,Close,Volume\n2026-12-18,1,1,1,1,10\n2026-12-21,1,1,1,1,5\n"
    rows = dl.parse_stooq(text, date(2026, 1, 1))
    assert [r[0] for r in dl.completed_only(rows, ny(2026, 12, 21, 10, 0))] == [date(2026, 12, 18)]
