"""Bounded retries for Alpaca read calls, and proof that order sends are never retried.

Alpaca is always mocked: urlopen / the data client's opener are replaced, so no
network is touched and no real keys are used.
"""

from __future__ import annotations

import io
import json
import socket
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.message import Message

import pytest

from paperpilot import alpaca
from paperpilot.alpaca import (
    READ_ATTEMPTS, READ_RETRY_MAX_DELAY, AlpacaError, AlpacaPaperClient, Credentials, read_retry_delay,
)
from paperpilot.intraday import market_data
from paperpilot.intraday.market_data import AlpacaDataClient

FAKE_KEY = "PKTESTKEYID000000000"
FAKE_SECRET = "fake-secret-value-never-printed"
CREDS = Credentials(FAKE_KEY, FAKE_SECRET)


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def http_error(code: int, retry_after: str | None = None) -> urllib.error.HTTPError:
    hdrs = Message()
    if retry_after is not None:
        hdrs["Retry-After"] = retry_after
    return urllib.error.HTTPError("https://example.invalid", code, "err", hdrs, io.BytesIO(b"busy"))


def connection_refused() -> urllib.error.URLError:
    return urllib.error.URLError(ConnectionRefusedError("refused"))


def connect_timeout() -> urllib.error.URLError:
    return urllib.error.URLError(socket.timeout("timed out"))


