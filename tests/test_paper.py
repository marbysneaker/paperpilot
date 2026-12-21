"""Tests for the Alpaca paper step. Alpaca is always mocked; no network, no real keys."""

from __future__ import annotations

import io
import json
import urllib.request
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from paperpilot import paper
from paperpilot.alpaca import (
    PAPER_BASE_URL, AlpacaPaperClient, Credentials, PaperOnlyError, credentials_from_env,
    load_dotenv, require_paper_url,
)
from paperpilot.exchange_calendar import sessions_between

NY = ZoneInfo("America/New_York")
FAKE_KEY = "PKTESTKEYID000000000"
FAKE_SECRET = "fake-secret-value-never-printed"
ENV = {"APCA_API_KEY_ID": FAKE_KEY, "APCA_API_SECRET_KEY": FAKE_SECRET}
SAT_NOON = datetime(2026, 12, 19, 12, 0, tzinfo=NY)  # after Fri 2026-12-18 close


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("tests must never touch the network")
    monkeypatch.setattr(urllib.request, "urlopen", boom)


class FakeAlpaca:
    """Stand-in for AlpacaPaperClient that records every call."""

    def __init__(self, creds=None, *, cash=500.0, positions=None, open_orders=None,
                 account_number="PA1234567", existing=None):
        self.creds = creds
        self.account = {"account_number": account_number, "cash": str(cash), "status": "ACTIVE",
                        "trading_blocked": False, "account_blocked": False}
        self.positions = positions or []
        self.open_orders = open_orders or []
        self.orders: dict[str, dict] = dict(existing or {})
        self.submitted: list[dict] = []

    def __call__(self, creds):  # acts as client_factory
        self.creds = creds
        return self

    def get_account(self):
        return self.account

    def get_positions(self):
        return self.positions

    def list_open_orders(self):
        return self.open_orders

    def get_order_by_client_id(self, cid):
        return self.orders.get(cid)

    def submit_order(self, order):
        self.submitted.append(order)
        result = {"id": f"order-{len(self.submitted)}", "status": "accepted", **order}
        self.orders[order["client_order_id"]] = result
        return result


def write_csv(path: Path, rising: bool, end: date = date(2026, 12, 18), n: int = 260) -> Path:
    days = [d for d in sessions_between(date(2025, 1, 2), end)][-n:]
    lines = ["# REAL-format test data", "Date,Open,Close,Dividend"]
    for i, d in enumerate(days):
        c = 100 + i * 0.5 if rising else 300 - i * 0.5
        lines.append(f"{d.isoformat()},{c:.2f},{c:.2f},0")
    path.write_text("\n".join(lines) + "\n")
    return path


def run(tmp_path, fake, *, rising=True, answer="yes", now=SAT_NOON, env=None, extra=(), csv=None):
    csv = csv or write_csv(tmp_path / "spy.csv", rising)
    out = io.StringIO()
    asked = []

    def ask(prompt):
        asked.append(prompt)
        if answer is EOFError:
            raise EOFError
        return answer

    code = paper.run(
        ["--csv", str(csv), "--env-file", str(tmp_path / "missing.env"),
         "--log", str(tmp_path / "log.jsonl"), "--kill-switch", str(tmp_path / "KILL_SWITCH"), *extra],
        now=now, client_factory=fake, ask=ask, out=out, env=dict(ENV if env is None else env),
    )
    return code, out.getvalue(), asked


def log_events(tmp_path):
    p = tmp_path / "log.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


# --------------------------------------------------------------------------- paper-only

@pytest.mark.parametrize("url", ["https://api.alpaca.markets", "https://api.alpaca.markets/v2",
                                 "http://paper-api.alpaca.markets", "https://paper-api.alpaca.markets.evil.com",
                                 "https://example.com"])
