#!/usr/bin/env python3
"""Download real SPY daily history from a free, credential-free source.

Tries, in order:
  1. Yahoo Finance chart endpoint (unofficial, free, no key). Output prices are
     split-adjusted but NOT dividend-adjusted, and a Dividend column carries
     cash dividends on their ex-dates -> use with ``--dividends cash`` (the
     default ``auto`` picks this up).
  2. Stooq CSV export (free, no key). Stooq does not supply a dividend column
     and its prices may already be adjusted, so the file is written without a
     Dividend column -> the backtest runs price-only for both accounts.

Only COMPLETED sessions are written. A session still trading can already show
an open and a "close" (the latest price), so any row dated today in New York is
dropped unless the time there is past 16:15 (also covers early-close days, which
end at 13:00), and any row dated after today is dropped. The written dates are
then checked against the NYSE calendar; gaps are reported.

If the network blocks both sources, the script exits non-zero and explains; the
bundled synthetic CSV still works for demos. No credentials are used or stored.
The downloaded file (data/spy_daily.csv by default) is git-ignored.

Usage: python scripts/download_spy.py [OUT_CSV] [--start YYYY-MM-DD]
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from paperpilot.exchange_calendar import calendar_mismatches  # noqa: E402

UA = "Mozilla/5.0 (compatible; paperpilot-backtest/0.1)"
TIMEOUT = 30
# A session counts as complete only after this New York time on its own date
# (regular close 16:00, plus a margin for the official closing print).
COMPLETE_AFTER = time(16, 15)

try:
    from zoneinfo import ZoneInfo

    NEW_YORK = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - no tz database available
    # Fixed UTC-5 is never later than real New York time, so it can only drop
    # more rows, never keep an unfinished one.
    NEW_YORK = timezone(timedelta(hours=-5))

Row = tuple  # (date, open, high, low, close, dividend or None)


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


def completed_only(rows: list[Row], now: datetime) -> list[Row]:
    """Drop rows whose session may still be trading as of ``now`` (tz-aware)."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    local = now.astimezone(NEW_YORK)
    today = local.date()
    today_done = local.time() >= COMPLETE_AFTER
    return [r for r in rows if r[0] < today or (r[0] == today and today_done)]


def parse_yahoo(payload: dict) -> list[Row]:
    res = payload["chart"]["result"][0]
    tz_offset = res["meta"].get("gmtoffset", 0)
    q = res["indicators"]["quote"][0]
    divs: dict[date, float] = {}
    for ev in (res.get("events") or {}).get("dividends", {}).values():
        d = datetime.fromtimestamp(ev["date"] + tz_offset, tz=timezone.utc).date()
        divs[d] = divs.get(d, 0.0) + float(ev["amount"])
    rows = []
    for k, ts in enumerate(res["timestamp"]):
        o, h, lo, c = q["open"][k], q["high"][k], q["low"][k], q["close"][k]
        if None in (o, c):
            continue
        d = datetime.fromtimestamp(ts + tz_offset, tz=timezone.utc).date()
        rows.append((d, o, h, lo, c, divs.get(d, 0.0)))
    return rows


def parse_stooq(text: str, start: date) -> list[Row]:
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or "Close" not in reader.fieldnames:
        raise ValueError(f"unexpected Stooq response: {text[:120]!r}")
    rows = []
    for r in reader:
        d = date.fromisoformat(r["Date"])
        if d >= start and r["Open"] and r["Close"]:
            rows.append((d, float(r["Open"]), float(r["High"]), float(r["Low"]), float(r["Close"]), None))
    return rows


def from_yahoo(start: date) -> tuple[list[Row], str]:
    p1 = int(datetime(start.year, start.month, start.day, tzinfo=timezone.utc).timestamp())
    p2 = int(datetime.now(timezone.utc).timestamp())
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/SPY?period1={p1}&period2={p2}"
           "&interval=1d&events=div&includeAdjustedClose=false")
    return parse_yahoo(json.loads(_get(url))), \
        "Yahoo Finance chart API (unofficial); split-adjusted, NOT dividend-adjusted"


def from_stooq(start: date) -> tuple[list[Row], str]:
    text = _get("https://stooq.com/q/d/l/?s=spy.us&i=d").decode("utf-8", "replace")
    return parse_stooq(text, start), \
        "Stooq CSV export; adjustment basis not guaranteed, no dividend column (price-only backtest)"


def write(path: Path, rows: list[Row], note: str) -> None:
    rows = sorted({r[0]: r for r in rows}.values())
    has_div = bool(rows) and rows[0][5] is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(f"# REAL SPY daily history. Source: {note}. Completed sessions only, "
                 f"through {rows[-1][0].isoformat()}. Downloaded {date.today().isoformat()}.\n")
        fh.write("Date,Open,High,Low,Close" + (",Dividend" if has_div else "") + "\n")
        for d, o, h, lo, c, dv in rows:
            line = f"{d.isoformat()},{o:.4f},{(h or 0):.4f},{(lo or 0):.4f},{c:.4f}"
            if has_div:
                line += f",{dv:.4f}"
            fh.write(line + "\n")


def main(argv: list[str] | None = None, now: datetime | None = None) -> int:
    ap = argparse.ArgumentParser(description="Download real SPY daily history (free source, no credentials).")
    ap.add_argument("out", nargs="?", default=str(Path(__file__).resolve().parent.parent / "data" / "spy_daily.csv"))
    ap.add_argument("--start", type=date.fromisoformat, default=date(1993, 1, 29))
    ap.add_argument("--source", choices=["auto", "yahoo", "stooq"], default="auto")
    args = ap.parse_args(argv)
    now = now or datetime.now(timezone.utc)

    sources = {"yahoo": from_yahoo, "stooq": from_stooq}
    order = ["yahoo", "stooq"] if args.source == "auto" else [args.source]
    errors = []
    for name in order:
        try:
            raw, note = sources[name](args.start)
            rows = completed_only(raw, now)
            dropped = len(raw) - len(rows)
            if len(rows) < 250:
                raise ValueError(f"only {len(rows)} completed rows returned")
            write(Path(args.out), rows, note)
            print(f"wrote {len(rows)} completed SPY sessions from {name} to {args.out}"
                  + (f" (dropped {dropped} unfinished)" if dropped else ""))
            missing, closed = calendar_mismatches(sorted({r[0] for r in rows}))
            if missing or closed:
                print(f"warning: {len(missing)} missing sessions and {len(closed)} rows on closed days "
                      "versus the NYSE calendar; the backtest will refuse this file until fixed "
                      "(or use --extra-closure for real unscheduled closures).", file=sys.stderr)
                return 1
            return 0
        except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            errors.append(f"{name}: {exc}")
    print("could not download SPY history (network blocked or source changed):", file=sys.stderr)
    for e in errors:
        print(f"  - {e}", file=sys.stderr)
    print("The bundled synthetic CSV still runs: python -m paperpilot", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
