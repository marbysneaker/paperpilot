"""Minimal Alpaca **paper** trading client (stdlib only).

Paper only, enforced here: the client accepts exactly one base URL,
``PAPER_BASE_URL``, and refuses to construct otherwise. There is no live
endpoint anywhere in this project. Keys are never printed, logged or included
in exception messages.

Read calls (HTTP GET) are retried a bounded number of times when Alpaca is busy
(HTTP 429 or 5xx) or the connection is refused or reset before any reply.
Anything that can change the account (order submits, cancels: every non-GET
method) is sent exactly once and never retried, so a slow or lost reply can
never place or cancel an order twice.

Retries are bounded by time as well as count. Every retry spends from a
``ReadRetryBudget`` (``READ_RETRY_BUDGET`` seconds, shared by every client that
is given the same budget, as the intraday worker does for one invocation). A
retry is made only if its wait plus a minimum attempt fits in what is left, and
its timeout is cut to what is left. A budget can also be tied to the time a
Lambda invocation has left (``time_left`` minus a ``reserve`` for state writes
and alerts), so no retry starts that the invocation cannot afford. Timeouts,
TLS errors, 4xx replies, and a Retry-After that is not a number of seconds up
to ``READ_RETRY_MAX_DELAY`` are never retried.

The limit is on retries, not on the first try of each read, which keeps its
full ``TIMEOUT`` as before. Socket timeouts bound each blocking network step,
not the wall-clock length of a reply, so a reply that trickles in slowly can
overrun a retry's timeout; the budget is then charged what it really took.
"""

from __future__ import annotations

import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

PAPER_BASE_URL = "https://paper-api.alpaca.markets"
KEY_ID_VAR = "APCA_API_KEY_ID"
SECRET_VAR = "APCA_API_SECRET_KEY"
BASE_URL_VAR = "APCA_API_BASE_URL"
TIMEOUT = 30

# Bounded retries for read calls only (see the module docstring).
READ_ATTEMPTS = 3                      # the first try plus at most two retries
READ_RETRY_BASE_DELAY = 0.5            # seconds before the first retry, doubled after
READ_RETRY_MAX_DELAY = 2.0             # longest single wait; a longer Retry-After is not retried
READ_RETRY_BUDGET = 8.0                # seconds all retries together may add to one run
READ_RETRY_MIN_TIMEOUT = 2.0           # a retry needs at least this long, or it is not made
RETRYABLE_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})
READ_METHODS = frozenset({"GET"})


class PaperOnlyError(RuntimeError):
    """Raised when anything other than Alpaca's paper endpoint/account is configured."""


class AlpacaError(RuntimeError):
    pass


def read_retry_delay(retry_number: int, retry_after: str | None = None) -> float | None:
    """Seconds to wait before read retry ``retry_number`` (1, 2, ...), or None for "don't retry".

    When Alpaca sends Retry-After, it is honoured as asked if it is a number of
    seconds from 0 to ``READ_RETRY_MAX_DELAY``. Anything else (longer, negative,
    an HTTP date, unreadable) means the read is not retried at all (None), so we
    never come back earlier than asked. Without Retry-After: exponential backoff
    with a little jitter, capped at ``READ_RETRY_MAX_DELAY``.
    """
    if retry_after is not None:
        try:
            wanted = float(str(retry_after).strip())
        except ValueError:
            return None
        if not 0 <= wanted <= READ_RETRY_MAX_DELAY:   # also rejects nan
            return None
        return wanted
    delay = READ_RETRY_BASE_DELAY * (2 ** (retry_number - 1))
    delay *= 1 + random.uniform(0, 0.25)
    return min(delay, READ_RETRY_MAX_DELAY)


def is_retryable_connection_error(exc: urllib.error.URLError) -> bool:
    """Refused, reset or aborted before a reply. Not a timeout, TLS or DNS error."""
    return isinstance(getattr(exc, "reason", None), ConnectionError)