def test_refuses_any_non_paper_base_url(tmp_path, url):
    fake = FakeAlpaca()
    env = dict(ENV, APCA_API_BASE_URL=url)
    code, out, asked = run(tmp_path, fake, env=env)
    assert code == paper.EXIT_CONFIG
    assert "paper trading only" in out
    assert fake.creds is None and fake.submitted == [] and asked == []
    with pytest.raises(PaperOnlyError):
        AlpacaPaperClient(Credentials(FAKE_KEY, FAKE_SECRET, base_url=url))


def test_accepts_paper_url_variants():
    for u in (None, "", PAPER_BASE_URL, PAPER_BASE_URL + "/", PAPER_BASE_URL + "/v2"):
        assert require_paper_url(u) == PAPER_BASE_URL


def test_no_live_endpoint_in_source():
    root = Path(paper.__file__).resolve().parent.parent
    for f in list((root / "paperpilot").glob("*.py")) + list((root / "scripts").glob("*.py")):
        text = f.read_text()
        assert "://api.alpaca.markets" not in text, f


def test_refuses_non_paper_account_number(tmp_path):
    fake = FakeAlpaca(account_number="123456789")
    code, out, asked = run(tmp_path, fake)
    assert code == paper.EXIT_CONFIG and fake.submitted == [] and asked == []


# --------------------------------------------------------------------------- keys

