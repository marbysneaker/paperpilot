"""Bounded retries for Alpaca read calls, and proof that order sends are never retried.

Alpaca is always mocked: urlopen / the data client's opener are replaced, so no
network is touched and no real keys are used.
"""

from __future__ import annotations

import io
import json
import socket
import ssl
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.message import Message

import pytest

from paperpilot import alpaca
from paperpilot.alpaca import (
    READ_ATTEMPTS, READ_RETRY_BUDGET, READ_RETRY_MAX_DELAY, READ_RETRY_MIN_TIMEOUT, TIMEOUT, AlpacaError,
    AlpacaPaperClient, Credentials, ReadRetryBudget, read_retry_delay,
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


class Clock:
    """Fake monotonic clock. Sleeping and slow attempts move it forward."""

    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Script:
    """Plays a list of outcomes, one per call: an exception to raise, or a JSON body.

    ``took`` is how many fake seconds each attempt takes before its outcome
    (a number for all, or a list per attempt). Each call's timeout is recorded.
    """

    def __init__(self, *outcomes, clock: Clock | None = None, took=0.0):
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, str]] = []
        self.timeouts: list[float] = []
        self.clock = clock
        self.took = took

    def __call__(self, req, timeout=None):
        self.calls.append((req.get_method(), req.full_url))
        self.timeouts.append(timeout)
        if self.clock is not None:
            took = self.took[len(self.calls) - 1] if isinstance(self.took, list) else self.took
            self.clock.t += min(took, timeout)
            if took > timeout:
                raise urllib.error.URLError(socket.timeout("timed out"))
        if not self.outcomes:
            raise AssertionError("more calls than scripted")
        out = self.outcomes.pop(0)
        if isinstance(out, BaseException):
            raise out
        return _Resp(json.dumps(out).encode())

    # the market data client calls opener.open(req, timeout=...)
    open = __call__


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def sleeps(clock):
    class Sleeps(list):
        def __call__(self, seconds):
            self.append(seconds)
            clock.t += seconds
    return Sleeps()


@pytest.fixture
def budget(clock):
    return ReadRetryBudget(clock=clock)


@pytest.fixture
def client(sleeps, budget):
    return AlpacaPaperClient(CREDS, sleep=sleeps, retry_budget=budget)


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


def test_retry_after_is_honoured_when_it_fits(monkeypatch, client, sleeps):
    use(monkeypatch, Script(http_error(429, "1"), http_error(429, "0.25"), {"ok": 1}))
    assert client.get_account() == {"ok": 1}
    assert sleeps == [1.0, 0.25]


@pytest.mark.parametrize("asked", ["2.5", "60", "3600"])
def test_a_long_retry_after_is_not_retried_early(monkeypatch, client, sleeps, asked):
    script = use(monkeypatch, Script(http_error(429, asked), {"ok": 1}))
    with pytest.raises(AlpacaError, match="HTTP 429"):
        client.get_account()
    assert len(script.calls) == 1 and sleeps == []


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


@pytest.mark.parametrize("reason", [
    ssl.SSLCertVerificationError(1, "certificate verify failed"),
    ssl.SSLError(1, "handshake failure"),
    socket.gaierror(-2, "Name or service not known"),
    OSError("something else"),
])
def test_tls_dns_and_other_connection_errors_are_not_retried(monkeypatch, client, sleeps, reason):
    script = use(monkeypatch, Script(urllib.error.URLError(reason), {"ok": 1}))
    with pytest.raises(AlpacaError):
        client.get_account()
    assert len(script.calls) == 1 and sleeps == []


@pytest.mark.parametrize("reason", [ConnectionRefusedError("refused"), ConnectionResetError("reset"),
                                    ConnectionAbortedError("aborted")])
def test_refused_reset_or_aborted_connections_are_retried(monkeypatch, client, sleeps, reason):
    script = use(monkeypatch, Script(urllib.error.URLError(reason), {"ok": 1}))
    assert client.get_account() == {"ok": 1}
    assert len(script.calls) == 2


def test_retried_errors_never_include_the_keys(monkeypatch, client):
    use(monkeypatch, Script(*[http_error(503) for _ in range(READ_ATTEMPTS)]))
    with pytest.raises(AlpacaError) as info:
        client.get_account()
    assert FAKE_SECRET not in str(info.value) and FAKE_KEY not in str(info.value)


# --------------------------------------------------------------------------- time budget (Dot's review)

def test_slow_busy_replies_are_not_retried_past_the_budget(monkeypatch, clock, sleeps, budget):
    # Dot's case: 503s that arrive after 29 s each. The first try keeps its full timeout, as before;
    # the retry gets only what the budget has left, so the read can never reach the worker's 55 s.
    client = AlpacaPaperClient(CREDS, sleep=sleeps, retry_budget=budget)
    script = use(monkeypatch, Script(http_error(503), http_error(503), http_error(503), clock=clock, took=29.0))
    start = clock.t
    with pytest.raises(AlpacaError):
        client.get_account()
    assert script.timeouts[0] == TIMEOUT
    assert all(t <= READ_RETRY_BUDGET for t in script.timeouts[1:])
    assert clock.t - start <= TIMEOUT + READ_RETRY_BUDGET + 1e-9   # 38 s at most, not 58+
    assert budget.left == 0