class ReadRetryBudget:
    """Wall-clock seconds that read retries may still add. Share one per run.

    ``time_left`` (optional) returns the seconds the whole run has left, such as
    a Lambda context's remaining time; retries then also never use the last
    ``reserve`` seconds of it.
    """

    def __init__(self, seconds: float = READ_RETRY_BUDGET, *,
                 clock: Callable[[], float] = time.monotonic,
                 time_left: Callable[[], float] | None = None, reserve: float = 0.0):
        self._left = float(seconds)
        self._clock = clock
        self._time_left = time_left
        self._reserve = float(reserve)

    @property
    def left(self) -> float:
        left = self._left
        if self._time_left is not None:
            try:
                run_left = float(self._time_left()) - self._reserve
            except Exception:  # noqa: BLE001 - can't tell how long is left: retry nothing
                run_left = 0.0
            left = min(left, run_left)
        return max(left, 0.0)

    def now(self) -> float:
        return self._clock()

    def spend(self, seconds: float) -> None:
        self._left -= max(seconds, 0.0)


class RetryableRead(Exception):
    """One read attempt failed in a way worth retrying. ``error`` is what to raise if not."""

    def __init__(self, error: Exception, retry_after: str | None = None):
        super().__init__(str(error))
        self.error = error
        self.retry_after = retry_after


def call_read_with_retries(once: Callable[[float], Any], *, timeout: float,
                           budget: ReadRetryBudget, sleep: Callable[[float], None]) -> Any:
    """Run ``once(timeout)``; on ``RetryableRead`` retry within the attempt count and the budget.

    For reads only. The first try always runs with the full ``timeout``, as
    before retries existed, and is not charged to the budget. A retry runs only
    if its wait plus ``READ_RETRY_MIN_TIMEOUT`` fits in what the budget has left;
    its timeout is cut to what is left after the wait; the wait and the retry's
    own time are both charged. When the read gives up, the last attempt's own
    error is raised.
    """
    attempt_timeout = timeout
    for attempt in range(1, READ_ATTEMPTS + 1):
        started = budget.now()
        try:
            return once(attempt_timeout)
        except RetryableRead as failed:
            error, retry_after = failed.error, failed.retry_after
        finally:
            if attempt > 1:
                budget.spend(budget.now() - started)
        if attempt == READ_ATTEMPTS:
            raise error
        delay = read_retry_delay(attempt, retry_after)
        if delay is None or delay + READ_RETRY_MIN_TIMEOUT > budget.left:
            raise error
        started = budget.now()
        try:
            sleep(delay)
        finally:
            budget.spend(budget.now() - started)
        if budget.left < READ_RETRY_MIN_TIMEOUT:
            raise error
        attempt_timeout = min(timeout, budget.left)
    raise AssertionError("unreachable")  # pragma: no cover


def normalize_base_url(url: str) -> str:
    u = url.strip().rstrip("/")
    if u.endswith("/v2"):
        u = u[: -len("/v2")]
    return u


def require_paper_url(url: str | None) -> str:
    """Return the paper base URL; refuse any other configured value."""
    if url is None or url.strip() == "":
        return PAPER_BASE_URL
    if normalize_base_url(url) != PAPER_BASE_URL:
        raise PaperOnlyError(
            f"refusing to start: {BASE_URL_VAR} must be {PAPER_BASE_URL} (paper trading only); "
            "live trading is not supported by paperpilot"
        )
    return PAPER_BASE_URL


