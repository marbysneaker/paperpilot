"""Download historical Alpaca equity minute bars (read-only).

Run from the repository root:
    python -m scripts.download_minute_bars --symbols SPY,AAPL --start 2025-01-02 --end 2025-01-31
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

# Also support the direct script invocation documented by the intraday CLI.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paperpilot.alpaca import AlpacaError, PaperOnlyError, credentials_from_env, require_paper_url

UTC = timezone.utc
DATA_URL = "https://data.alpaca.markets/v2/stocks/bars"
HEADER = ("Timestamp", "Open", "High", "Low", "Close", "Volume")
SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,14}")


class DownloadError(RuntimeError):
    pass


class NoRedirects(HTTPRedirectHandler):
    # Never forward Alpaca credential headers to a redirect destination.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def get_json(url, query, creds):
    req = Request(f"{url}?{urlencode(query)}", headers={
        "APCA-API-KEY-ID": creds.key_id,
        "APCA-API-SECRET-KEY": creds.secret,
        "Accept": "application/json",
    }, method="GET")
    try:
        with build_opener(NoRedirects()).open(req, timeout=30) as response:
            return json.load(response)
    except HTTPError as exc:
        raise DownloadError(f"Alpaca request failed (HTTP {exc.code}); check data access or retry later") from None
    except (URLError, TimeoutError, OSError, ValueError):
        raise DownloadError("Alpaca request failed or returned invalid JSON") from None


def completed_sessions(creds, start, end, now, request=get_json):
    tz = ZoneInfo("America/New_York")
    url = require_paper_url(creds.base_url) + "/v2/calendar"
    rows = request(url, {"start": start.isoformat(), "end": end.isoformat()}, creds)
    sessions = {}
    for row in rows:
        d = date.fromisoformat(row["date"])
        opened = datetime.combine(d, time.fromisoformat(row["open"]), tz).astimezone(UTC)
        closed = datetime.combine(d, time.fromisoformat(row["close"]), tz).astimezone(UTC)
        if not (start <= d <= end and opened < closed) or d in sessions:
            raise DownloadError("invalid Alpaca calendar response")
        if closed <= now:
            sessions[d] = (opened, closed)
    if not sessions:
        raise DownloadError("no completed regular sessions in this date range")
    return sessions


def iso(t):
    return t.isoformat(timespec="seconds").replace("+00:00", "Z")


def download_symbol(creds, symbol, sessions, feed, path, request=get_json, *, strict=False, adjustment="split"):
    if not SYMBOL.fullmatch(symbol) or feed not in {"sip", "iex"} or adjustment not in {"split", "all"}:
        raise DownloadError("invalid symbol, feed or adjustment")
    tz = ZoneInfo("America/New_York")
    start = min(s[0] for s in sessions.values())
    end = max(s[1] for s in sessions.values()) - timedelta(minutes=1)
    query = {"symbols": symbol, "timeframe": "1Min", "adjustment": adjustment,
             "feed": feed, "start": iso(start), "end": iso(end), "limit": 10000, "sort": "asc"}
    counts = dict.fromkeys(sessions, 0)
    seen_tokens = set()
    last = None
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", newline="", delete=False) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(f"# REAL minute bars. Source: Alpaca market data (feed={feed}, adjustment={adjustment}) symbol={symbol}\n")
            writer = csv.writer(tmp)
            writer.writerow(HEADER)
            while True:
                response = request(DATA_URL, query.copy(), creds)
                bars = (response.get("bars") or {}).get(symbol, [])
                for bar in bars:
                    parsed = datetime.fromisoformat(bar["t"].replace("Z", "+00:00"))
                    if parsed.utcoffset() is None or parsed.second or parsed.microsecond:
                        raise DownloadError(f"{symbol}: invalid minute timestamp")
                    t = parsed.astimezone(UTC)
                    d = t.astimezone(tz).date()
                    bounds = sessions.get(d)
                    if bounds is None or not bounds[0] <= t < bounds[1]:
                        continue
                    if last is not None and t <= last:
                        raise DownloadError(f"{symbol}: duplicate or unordered regular-session bar")
                    op, hi, lo, close = (float(bar[k]) for k in ("o", "h", "l", "c"))
                    vol = bar["v"]
                    if not (all(map(math.isfinite, (op, hi, lo, close))) and
                            0 < lo <= min(op, close) <= max(op, close) <= hi and
                            isinstance(vol, int) and not isinstance(vol, bool) and vol >= 0):
                        raise DownloadError(f"{symbol}: invalid OHLCV")
                    counts[d] += 1
                    last = t
                    writer.writerow((iso(t), op, hi, lo, close, vol))
                token = response.get("next_page_token")
                if not token:
                    break
                if not isinstance(token, str) or token in seen_tokens:
                    raise DownloadError(f"{symbol}: invalid or repeated pagination token")
                seen_tokens.add(token)
                query["page_token"] = token
            total = sum(counts.values())
            if total == 0:
                raise DownloadError(f"{symbol}: no regular-session bars returned")
            missing = {d: (c - o) // timedelta(minutes=1) - counts[d]
                       for d, (o, c) in sessions.items() if counts[d] != (c - o) // timedelta(minutes=1)}
            if missing:
                message = (f"{symbol}: {sum(missing.values())} missing minute bar(s) across "
                           f"{len(missing)} session(s); first {min(missing)}")
                if strict:
                    raise DownloadError(message)
                print(f"Warning: {message}. Preserving available bars without filling gaps.",
                      file=sys.stderr)
        tmp_path.replace(path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return total


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--symbols", default="SPY", help="comma-separated symbols")
    p.add_argument("--start", required=True, type=date.fromisoformat)
    p.add_argument("--end", type=date.fromisoformat,
                   help="inclusive end date (default: today in New York; incomplete sessions excluded)")
    p.add_argument("--strict", action="store_true", help="reject any missing regular-session minute")
    p.add_argument("--feed", choices=("sip", "iex"), default="sip")
    p.add_argument("--adjustment", choices=("split", "all"), default="split",
                   help="price adjustment: split (default) or all (splits and dividends)")
    p.add_argument("--dotenv", type=Path, default=Path(".env"))
    p.add_argument("--out-dir", type=Path, default=Path("data/minute"))
    args = p.parse_args(argv)
    symbols = sorted(set(s.strip().upper() for s in args.symbols.split(",")))
    end = args.end or datetime.now(ZoneInfo("America/New_York")).date()
    if args.start > end or not all(SYMBOL.fullmatch(s) for s in symbols):
        p.error("invalid date range or symbols")
    try:
        creds = credentials_from_env(dotenv_path=args.dotenv)
        sessions = completed_sessions(creds, args.start, end, datetime.now(UTC))
        for symbol in symbols:
            path = args.out_dir / f"{symbol}.csv"
            count = download_symbol(creds, symbol, sessions, args.feed, path, strict=args.strict,
                                    adjustment=args.adjustment)
            print(f"{symbol}: {count} minute bars across {len(sessions)} sessions -> {path}")
    except (DownloadError, AlpacaError, PaperOnlyError) as exc:
        print(f"Download failed: {exc}", file=sys.stderr)
        return 1
    except (KeyError, TypeError, ValueError, AttributeError, OSError):
        print("Download failed: malformed data or local file error", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