def test_keys_from_dotenv_and_env_precedence(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text('APCA_API_KEY_ID="file-key"\nexport APCA_API_SECRET_KEY=file-secret\n# c\n')
    assert load_dotenv(env_file) == {"APCA_API_KEY_ID": "file-key", "APCA_API_SECRET_KEY": "file-secret"}
    c = credentials_from_env({}, env_file)
    assert (c.key_id, c.secret) == ("file-key", "file-secret")
    c = credentials_from_env({"APCA_API_KEY_ID": "env-key"}, env_file)
    assert c.key_id == "env-key"
    assert "file-secret" not in repr(c) and "env-key" not in str(c)


def test_keys_never_printed_or_logged(tmp_path):
    fake = FakeAlpaca()
    code, out, _ = run(tmp_path, fake)
    assert code == 0 and fake.submitted
    logged = (tmp_path / "log.jsonl").read_text()
    for secret in (FAKE_KEY, FAKE_SECRET):
        assert secret not in out and secret not in logged


def test_env_files_are_gitignored():
    root = Path(paper.__file__).resolve().parent.parent
    ignore = (root / ".gitignore").read_text().splitlines()
    assert ".env" in ignore and "logs/" in ignore
    example = (root / ".env.example").read_text()
    assert "APCA_API_KEY_ID=your-paper-key-id" in example and "APCA_API_SECRET_KEY=your-paper-secret-key" in example


# --------------------------------------------------------------------------- orders + approval

def test_buy_proposed_and_submitted_only_after_yes(tmp_path):
    fake = FakeAlpaca(cash=500.0)
    code, out, asked = run(tmp_path, fake, rising=True, answer="yes")
    assert code == 0 and len(asked) == 1
    [o] = fake.submitted
    assert o == {"symbol": "SPY", "side": "buy", "type": "market", "time_in_force": "day",
                 "notional": "497.50", "client_order_id": "paperpilot-SPY-2026-12-18-buy"}
    assert "targets the 2026-12-21 open" in out and "fills at" not in out
    events = [e["event"] for e in log_events(tmp_path)]
    assert events == ["start", "signal", "plan", "approval", "order_submitted"]


@pytest.mark.parametrize("answer", ["no", "", "y", "YES please", "Yes", EOFError])
def test_anything_but_yes_submits_nothing(tmp_path, answer):
    fake = FakeAlpaca()
    code, out, asked = run(tmp_path, fake, answer=answer)
    assert code == 0 and asked and fake.submitted == []
    assert "nothing submitted" in out


def test_sell_closes_whole_position(tmp_path):
    fake = FakeAlpaca(positions=[{"symbol": "SPY", "qty": "0.734512", "side": "long"}])
    code, out, _ = run(tmp_path, fake, rising=False)
    assert code == 0
    [o] = fake.submitted
    assert o["side"] == "sell" and o["qty"] == "0.734512" and "notional" not in o
    assert o["client_order_id"] == "paperpilot-SPY-2026-12-18-sell"


def test_unchanged_signal_proposes_nothing(tmp_path):
    long_fake = FakeAlpaca(positions=[{"symbol": "SPY", "qty": "1.2", "side": "long"}])
    code, out, asked = run(tmp_path, long_fake, rising=True)
    assert code == 0 and asked == [] and long_fake.submitted == [] and "already holding" in out
    cash_fake = FakeAlpaca()
    code, out, asked = run(tmp_path, cash_fake, rising=False)
    assert code == 0 and asked == [] and cash_fake.submitted == [] and "already in cash" in out


def test_rerun_cannot_duplicate(tmp_path):
    fake = FakeAlpaca()
    assert run(tmp_path, fake)[0] == 0
    assert len(fake.submitted) == 1
    # rerun (fill not reflected in positions yet): same client order id is found, nothing new
    code, out, asked = run(tmp_path, fake)
    assert code == 0 and asked == [] and len(fake.submitted) == 1
    assert "already exists" in out


def test_duplicate_detected_between_approval_and_submit(tmp_path):
    fake = FakeAlpaca()

    def ask(prompt):  # another run submits while this one waits for "yes"
        fake.orders["paperpilot-SPY-2026-12-18-buy"] = {"status": "new"}
        return "yes"

    out = io.StringIO()
    code = paper.run(["--csv", str(write_csv(tmp_path / "s.csv", True)), "--env-file", "/nonexistent",
                      "--log", str(tmp_path / "log.jsonl"), "--kill-switch", str(tmp_path / "K")],
                     now=SAT_NOON, client_factory=fake, ask=ask, out=out, env=dict(ENV))
    assert code == 0 and fake.submitted == []


def test_open_orders_or_other_positions_refuse(tmp_path):
    fake = FakeAlpaca(open_orders=[{"symbol": "SPY", "status": "new"}])
    assert run(tmp_path, fake)[0] == paper.EXIT_REFUSED and fake.submitted == []
    fake = FakeAlpaca(positions=[{"symbol": "QQQ", "qty": "1", "side": "long"}])
    assert run(tmp_path, fake)[0] == paper.EXIT_REFUSED and fake.submitted == []
    fake = FakeAlpaca(positions=[{"symbol": "SPY", "qty": "-1", "side": "short"}])
    assert run(tmp_path, fake, rising=False)[0] == paper.EXIT_REFUSED and fake.submitted == []


def test_too_little_cash_refuses(tmp_path):
    fake = FakeAlpaca(cash=0.50)
    assert run(tmp_path, fake)[0] == paper.EXIT_REFUSED and fake.submitted == []


# --------------------------------------------------------------------------- kill switch

def test_kill_switch_file_blocks_submission(tmp_path):
    (tmp_path / "KILL_SWITCH").write_text("")
    fake = FakeAlpaca()
    code, out, asked = run(tmp_path, fake)
    assert code == paper.EXIT_BLOCKED and asked == [] and fake.submitted == []
    assert "BLOCKED" in out
    assert log_events(tmp_path)[-1]["event"] == "blocked"


def test_kill_switch_env_blocks_submission(tmp_path):
    fake = FakeAlpaca()
    code, _, _ = run(tmp_path, fake, env=dict(ENV, PAPERPILOT_KILL_SWITCH="1"))
    assert code == paper.EXIT_BLOCKED and fake.submitted == []


def test_kill_switch_engaged_while_waiting_for_approval(tmp_path):
    fake = FakeAlpaca()

    def ask(prompt):
        (tmp_path / "KILL_SWITCH").write_text("")
        return "yes"

    code = paper.run(["--csv", str(write_csv(tmp_path / "s.csv", True)), "--env-file", "/nonexistent",
                      "--log", str(tmp_path / "log.jsonl"), "--kill-switch", str(tmp_path / "KILL_SWITCH")],
                     now=SAT_NOON, client_factory=fake, ask=ask, out=io.StringIO(), env=dict(ENV))
    assert code == paper.EXIT_BLOCKED and fake.submitted == []


def test_dry_run_never_asks_or_submits(tmp_path):
    fake = FakeAlpaca()
    code, out, asked = run(tmp_path, fake, extra=("--dry-run",))
    assert code == 0 and asked == [] and fake.submitted == []


# --------------------------------------------------------------------------- stale data + timing

def test_stale_data_refuses(tmp_path):
    fake = FakeAlpaca()
    old = write_csv(tmp_path / "old.csv", True, end=date(2026, 12, 11))
    code, out, asked = run(tmp_path, fake, csv=old)
    assert code == paper.EXIT_STALE and asked == [] and fake.creds is None
    assert "latest completed session is 2026-12-18" in out


def test_weekly_cadence_midweek_run_refuses(tmp_path):
    fake = FakeAlpaca()
    wed = write_csv(tmp_path / "wed.csv", True, end=date(2026, 12, 16))
    code, out, _ = run(tmp_path, fake, csv=wed, now=datetime(2026, 12, 16, 18, 0, tzinfo=NY),
                       extra=["--cadence", "weekly"])
    assert code == paper.EXIT_STALE and "not the last session of its week" in out
    assert fake.submitted == []


def test_daily_cadence_trades_midweek(tmp_path):
    # Daily is the default: Wednesday's close is a signal; the order targets Thursday's open.
    fake = FakeAlpaca()
    wed = write_csv(tmp_path / "wed.csv", True, end=date(2026, 12, 16))
    code, out, _ = run(tmp_path, fake, csv=wed, now=datetime(2026, 12, 16, 18, 0, tzinfo=NY))
    assert code == paper.EXIT_OK and len(fake.submitted) == 1
    assert fake.submitted[0]["client_order_id"] == "paperpilot-SPY-2026-12-16-buy"
    assert "daily signal 2026-12-16" in out and "targets the 2026-12-17 open" in out


def test_daily_order_id_is_per_signal_day(tmp_path):
    # Tuesday's order exists; Wednesday's signal gets its own ID, and a Wednesday
    # rerun sees its own order and does not resubmit.
    tue = paper.Signal(date(2026, 12, 15), 110.0, 100.0, True, date(2026, 12, 16))
    wed = paper.Signal(date(2026, 12, 16), 110.0, 100.0, True, date(2026, 12, 17))
    assert paper.client_order_id(tue) != paper.client_order_id(wed)
    fake = FakeAlpaca()
    csv = write_csv(tmp_path / "wed.csv", True, end=date(2026, 12, 16))
    now = datetime(2026, 12, 16, 18, 0, tzinfo=NY)
    assert run(tmp_path, fake, csv=csv, now=now)[0] == paper.EXIT_OK
    code, out, asked = run(tmp_path, fake, csv=csv, now=now)
    assert code == paper.EXIT_OK and len(fake.submitted) == 1 and "already exists" in out and asked == []


def test_daily_unchanged_signal_places_no_order(tmp_path):
    fake = FakeAlpaca(positions=[{"symbol": "SPY", "qty": "3", "side": "long"}])
    csv = write_csv(tmp_path / "wed.csv", True, end=date(2026, 12, 16))
    code, out, asked = run(tmp_path, fake, csv=csv, now=datetime(2026, 12, 16, 18, 0, tzinfo=NY))
    assert code == paper.EXIT_OK and fake.submitted == [] and asked == [] and "signal unchanged" in out


def test_daily_signal_before_holiday_targets_next_session():
    # Thanksgiving 2026-11-26 is closed: Wednesday's signal targets Friday's (early-close) open.
    from paperpilot.data import Bar
    days = sessions_between(date(2025, 11, 3), date(2026, 11, 25))
    bars = [Bar(date=d, open=100.0, close=100.0 + i) for i, d in enumerate(days)]
    sig = paper.evaluate_signal(bars, datetime(2026, 11, 26, 12, 0, tzinfo=NY))
    assert sig.signal_date == date(2026, 11, 25) and sig.target_session == date(2026, 11, 27)
    assert sig.cadence == "daily"


def test_daily_signal_after_early_close():
    # Fri 2026-11-27 closes at 13:00; by the 17:15 run it is the latest completed session.
    from paperpilot.data import Bar
    days = sessions_between(date(2025, 11, 3), date(2026, 11, 27))
    bars = [Bar(date=d, open=100.0, close=100.0 + i) for i, d in enumerate(days)]
    sig = paper.evaluate_signal(bars, datetime(2026, 11, 27, 17, 15, tzinfo=NY))
    assert sig.signal_date == date(2026, 11, 27) and sig.target_session == date(2026, 11, 30)


def test_unknown_cadence_rejected():
    with pytest.raises(ValueError):
        paper.evaluate_signal([], SAT_NOON, cadence="hourly")
    with pytest.raises(SystemExit):
        paper.build_parser().parse_args(["--cadence", "hourly"])


def test_friday_before_close_refuses(tmp_path):
    fake = FakeAlpaca()
    code, out, _ = run(tmp_path, fake, now=datetime(2026, 12, 18, 15, 0, tzinfo=NY))
    assert code == paper.EXIT_STALE and fake.submitted == []


def test_after_next_open_is_too_late(tmp_path):
    fake = FakeAlpaca()
    code, out, _ = run(tmp_path, fake, now=datetime(2026, 12, 21, 9, 45, tzinfo=NY))
    assert code == paper.EXIT_STALE and "too late" in out


def test_holiday_shortened_week_signal_on_thursday():
    # Good Friday 2026-04-03: Thursday 04-02 is the week's last session; fill Monday 04-06
    days = sessions_between(date(2025, 4, 1), date(2026, 4, 2))
    from paperpilot.data import Bar
    bars = [Bar(date=d, open=100.0, close=100.0 + i) for i, d in enumerate(days)]
    sig = paper.evaluate_signal(bars, datetime(2026, 4, 4, 10, 0, tzinfo=NY), cadence="weekly")
    assert sig.signal_date == date(2026, 4, 2) and sig.target_session == date(2026, 4, 6) and sig.hold


def test_signal_matches_backtest_rule():
    from paperpilot.data import Bar
    from paperpilot.strategy import weekly_signals
    days = sessions_between(date(2025, 6, 2), date(2026, 12, 21))  # includes the following Monday
    bars = [Bar(date=d, open=100.0, close=100 + 10 * ((i * 37) % 11) / 11) for i, d in enumerate(days)]
    i = days.index(date(2026, 12, 18))
    sig = paper.evaluate_signal(bars[: i + 1], SAT_NOON, cadence="weekly")
    assert sig.hold == weekly_signals(bars, 200)[i]


def test_daily_signal_matches_backtest_rule():
    from paperpilot.data import Bar
    from paperpilot.strategy import daily_signals
    days = sessions_between(date(2025, 6, 2), date(2026, 12, 21))
    bars = [Bar(date=d, open=100.0, close=100 + 10 * ((i * 37) % 11) / 11) for i, d in enumerate(days)]
    sigs = daily_signals(bars, 200)
    for d in (date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 16), date(2026, 12, 17)):
        i = days.index(d)
        sig = paper.evaluate_signal(bars[: i + 1], datetime.combine(d, datetime.min.time(), NY).replace(hour=18))
        assert sig.hold == sigs[i]