class Script:
    """Plays a list of outcomes, one per call: an exception to raise, or a JSON body."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, str]] = []

    def __call__(self, req, timeout=None):
        self.calls.append((req.get_method(), req.full_url))
        if not self.outcomes:
            raise AssertionError("more calls than scripted")
        out = self.outcomes.pop(0)
        if isinstance(out, BaseException):
            raise out
        return _Resp(json.dumps(out).encode())

    # the market data client calls opener.open(req, timeout=...)
    open = __call__


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def client(sleeps):
    return AlpacaPaperClient(CREDS, sleep=sleeps.append)


def use(monkeypatch, script: Script) -> Script:
    monkeypatch.setattr(alpaca.urllib.request, "urlopen", script)
    return script


# --------------------------------------------------------------------------- reads are retried

READS = [
    ("get_account", ()),
    ("get_positions", ()),
    ("list_open_orders", ()),
    ("get_order_by_client_id", ("cid-1",)),
    ("get_order", ("oid-1",)),
    ("get_position", ("SPY",)),
    ("get_asset", ("SPY",)),
    ("get_calendar", ("2026-12-29", "2026-12-29")),
]


@pytest.mark.parametrize("name,args", READS)
@pytest.mark.parametrize("busy", [http_error(429), http_error(500), http_error(502), http_error(503),
                                  http_error(504), connection_refused()])
def test_every_read_call_is_retried_after_a_busy_reply(monkeypatch, client, sleeps, name, args, busy):
    script = use(monkeypatch, Script(busy, {"ok": True}))
    assert getattr(client, name)(*args) == {"ok": True}
    assert len(script.calls) == 2
    assert all(method == "GET" for method, _ in script.calls)
    assert len(sleeps) == 1 and 0 < sleeps[0] <= READ_RETRY_MAX_DELAY


def test_read_gives_up_after_the_bounded_number_of_tries(monkeypatch, client, sleeps):
    script = use(monkeypatch, Script(*[http_error(503) for _ in range(READ_ATTEMPTS)]))
    with pytest.raises(AlpacaError, match="HTTP 503"):
        client.get_account()
    assert len(script.calls) == READ_ATTEMPTS == 3
    assert len(sleeps) == READ_ATTEMPTS - 1
    assert sleeps[1] > sleeps[0]                      # backoff grows
    assert all(0 < s <= READ_RETRY_MAX_DELAY for s in sleeps)


def test_failed_connection_gives_up_with_the_usual_error(monkeypatch, client, sleeps):
    script = use(monkeypatch, Script(*[connection_refused() for _ in range(READ_ATTEMPTS)]))
    with pytest.raises(AlpacaError, match="GET /v2/positions failed"):
        client.get_positions()
    assert len(script.calls) == READ_ATTEMPTS


def test_retry_after_is_honoured_but_capped(monkeypatch, client, sleeps):
    use(monkeypatch, Script(http_error(429, "1"), http_error(429, "60"), {"ok": 1}))
    assert client.get_account() == {"ok": 1}
    assert sleeps == [1.0, READ_RETRY_MAX_DELAY]


@pytest.mark.parametrize("final", [http_error(400), http_error(401), http_error(403), http_error(422)])
def test_client_errors_on_reads_are_not_retried(monkeypatch, client, sleeps, final):
    script = use(monkeypatch, Script(final))
    with pytest.raises(AlpacaError):
        client.get_account()
    assert len(script.calls) == 1 and sleeps == []


def test_404_on_an_allowed_read_returns_none_without_retrying(monkeypatch, client, sleeps):
    script = use(monkeypatch, Script(http_error(404)))
    assert client.get_order("missing") is None
    assert len(script.calls) == 1 and sleeps == []


def test_timeouts_are_not_retried(monkeypatch, client, sleeps):
    script = use(monkeypatch, Script(connect_timeout()))
    with pytest.raises(AlpacaError):
        client.get_account()
    assert len(script.calls) == 1 and sleeps == []

    script = use(monkeypatch, Script(TimeoutError("read timed out")))
    with pytest.raises(TimeoutError):            # unchanged: a read timeout still surfaces as before
        client.get_account()
    assert len(script.calls) == 1 and sleeps == []


def test_retried_errors_never_include_the_keys(monkeypatch, client):
    use(monkeypatch, Script(*[http_error(503) for _ in range(READ_ATTEMPTS)]))
    with pytest.raises(AlpacaError) as info:
        client.get_account()
    assert FAKE_SECRET not in str(info.value) and FAKE_KEY not in str(info.value)


# --------------------------------------------------------------------------- order sends are never retried

ORDER = {"symbol": "SPY", "qty": "1", "side": "buy", "type": "market", "time_in_force": "day",
         "client_order_id": "paperpilot-test-entry"}
FAILURES = [http_error(429), http_error(500), http_error(502), http_error(503), http_error(504),
            connection_refused(), connect_timeout()]


@pytest.mark.parametrize("failure", FAILURES)
def test_submit_order_is_sent_exactly_once_whatever_the_failure(monkeypatch, client, sleeps, failure):
    script = use(monkeypatch, Script(failure, {"id": "would-be-a-duplicate"}))
    with pytest.raises(AlpacaError):
        client.submit_order(ORDER)
    assert script.calls == [("POST", alpaca.PAPER_BASE_URL + "/v2/orders")]
    assert sleeps == []
    assert len(script.outcomes) == 1                 # the second scripted reply was never asked for


@pytest.mark.parametrize("failure", FAILURES)
def test_cancel_order_is_sent_exactly_once_whatever_the_failure(monkeypatch, client, sleeps, failure):
    script = use(monkeypatch, Script(failure, None))
    with pytest.raises(AlpacaError):
        client.cancel_order("oid-1")
    assert script.calls == [("DELETE", alpaca.PAPER_BASE_URL + "/v2/orders/oid-1")]
    assert sleeps == []


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_no_non_read_method_is_ever_retried(monkeypatch, client, sleeps, method):
    script = use(monkeypatch, Script(http_error(503), {"ok": 1}))
    with pytest.raises(AlpacaError):
        client._request(method, "/v2/anything", body={} if method != "DELETE" else None)
    assert len(script.calls) == 1 and sleeps == []


def test_a_successful_submit_is_still_sent_once(monkeypatch, client, sleeps):
    script = use(monkeypatch, Script({"id": "o1", "status": "accepted"}))
    assert client.submit_order(ORDER)["id"] == "o1"
    assert [m for m, _ in script.calls] == ["POST"] and sleeps == []


# --------------------------------------------------------------------------- market data (bars) reads

START = datetime(2026, 12, 22, 14, 30, tzinfo=timezone.utc)
END = datetime(2026, 12, 22, 14, 32, tzinfo=timezone.utc)
PAGE = {"bars": {"SPY": [{"t": "2026-12-22T14:30:00Z", "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 10}]},
        "next_page_token": None}


def data_client(sleeps, script):
    c = AlpacaDataClient(CREDS, sleep=sleeps.append)
    c._opener = script
    return c


@pytest.mark.parametrize("busy", [http_error(429), http_error(503), connection_refused()])
def test_bars_are_retried_after_a_busy_reply(sleeps, busy):
    script = Script(busy, PAGE)
    out = data_client(sleeps, script).get_bars(["SPY"], "1Min", START, END)
    assert len(out["SPY"]) == 1
    assert len(script.calls) == 2 and len(sleeps) == 1


def test_bars_give_up_after_the_bounded_number_of_tries(sleeps):
    script = Script(*[http_error(502) for _ in range(READ_ATTEMPTS)])
    with pytest.raises(AlpacaError, match="HTTP 502") as info:
        data_client(sleeps, script).get_bars(["SPY"], "1Min", START, END)
    assert len(script.calls) == READ_ATTEMPTS and len(sleeps) == READ_ATTEMPTS - 1
    assert FAKE_SECRET not in str(info.value)


@pytest.mark.parametrize("final", [http_error(403), connect_timeout(), TimeoutError("slow"), ValueError("bad json")])
def test_bars_do_not_retry_client_errors_timeouts_or_bad_json(sleeps, final):
    script = Script(final)
    with pytest.raises(AlpacaError):
        data_client(sleeps, script).get_bars(["SPY"], "1Min", START, END)
    assert len(script.calls) == 1 and sleeps == []


def test_market_data_uses_the_same_limits_as_trading_reads():
    assert market_data.READ_ATTEMPTS is alpaca.READ_ATTEMPTS
    assert market_data.RETRYABLE_HTTP_STATUSES is alpaca.RETRYABLE_HTTP_STATUSES


# --------------------------------------------------------------------------- the delay itself

def test_read_retry_delay_is_bounded():
    for n in range(1, 10):
        assert 0 < read_retry_delay(n) <= READ_RETRY_MAX_DELAY
    assert read_retry_delay(1) < read_retry_delay(2) or read_retry_delay(2) == READ_RETRY_MAX_DELAY
    assert read_retry_delay(1, "0.25") == 0.25
    assert read_retry_delay(1, "999") == READ_RETRY_MAX_DELAY
    assert 0 < read_retry_delay(1, "Wed, 21 Oct 2026 07:28:00 GMT") <= READ_RETRY_MAX_DELAY  # date form ignored
    assert 0 < read_retry_delay(1, "-5") <= READ_RETRY_MAX_DELAY


def test_worst_case_wait_fits_well_inside_the_worker_budget():
    # The intraday worker Lambda has 55 s; all the waiting one read can add is small.
    assert READ_RETRY_MAX_DELAY * (READ_ATTEMPTS - 1) <= 5
