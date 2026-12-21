"""Minimal Alpaca **paper** trading client (stdlib only).

Paper only, enforced here: the client accepts exactly one base URL,
``PAPER_BASE_URL``, and refuses to construct otherwise. There is no live
endpoint anywhere in this project. Keys are never printed, logged or included
in exception messages.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PAPER_BASE_URL = "https://paper-api.alpaca.markets"
KEY_ID_VAR = "APCA_API_KEY_ID"
SECRET_VAR = "APCA_API_SECRET_KEY"
BASE_URL_VAR = "APCA_API_BASE_URL"
TIMEOUT = 30


class PaperOnlyError(RuntimeError):
    """Raised when anything other than Alpaca's paper endpoint/account is configured."""


class AlpacaError(RuntimeError):
    pass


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

    def __init__(self, creds: Credentials):
        self._base = require_paper_url(creds.base_url)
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
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            if allow_404 and exc.code == 404:
                return None
            detail = exc.read()[:300].decode("utf-8", "replace")
            raise AlpacaError(f"{method} {path} failed: HTTP {exc.code}: {detail}") from None
        except urllib.error.URLError as exc:
            raise AlpacaError(f"{method} {path} failed: {exc.reason}") from None
        return json.loads(raw) if raw else None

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
