"""Read-only Alpaca market-data client (bars) for the live intraday worker.

Keys are sent only as headers to the fixed data host, redirects are refused so
the headers can never be forwarded, and error messages never include keys or
the server's response body.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from paperpilot.alpaca import AlpacaError, Credentials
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
    def __init__(self, creds: Credentials, feed: str = "iex"):
        if feed not in FEEDS:
            raise AlpacaError(f"data feed must be one of {FEEDS}")
        self.feed = feed
        self._headers = {"APCA-API-KEY-ID": creds.key_id, "APCA-API-SECRET-KEY": creds.secret,
                         "Accept": "application/json", "User-Agent": "paperpilot/0.1"}
        self._opener = urllib.request.build_opener(_NoRedirects())

    def _get(self, query: dict) -> dict:
        req = urllib.request.Request(DATA_URL + "?" + urllib.parse.urlencode(query), headers=self._headers)
        try:
            with self._opener.open(req, timeout=TIMEOUT) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            raise AlpacaError(f"market data request failed: HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raise AlpacaError("market data request failed or returned invalid JSON") from None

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