def test_synthetic_data_refused(tmp_path):
    csv = write_csv(tmp_path / "syn.csv", True)
    csv.write_text("# SYNTHETIC DATA\n" + csv.read_text())
    code, out, _ = run(tmp_path, FakeAlpaca(), csv=csv)
    assert code == paper.EXIT_STALE and "SYNTHETIC" in out


# --------------------------------------------------------------------------- log

def test_log_is_append_only(tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_text('{"event": "earlier", "ts": "x"}\n')
    run(tmp_path, FakeAlpaca(), answer="no")
    run(tmp_path, FakeAlpaca(), answer="yes")
    lines = log.read_text().splitlines()
    assert lines[0] == '{"event": "earlier", "ts": "x"}'
    events = [json.loads(l)["event"] for l in lines]
    assert events.count("start") == 2 and events.count("approval") == 2
    assert events[-1] == "order_submitted"
    approvals = [json.loads(l) for l in lines if json.loads(l)["event"] == "approval"]
    assert [a["approved"] for a in approvals] == [False, True]


# --------------------------------------------------------------------------- pilot budget

@pytest.mark.parametrize("cash, expected", [(500.0, "497.50"), (100_000.0, "500.00"), (300.0, "298.50")])
def test_buy_capped_at_pilot_budget(tmp_path, cash, expected):
    fake = FakeAlpaca(cash=cash)
    code, out, _ = run(tmp_path, fake)
    assert code == 0
    [o] = fake.submitted
    assert o["notional"] == expected
    assert float(o["notional"]) <= paper.DEFAULT_BUDGET


def test_budget_flag(tmp_path):
    fake = FakeAlpaca(cash=100_000.0)
    run(tmp_path, fake, extra=("--budget", "250"))
    assert fake.submitted[0]["notional"] == "250.00"


@pytest.mark.parametrize("bad", ["inf", "-inf", "nan", "NaN", "0", "-5", "abc", "1e400"])
def test_budget_rejects_non_finite_and_non_positive(tmp_path, bad, capsys):
    fake = FakeAlpaca(cash=100_000.0)
    with pytest.raises(SystemExit) as exc:
        run(tmp_path, fake, extra=(f"--budget={bad}",))
    assert exc.value.code == 2
    assert "budget must be" in capsys.readouterr().err
    assert fake.creds is None and fake.submitted == []


@pytest.mark.parametrize("bad", [float("inf"), float("nan"), 0.0, -1.0])
def test_plan_order_rejects_bad_budget(bad):
    sig = paper.WeeklySignal(date(2026, 12, 18), 110.0, 100.0, True, date(2026, 12, 21))
    acct = FakeAlpaca(cash=100_000.0).account
    with pytest.raises(paper.RefusedError):
        paper.plan_order(sig, acct, [], [], None, budget=bad)


# --------------------------------------------------------------------------- revalidation after "yes"

def _run_with(tmp_path, fake, ask, clock, rising=True):
    out = io.StringIO()
    code = paper.run(["--csv", str(write_csv(tmp_path / "s.csv", rising)), "--env-file", "/nonexistent",
                      "--log", str(tmp_path / "log.jsonl"), "--kill-switch", str(tmp_path / "KILL_SWITCH")],
                     clock=clock, client_factory=fake, ask=ask, out=out, env=dict(ENV))
    return code, out.getvalue()


def test_open_passes_while_waiting_for_yes(tmp_path):
    fake = FakeAlpaca()
    times = iter([SAT_NOON, datetime(2026, 12, 21, 9, 31, tzinfo=NY)])  # approve Monday after open
    code, out = _run_with(tmp_path, fake, lambda p: "yes", lambda: next(times))
    assert code == paper.EXIT_STALE and fake.submitted == []
    assert "too late" in out


def test_cash_change_while_waiting_asks_again(tmp_path):
    fake = FakeAlpaca(cash=300.0)
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            fake.account["cash"] = "250.00"  # cash drops while waiting: order shrinks
        return "yes"

    code, out = _run_with(tmp_path, fake, ask, lambda: SAT_NOON)
    assert code == 0 and len(prompts) == 2
    [o] = fake.submitted
    assert o["notional"] == "248.75"
    assert "now different" in out
    events = [e["event"] for e in log_events(tmp_path)]
    assert events.count("approval") == 2 and "plan_changed" in events


def test_changed_order_needs_fresh_yes(tmp_path):
    fake = FakeAlpaca(cash=300.0)
    answers = iter(["yes", "no"])

    def ask(prompt):
        fake.account["cash"] = "250.00"
        return next(answers)

    code, out = _run_with(tmp_path, fake, ask, lambda: SAT_NOON)
    assert code == 0 and fake.submitted == []


def test_position_appears_while_waiting(tmp_path):
    fake = FakeAlpaca()

    def ask(prompt):  # bought elsewhere meanwhile: nothing left to do
        fake.positions.append({"symbol": "SPY", "qty": "0.7", "side": "long"})
        return "yes"

    code, out = _run_with(tmp_path, fake, ask, lambda: SAT_NOON)
    assert code == 0 and fake.submitted == [] and "already holding" in out


def test_open_order_appears_while_waiting(tmp_path):
    fake = FakeAlpaca()

    def ask(prompt):
        fake.open_orders.append({"symbol": "SPY", "status": "new"})
        return "yes"

    code, out = _run_with(tmp_path, fake, ask, lambda: SAT_NOON)
    assert code == paper.EXIT_REFUSED and fake.submitted == []


def test_order_that_keeps_changing_is_refused(tmp_path):
    fake = FakeAlpaca(cash=400.0)

    def ask(prompt):
        fake.account["cash"] = str(float(fake.account["cash"]) - 10)
        return "yes"

    code, out = _run_with(tmp_path, fake, ask, lambda: SAT_NOON)
    assert code == paper.EXIT_REFUSED and fake.submitted == []


# --------------------------------------------------------------------------- checks right before submit

class SlowReads(FakeAlpaca):
    """Fake client whose final post-approval read takes long enough to change things."""

    def __init__(self, during_last_read, **kw):
        super().__init__(**kw)
        self.approved = False
        self.during_last_read = during_last_read

    def get_order_by_client_id(self, cid):  # last read before submitting
        if self.approved:
            self.during_last_read()
        return super().get_order_by_client_id(cid)


def test_clock_crosses_open_during_final_read(tmp_path):
    state = {"now": datetime(2026, 12, 21, 9, 29, 50, tzinfo=NY)}  # 10 s before the open

    def slow():
        state["now"] = datetime(2026, 12, 21, 9, 30, 5, tzinfo=NY)  # read finishes after 9:30 ET

    fake = SlowReads(slow)

    def ask(prompt):
        fake.approved = True
        return "yes"

    code, out = _run_with(tmp_path, fake, ask, lambda: state["now"])
    assert code == paper.EXIT_STALE and fake.submitted == []
    assert "too late" in out
    assert log_events(tmp_path)[-1]["event"] == "stale"


def test_kill_switch_flipped_during_final_read(tmp_path):
    fake = SlowReads(lambda: (tmp_path / "KILL_SWITCH").write_text(""))

    def ask(prompt):
        fake.approved = True
        return "yes"

    code, out = _run_with(tmp_path, fake, ask, lambda: SAT_NOON)
    assert code == paper.EXIT_BLOCKED and fake.submitted == []
    assert log_events(tmp_path)[-1]["event"] == "blocked"


def test_submits_when_nothing_changes_during_final_read(tmp_path):
    fake = SlowReads(lambda: None)

    def ask(prompt):
        fake.approved = True
        return "yes"

    code, _ = _run_with(tmp_path, fake, ask, lambda: SAT_NOON)
    assert code == 0 and len(fake.submitted) == 1



@pytest.mark.parametrize("status", ["rejected", "canceled", "expired"])
def test_cli_refuses_to_replace_failed_weekly_order(tmp_path, status):
    fake = FakeAlpaca(existing={"paperpilot-SPY-2026-12-18-buy": {"status": status}})
    code, out, asked = run(tmp_path, fake)
    assert code == paper.EXIT_REFUSED and asked == [] and fake.submitted == []
    assert f"was {status}" in out and "not placing a replacement" in out