def load_dotenv(path: str | Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE .env file (no interpolation). Missing file -> {}."""
    p = Path(path)
    if not p.is_file():
        return {}
    out: dict[str, str] = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key.strip()] = value
    return out


@dataclass(frozen=True)
class Credentials:
    key_id: str
    secret: str
    base_url: str = PAPER_BASE_URL

    def __repr__(self) -> str:  # never expose keys, even in tracebacks
        return f"Credentials(key_id='***', secret='***', base_url={self.base_url!r})"

    __str__ = __repr__


def credentials_from_env(env: dict[str, str] | None = None, dotenv_path: str | Path = ".env") -> Credentials:
    """Read keys from the environment, falling back to a local .env file.

    Real environment variables take precedence over .env values.
    """
    merged = dict(load_dotenv(dotenv_path))
    merged.update(os.environ if env is None else env)
    base = require_paper_url(merged.get(BASE_URL_VAR))
    key, secret = merged.get(KEY_ID_VAR, ""), merged.get(SECRET_VAR, "")
    if not key or not secret:
        raise AlpacaError(f"missing {KEY_ID_VAR} / {SECRET_VAR} (set them in the environment or .env)")
    return Credentials(key_id=key, secret=secret, base_url=base)


class AlpacaPaperClient:
    """Tiny REST client for the endpoints paperpilot needs."""

    def __init__(self, creds: Credentials, *, sleep: Callable[[float], None] = time.sleep,
                 retry_budget: ReadRetryBudget | None = None):
        self._base = require_paper_url(creds.base_url)
        self._sleep = sleep
        self._retry_budget = retry_budget if retry_budget is not None else ReadRetryBudget()
        self._headers = {
            "APCA-API-KEY-ID": creds.key_id,
            "APCA-API-SECRET-KEY": creds.secret,
            "Accept": "application/json",
            "User-Agent": "paperpilot/0.1",
        }

    @property
    def base_url(self) -> str:
        return self._base

    def _request(self, method: str, path: str, body: dict | None = None,
                 query: dict | None = None, allow_404: bool = False) -> Any:
        url = self._base + path + (("?" + urllib.parse.urlencode(query)) if query else "")
        data = json.dumps(body).encode() if body is not None else None
        headers = dict(self._headers)
        if data is not None:
            headers["Content-Type"] = "application/json"

        def once(timeout: float) -> Any:
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read()
            except urllib.error.HTTPError as exc:
                if allow_404 and exc.code == 404:
                    return None
                detail = exc.read()[:300].decode("utf-8", "replace")
                error = AlpacaError(f"{method} {path} failed: HTTP {exc.code}: {detail}")
                if exc.code in RETRYABLE_HTTP_STATUSES:
                    retry_after = exc.headers.get("Retry-After") if exc.headers is not None else None
                    raise RetryableRead(error, retry_after) from None
                raise error from None
            except urllib.error.URLError as exc:
                error = AlpacaError(f"{method} {path} failed: {exc.reason}")
                if is_retryable_connection_error(exc):
                    raise RetryableRead(error) from None
                raise error from None
            return json.loads(raw) if raw else None

        if method not in READ_METHODS:
            # Order submits, cancels and anything else that writes: exactly one try, never retried.
            try:
                return once(TIMEOUT)
            except RetryableRead as failed:
                raise failed.error from None
        return call_read_with_retries(once, timeout=TIMEOUT, budget=self._retry_budget, sleep=self._sleep)

    def get_account(self) -> dict:
        return self._request("GET", "/v2/account")

    def get_positions(self) -> list[dict]:
        return self._request("GET", "/v2/positions")

    def list_open_orders(self) -> list[dict]:
        return self._request("GET", "/v2/orders", query={"status": "open", "limit": 500})

    def get_order_by_client_id(self, client_order_id: str) -> dict | None:
        return self._request("GET", "/v2/orders:by_client_order_id",
                             query={"client_order_id": client_order_id}, allow_404=True)

    def submit_order(self, order: dict) -> dict:
        return self._request("POST", "/v2/orders", body=order)

    def get_order(self, order_id: str) -> dict | None:
        return self._request("GET", f"/v2/orders/{urllib.parse.quote(order_id)}", allow_404=True)

    def cancel_order(self, order_id: str) -> None:
        self._request("DELETE", f"/v2/orders/{urllib.parse.quote(order_id)}", allow_404=True)

    def get_position(self, symbol: str) -> dict | None:
        return self._request("GET", f"/v2/positions/{urllib.parse.quote(symbol)}", allow_404=True)

    def get_asset(self, symbol: str) -> dict | None:
        return self._request("GET", f"/v2/assets/{urllib.parse.quote(symbol)}", allow_404=True)

    def get_calendar(self, start: str, end: str) -> list[dict]:
        return self._request("GET", "/v2/calendar", query={"start": start, "end": end})