def test_retries_add_at_most_the_budget_to_a_whole_run(monkeypatch, clock, sleeps, budget):
    # Many reads in one invocation, every one busy and slow: all retries together add <= the budget.
    client = AlpacaPaperClient(CREDS, sleep=sleeps, retry_budget=budget)
    n = 10
    script = use(monkeypatch, Script(*[http_error(503) for _ in range(n * READ_ATTEMPTS)], clock=clock, took=3.0))
    start = clock.t
    for _ in range(n):
        with pytest.raises(AlpacaError):
            client.get_positions()
    first_tries = n * 3.0
    assert clock.t - start <= first_tries + READ_RETRY_BUDGET + 1e-9
    # once the budget is spent, reads fail after one try, exactly as they did before retries
    assert len(script.calls) < n * READ_ATTEMPTS


def test_a_retry_is_skipped_when_the_budget_cannot_fit_it(monkeypatch, clock, sleeps):
    tight = ReadRetryBudget(READ_RETRY_MIN_TIMEOUT, clock=clock)   # no room for any wait + attempt
    client = AlpacaPaperClient(CREDS, sleep=sleeps, retry_budget=tight)
    script = use(monkeypatch, Script(http_error(503), {"ok": 1}, clock=clock))
    with pytest.raises(AlpacaError):
        client.get_account()
    assert len(script.calls) == 1 and sleeps == []


def test_a_retry_near_the_deadline_gets_a_shortened_timeout(monkeypatch, clock, sleeps):
    budget = ReadRetryBudget(4.0, clock=clock)
    client = AlpacaPaperClient(CREDS, sleep=sleeps, retry_budget=budget)
    script = use(monkeypatch, Script(http_error(503), {"ok": 1}, clock=clock, took=[1.0, 0.5]))
    assert client.get_account() == {"ok": 1}
    assert script.timeouts[0] == TIMEOUT
    assert script.timeouts[1] == pytest.approx(4.0 - sleeps[0])
    assert budget.left == pytest.approx(4.0 - sleeps[0] - 0.5)


def test_a_slow_retry_times_out_inside_the_budget_and_is_not_retried_again(monkeypatch, clock, sleeps):
    budget = ReadRetryBudget(5.0, clock=clock)
    client = AlpacaPaperClient(CREDS, sleep=sleeps, retry_budget=budget)
    script = use(monkeypatch, Script(http_error(503), {"ok": 1}, clock=clock, took=[0.1, 60.0]))
    start = clock.t
    with pytest.raises(AlpacaError, match="timed out"):
        client.get_account()
    assert len(script.calls) == 2
    assert clock.t - start <= 0.1 + 5.0 + 1e-9


def test_trading_and_market_data_clients_share_one_budget(monkeypatch, clock, sleeps):
    budget = ReadRetryBudget(clock=clock)
    trading = AlpacaPaperClient(CREDS, sleep=sleeps, retry_budget=budget)
    use(monkeypatch, Script(*[http_error(503) for _ in range(READ_ATTEMPTS)], clock=clock, took=2.0))
    with pytest.raises(AlpacaError):
        trading.get_account()
    spent = READ_RETRY_BUDGET - budget.left
    assert spent > 0
    data = AlpacaDataClient(CREDS, sleep=sleeps, retry_budget=budget)
    data._opener = Script(*[http_error(503) for _ in range(READ_ATTEMPTS)], clock=clock, took=2.0)
    start = clock.t
    with pytest.raises(AlpacaError):
        data.get_bars(["SPY"], "1Min", START, END)
    assert clock.t - start <= 2.0 + (READ_RETRY_BUDGET - spent) + 1e-9


class LambdaContext:
    """Fake Lambda context whose remaining time follows the fake clock."""

    def __init__(self, clock: Clock, total_seconds: float):
        self.clock, self.end = clock, clock.t + total_seconds

    def get_remaining_time_in_millis(self):
        return int(max(self.end - self.clock.t, 0) * 1000)


def test_no_retry_starts_near_the_end_of_the_invocation(monkeypatch, clock, sleeps):
    # Dot's case: earlier first tries have already used 49 of the worker's 55 s.
    from paperpilot.intraday.aws_worker import RETRY_RESERVE_SECONDS, remaining_seconds
    ctx = LambdaContext(clock, 55.0)
    clock.t += 49.0
    budget = ReadRetryBudget(clock=clock, time_left=remaining_seconds(ctx), reserve=RETRY_RESERVE_SECONDS)
    assert budget.left == 0
    client = AlpacaPaperClient(CREDS, sleep=sleeps, retry_budget=budget)
    script = use(monkeypatch, Script(http_error(503), {"ok": 1}, clock=clock, took=0.2))
    with pytest.raises(AlpacaError, match="HTTP 503"):
        client.get_account()
    assert len(script.calls) == 1 and sleeps == []
    assert ctx.get_remaining_time_in_millis() / 1000 == pytest.approx(5.8, abs=0.01)  # only the first try ran


