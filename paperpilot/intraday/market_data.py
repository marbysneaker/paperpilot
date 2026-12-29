"""Read-only Alpaca market-data client (bars) for the live intraday worker.

Keys are sent only as headers to the fixed data host, redirects are refused so
the headers can never be forwarded, and error messages never include keys or
the server's response body.

Every call here is a read, so a busy reply (HTTP 429 or 5xx) or a refused or
reset connection is retried with the same rules and limits as the trading
client's reads (``paperpilot.alpaca``). Each page of a paginated request is one
read, and all of them spend from the same retry budget, which the worker shares
with its trading client. Timeouts, TLS errors and bad JSON are not retried.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Callable

from paperpilot.alpaca import (
    RETRYABLE_HTTP_STATUSES, AlpacaError, Credentials, ReadRetryBudget, RetryableRead, call_read_with_retries,
    is_retryable_connection_error,
)
from paperpilot.intraday.bars import MinuteBar, NEW_YORK

DATA_URL = "https://data.alpaca.markets/v2/stocks/bars"
FEEDS = ("iex", "sip")
TIMEOUT = 15


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class AlpacaDataClient:
    def __init__(self, creds: Credentials, feed: str = "iex", *,
                 sleep: Callable[[float], None] = time.sleep, retry_budget: ReadRetryBudget | None = None):
        if feed not in FEEDS:
            raise AlpacaError(f"data feed must be one of {FEEDS}")
        self.feed = feed
        self._headers = {"APCA-API-KEY-ID": creds.key_id, "APCA-API-SECRET-KEY": creds.secret,
                         "Accept": "application/json", "User-Agent": "paperpilot/0.1"}
        self._opener = urllib.request.build_opener(_NoRedirects())
        self._sleep = sleep
        self._retry_budget = retry_budget if retry_budget is not None else ReadRetryBudget()

    def _get(self, query: dict) -> dict:
        url = DATA_URL + "?" + urllib.parse.urlencode(query)

        def once(timeout: float) -> dict:
            req = urllib.request.Request(url, headers=self._headers)
            try:
                with self._opener.open(req, timeout=timeout) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as exc:
                error = AlpacaError(f"market data request failed: HTTP {exc.code}")
                if exc.code in RETRYABLE_HTTP_STATUSES:
                    retry_after = exc.headers.get("Retry-After") if exc.headers is not None else None
                    raise RetryableRead(error, retry_after) from None
                raise error from None
            except urllib.error.URLError as exc:
                error = AlpacaError("market data request failed or returned invalid JSON")
                if is_retryable_connection_error(exc):
                    raise RetryableRead(error) from None
                raise error from None
            except (TimeoutError, OSError, ValueError):
                raise AlpacaError("market data request failed or returned invalid JSON") from None

        return call_read_with_retries(once, timeout=TIMEOUT, budget=self._retry_budget, sleep=self._sleep)

    def get_bars(self, symbols: list[str], timeframe: str, start: datetime, end: datetime) -> dict[str, list[MinuteBar]]:
        """Bars with start time in [start, end), per symbol, in time order (New York timestamps)."""
        query = {"symbols": ",".join(symbols), "timeframe": timeframe, "start": _iso(start), "end": _iso(end),
                 "adjustment": "split", "feed": self.feed, "limit": 10000, "sort": "asc"}
        out: dict[str, list[MinuteBar]] = {s: [] for s in symbols}
        seen = set()
        while True:
            data = self._get(query)
            for sym, bars in (data.get("bars") or {}).items():
                for b in bars:
                    ts = datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(NEW_YORK)
                    if ts >= end:
                        continue
                    out.setdefault(sym, []).append(
                        MinuteBar(ts, float(b["o"]), float(b["h"]), float(b["l"]), float(b["c"]), float(b["v"])))
            token = data.get("next_page_token")
            if not token:
                break
            if token in seen:
                raise AlpacaError("market data pagination repeated a page token")
            seen.add(token)
            query["page_token"] = token
        for sym in out:
            out[sym].sort(key=lambda x: x.ts)
        return out