def test_a_retry_is_cut_to_the_invocation_time_left_minus_reserve(monkeypatch, clock, sleeps):
    ctx = LambdaContext(clock, 55.0)
    clock.t += 36.0                                            # 19 s left, 15 s reserve -> 4 s for retries
    budget = ReadRetryBudget(clock=clock, time_left=lambda: ctx.get_remaining_time_in_millis() / 1000, reserve=15.0)
    client = AlpacaPaperClient(CREDS, sleep=sleeps, retry_budget=budget)
    script = use(monkeypatch, Script(http_error(503), {"ok": 1}, clock=clock, took=[0.5, 60.0]))
    with pytest.raises(AlpacaError, match="timed out"):
        client.get_account()
    assert len(script.calls) == 2
    assert script.timeouts[1] <= 4.0 - 0.5 - sleeps[0] + 1e-9
    assert ctx.get_remaining_time_in_millis() / 1000 >= 15.0 - 1e-3                   # the reserve is kept


def test_an_unreadable_time_left_means_no_retries(monkeypatch, clock, sleeps):
    def broken():
        raise RuntimeError("no context")
    budget = ReadRetryBudget(clock=clock, time_left=broken, reserve=15.0)
    client = AlpacaPaperClient(CREDS, sleep=sleeps, retry_budget=budget)
    script = use(monkeypatch, Script(http_error(503), {"ok": 1}))
    with pytest.raises(AlpacaError):
        client.get_account()
    assert len(script.calls) == 1


def test_the_worker_ties_the_budget_to_the_lambda_context():
    from paperpilot.intraday import aws_worker
    clock = Clock()
    ctx = LambdaContext(clock, 55.0)
    assert aws_worker.remaining_seconds(None) is None
    assert aws_worker.remaining_seconds(ctx)() == pytest.approx(55.0)
    import inspect
    assert "build_deps(env, aws, context=context)" in inspect.getsource(aws_worker.handler)
    assert "time_left=remaining_seconds(context)" in inspect.getsource(aws_worker.build_deps)


def test_the_worker_gives_both_clients_one_budget():
    import inspect
    from paperpilot.intraday import aws_worker
    src = inspect.getsource(aws_worker.build_deps)
    assert "AlpacaPaperClient(creds, retry_budget=retry_budget)" in src
    assert "retry_budget=retry_budget)" in src.split("AlpacaDataClient(")[1].split("\n")[0]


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


def data_client(sleeps, script, budget=None):
    c = AlpacaDataClient(CREDS, sleep=sleeps, retry_budget=budget)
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


def test_market_data_uses_the_same_rules_as_trading_reads():
    assert market_data.RETRYABLE_HTTP_STATUSES is alpaca.RETRYABLE_HTTP_STATUSES
    assert market_data.call_read_with_retries is alpaca.call_read_with_retries


def test_bars_pagination_spends_one_budget_across_pages(clock, sleeps):
    budget = ReadRetryBudget(clock=clock)
    page1 = dict(PAGE, next_page_token="p2")
    script = Script(http_error(503), page1, http_error(503), PAGE, clock=clock, took=1.0)
    out = data_client(sleeps, script, budget).get_bars(["SPY"], "1Min", START, END)
    assert len(out["SPY"]) == 2 and len(script.calls) == 4
    assert budget.left == pytest.approx(READ_RETRY_BUDGET - sum(sleeps) - 2 * 1.0)


# --------------------------------------------------------------------------- the delay itself

def test_read_retry_delay_is_bounded():
    for n in range(1, 10):
        assert 0 < read_retry_delay(n) <= READ_RETRY_MAX_DELAY
    assert read_retry_delay(1) < read_retry_delay(2)
    assert read_retry_delay(1, "0.25") == 0.25
    assert read_retry_delay(1, "2") == 2.0
    assert read_retry_delay(1, "0") == 0.0


@pytest.mark.parametrize("asked", ["2.01", "999", "-5", "nan", "inf", "", "soon",
                                   "Wed, 21 Oct 2026 07:28:00 GMT"])
def test_retry_after_we_cannot_honour_means_no_retry(asked):
    # Longer than we wait, negative, unreadable or an HTTP date: fail closed, never retry early.
    assert read_retry_delay(1, asked) is None


def test_http_date_retry_after_is_not_retried(monkeypatch, client, sleeps):
    script = use(monkeypatch, Script(http_error(503, "Wed, 21 Oct 2026 07:28:00 GMT"), {"ok": 1}))
    with pytest.raises(AlpacaError, match="HTTP 503"):
        client.get_account()
    assert len(script.calls) == 1 and sleeps == []


def test_budget_leaves_the_worker_its_reserve():
    # The intraday worker Lambda has 55 s. Retries can add at most READ_RETRY_BUDGET to a run.
    assert READ_RETRY_BUDGET <= 8
    assert READ_RETRY_MAX_DELAY + READ_RETRY_MIN_TIMEOUT <= READ_RETRY_BUDGET
