"""Lambda handler tests. AWS and Alpaca are fakes; no boto3, network or credentials."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from paperpilot import aws_lambda as lam
from paperpilot.alpaca import PAPER_BASE_URL
from test_paper import FAKE_KEY, FAKE_SECRET, FakeAlpaca, write_csv

NY = ZoneInfo("America/New_York")
THU_XMAS_EVE = datetime(2026, 12, 24, 17, 15, tzinfo=NY)  # Fri 12-25 closed: Thursday ends the week
FRI = datetime(2026, 12, 18, 17, 15, tzinfo=NY)


class FakeSSM:
    def __init__(self, value="off", fail=False):
        self.value, self.fail, self.reads = value, fail, 0

    def get_parameter(self, Name):
        self.reads += 1
        if self.fail:
            raise RuntimeError("AccessDenied")
        return {"Parameter": {"Name": Name, "Value": self.value}}


class FakeSecrets:
    def __init__(self, key=FAKE_KEY, secret=FAKE_SECRET, raw=None, account="PA1234567"):
        payload = {"APCA_API_KEY_ID": key, "APCA_API_SECRET_KEY": secret}
        if account is not None:
            payload["EXPECTED_ACCOUNT"] = account
        self.raw = raw if raw is not None else json.dumps(payload)
        self.reads = 0

    def get_secret_value(self, SecretId):
        self.reads += 1
        return {"SecretString": self.raw}


class ConditionalCheckFailedException(Exception):
    pass


class FakeTable:
    """In-memory pk/sk table honouring attribute_not_exists conditions."""

    def __init__(self, fail=False):
        self.items: list[dict] = []
        self.fail = fail

    def put_item(self, Item, ConditionExpression=None):
        if self.fail:
            raise RuntimeError("DynamoDB unavailable")
        key = (Item["pk"], Item["sk"])
        if ConditionExpression == "attribute_not_exists(pk)" and any((i["pk"], i["sk"]) == key for i in self.items):
            raise ConditionalCheckFailedException("The conditional request failed")
        self.items = [i for i in self.items if (i["pk"], i["sk"]) != key] + [Item]

    def get_item(self, Key):
        if self.fail:
            raise RuntimeError("DynamoDB unavailable")
        for i in self.items:
            if (i["pk"], i["sk"]) == (Key["pk"], Key["sk"]):
                return {"Item": i}
        return {}

    def events(self):
        return [i["event"] for i in self.items if i["pk"].startswith("AUDIT#")]


class FakeSNS:
    def __init__(self):
        self.messages: list[dict] = []

    def publish(self, TopicArn, Subject, Message):
        self.messages.append({"topic": TopicArn, "subject": Subject, "message": Message})


class FakeCloudWatch:
    def __init__(self):
        self.metrics: list[str] = []

    def put_metric_data(self, Namespace, MetricData):
        assert Namespace == "PaperPilot"
        self.metrics += [m["MetricName"] for m in MetricData]


ENV = {
    "APCA_API_BASE_URL": PAPER_BASE_URL,
    "SECRET_ID": "paperpilot/alpaca-paper",
    "KILL_SWITCH_PARAM": "/paperpilot/kill-switch",
    "TABLE_NAME": "paperpilot",
    "TOPIC_ARN": "arn:aws:sns:us-east-1:111111111111:paperpilot",
    "BUDGET": "500",
    # The tests above the daily section were written for the weekly cadence and
    # keep covering it; the daily section below uses DAILY_ENV.
    "CADENCE": "weekly",
}
DAILY_ENV = {**ENV, "CADENCE": "daily"}


def make(tmp_path, now, *, rising=True, data_end=None, alpaca=None, ssm=None, secrets=None,
         env=None, table=None, fetch_ok=True):
    alpaca = alpaca if alpaca is not None else FakeAlpaca(cash=100_000.0)
    end = data_end or now.astimezone(NY).date()

    def fetch(path):
        if not fetch_ok:
            return 1
        p = write_csv(Path(path), rising, end=end)
        p.write_text("# REAL SPY daily history. Source: Yahoo Finance chart API (test fixture)\n" + p.read_text())
        return 0

    deps = lam.Deps(
        ssm=ssm or FakeSSM(), secrets=secrets or FakeSecrets(), table=table or FakeTable(),
        sns=FakeSNS(), cloudwatch=FakeCloudWatch(), env=dict(ENV if env is None else env),
        clock=lambda: now, client_factory=alpaca, fetch_data=fetch,
    )
    return deps, alpaca


# --------------------------------------------------------------------------- signal window

@pytest.mark.parametrize("now, inside", [
    (datetime(2026, 12, 16, 17, 15, tzinfo=NY), False),   # Wednesday: not week-end
    (FRI, True),
    (datetime(2026, 12, 18, 15, 0, tzinfo=NY), False),     # Friday before the close
    (datetime(2026, 12, 19, 12, 0, tzinfo=NY), True),      # Saturday manual rerun
    (datetime(2026, 12, 21, 9, 31, tzinfo=NY), False),     # Monday after the open
    (THU_XMAS_EVE, True),                                  # holiday-shortened week
    (datetime(2026, 11, 27, 17, 15, tzinfo=NY), True),     # early-close Friday after Thanksgiving
    (datetime(2026, 4, 2, 17, 15, tzinfo=NY), True),       # Thursday before Good Friday
])
def test_signal_window(now, inside):
    assert lam.in_signal_window(now, cadence="weekly")[0] is inside


def test_outside_window_is_a_quiet_heartbeat(tmp_path):
    deps, alpaca = make(tmp_path, datetime(2026, 12, 16, 17, 15, tzinfo=NY))
    out = lam.handler({}, None, deps)
    assert out["status"] == "not_signal_window"
    assert alpaca.creds is None and deps.table.items == [] and deps.sns.messages == []
    assert deps.cloudwatch.metrics == ["RunCompleted"]


# --------------------------------------------------------------------------- automatic orders

def test_holiday_week_buys_automatically_with_budget_cap(tmp_path):
    deps, alpaca = make(tmp_path, THU_XMAS_EVE)
    out = lam.handler({}, None, deps)
    assert out["status"] == "submitted" and out["signal_date"] == "2026-12-24"
    [o] = alpaca.submitted
    assert o["notional"] == "500.00" and o["client_order_id"] == "paperpilot-SPY-2026-12-24-buy"
    events = deps.table.events()
    assert events == ["start", "signal", "plan", "approval", "order_submitted"]
    approval = next(i for i in deps.table.items if i.get("event") == "approval")
    assert approval["mode"] == "auto" and approval["approved"] is True
    assert {(i["pk"], i["sk"]) for i in deps.table.items if i["pk"] in ("SIGNAL", "ORDER", "WEEKDONE")} == {
        ("SIGNAL", f"2026-12-24#{out['run_id']}"), ("ORDER", "paperpilot-SPY-2026-12-24-buy"),
        ("WEEKDONE", "2026-12-24")}
    [msg] = deps.sns.messages
    assert "submitted" in msg["subject"] and "targets the 2026-12-28 open" in msg["message"]
    assert deps.cloudwatch.metrics == ["RunCompleted", "SignalRunCompleted"]


def test_sell_and_no_change(tmp_path):
    held = FakeAlpaca(positions=[{"symbol": "SPY", "qty": "0.69", "side": "long"}])
    deps, _ = make(tmp_path, FRI, rising=False, alpaca=held)
    assert lam.handler({}, None, deps)["status"] == "submitted"
    assert held.submitted[0]["side"] == "sell" and held.submitted[0]["qty"] == "0.69"

    cash = FakeAlpaca()
    deps, _ = make(tmp_path, FRI, rising=False, alpaca=cash)
    out = lam.handler({}, None, deps)
    assert out["status"] == "no_order" and cash.submitted == []
    assert "no order" in deps.sns.messages[0]["subject"]


def test_rerun_does_not_duplicate(tmp_path):
    alpaca = FakeAlpaca(cash=100_000.0)
    deps, _ = make(tmp_path, FRI, alpaca=alpaca)
    assert lam.handler({}, None, deps)["status"] == "submitted"
    deps, _ = make(tmp_path, datetime(2026, 12, 19, 9, 0, tzinfo=NY), alpaca=alpaca, data_end=date(2026, 12, 18))
    assert lam.handler({}, None, deps)["status"] == "no_order"
    assert len(alpaca.submitted) == 1


# --------------------------------------------------------------------------- kill switch

@pytest.mark.parametrize("ssm, status", [(FakeSSM("on"), "blocked"), (FakeSSM("ON "), "blocked"),
                                         (FakeSSM(""), "blocked"), (FakeSSM(fail=True), "kill_switch_unreadable")])
def test_kill_switch_blocks_and_fails_closed(tmp_path, ssm, status):
    deps, alpaca = make(tmp_path, FRI, ssm=ssm)
    out = lam.handler({}, None, deps)
    assert out["status"] == status and alpaca.submitted == []
    assert "needs attention" in deps.sns.messages[0]["message"]
    assert "RunProblem" in deps.cloudwatch.metrics


def test_kill_switch_flipped_during_final_read_blocks(tmp_path):
    ssm = FakeSSM("off")

    class Flip(FakeAlpaca):
        calls = 0

        def get_order_by_client_id(self, cid):
            Flip.calls += 1
            if Flip.calls == 2:  # the post-approval re-read
                ssm.value = "on"
            return super().get_order_by_client_id(cid)

    alpaca = Flip(cash=100_000.0)
    deps, _ = make(tmp_path, FRI, ssm=ssm, alpaca=alpaca)
    assert lam.handler({}, None, deps)["status"] == "blocked"
    assert alpaca.submitted == [] and ssm.reads >= 3


# --------------------------------------------------------------------------- paper-only + config

@pytest.mark.parametrize("url", ["https://api.alpaca.markets", "https://example.com"])
def test_non_paper_url_refused(tmp_path, url):
    deps, alpaca = make(tmp_path, FRI, env=dict(ENV, APCA_API_BASE_URL=url))
    out = lam.handler({}, None, deps)
    assert out["status"] == "config" and alpaca.creds is None


def test_non_paper_account_refused(tmp_path):
    deps, alpaca = make(tmp_path, FRI, alpaca=FakeAlpaca(account_number="987654"))
    assert lam.handler({}, None, deps)["status"] == "config" and alpaca.submitted == []


@pytest.mark.parametrize("secrets", [FakeSecrets(key="REPLACE_ME", secret="REPLACE_ME"),
                                     FakeSecrets(raw="not json"), FakeSecrets(secret="")])
def test_placeholder_or_bad_secret_refused(tmp_path, secrets):
    deps, alpaca = make(tmp_path, FRI, secrets=secrets)
    assert lam.handler({}, None, deps)["status"] == "config" and alpaca.creds is None


def test_daily_bot_accepts_secret_with_expected_account_key(tmp_path):
    secrets = FakeSecrets(raw=json.dumps({
        "APCA_API_KEY_ID": FAKE_KEY, "APCA_API_SECRET_KEY": FAKE_SECRET, "EXPECTED_ACCOUNT": "PA1234567"}))
    deps, alpaca = make(tmp_path, FRI, secrets=secrets)
    out = lam.handler({}, None, deps)
    assert secrets.reads == 1
    assert out["status"] == "submitted" and alpaca.creds is not None


@pytest.mark.parametrize("secrets", [
    FakeSecrets(account=None),
    FakeSecrets(account=""),
    FakeSecrets(account="123456"),
    FakeSecrets(account="pa1234567"),
])
def test_daily_bot_expected_account_missing_or_invalid_fails_closed(tmp_path, secrets):
    deps, alpaca = make(tmp_path, FRI, secrets=secrets)
    out = lam.handler({}, None, deps)
    assert out["status"] == "config" and alpaca.creds is None and alpaca.submitted == []
    blob = json.dumps([deps.table.items, deps.sns.messages], default=str)
    assert FAKE_KEY not in blob and FAKE_SECRET not in blob


def test_daily_bot_refuses_mismatched_expected_account(tmp_path):
    secrets = FakeSecrets(account="PA9999999")
    deps, alpaca = make(tmp_path, FRI, secrets=secrets)
    out = lam.handler({}, None, deps)
    assert out["status"] == "config" and alpaca.submitted == []
    blob = json.dumps([deps.table.items, deps.sns.messages, out], default=str)
    assert FAKE_KEY not in blob and FAKE_SECRET not in blob and "PA9999999" not in blob


@pytest.mark.parametrize("budget", ["inf", "nan", "0", "-1", "abc"])
def test_bad_budget_env_refused(tmp_path, budget):
    deps, alpaca = make(tmp_path, FRI, env=dict(ENV, BUDGET=budget))
    assert lam.handler({}, None, deps)["status"] == "config" and alpaca.creds is None


def test_keys_never_in_logs_or_emails(tmp_path):
    deps, _ = make(tmp_path, FRI)
    lam.handler({}, None, deps)
    blob = json.dumps([deps.table.items, deps.sns.messages], default=str)
    assert FAKE_KEY not in blob and FAKE_SECRET not in blob


# --------------------------------------------------------------------------- data + failures

def test_data_refresh_failure_is_stale(tmp_path):
    deps, alpaca = make(tmp_path, FRI, fetch_ok=False)
    assert lam.handler({}, None, deps)["status"] == "stale" and alpaca.creds is None
    assert "RunProblem" in deps.cloudwatch.metrics


def test_data_missing_latest_session_is_stale(tmp_path):
    deps, alpaca = make(tmp_path, FRI, data_end=date(2026, 12, 17))
    out = lam.handler({}, None, deps)
    assert out["status"] == "stale" and alpaca.submitted == []


def test_unexpected_failure_emails_and_reraises(tmp_path):
    deps, _ = make(tmp_path, FRI, table=FakeTable(fail=True))
    with pytest.raises(RuntimeError, match="DynamoDB unavailable"):
        lam.handler({}, None, deps)
    assert deps.sns.messages[-1]["subject"] == "PaperPilot run FAILED"
    assert "RunProblem" in deps.cloudwatch.metrics


def test_refuses_without_real_timezone_data(tmp_path, monkeypatch):
    from datetime import timedelta, timezone
    monkeypatch.setattr(lam.paper, "NEW_YORK", timezone(timedelta(hours=-5)))
    deps, _ = make(tmp_path, FRI)
    with pytest.raises(lam.ConfigError):
        lam.handler({}, None, deps)


def test_cdk_stack_matches_python_side():
    """The CDK app and the Lambda code must agree on the paper URL and handler."""
    import re
    root = Path(__file__).resolve().parent.parent
    ts = (root / "infra" / "lib" / "paperpilot-stack.ts").read_text()
    assert re.search(r'PAPER_BASE_URL = "([^"]+)"', ts).group(1) == PAPER_BASE_URL
    assert 'handler: "paperpilot.aws_lambda.handler"' in ts
    assert callable(lam.handler)
    assert "://api.alpaca.markets" not in ts
    # weekday 17:15 New York schedule; the handler itself decides the signal window
    assert 'SCHEDULE = "cron(15 17 ? * MON-FRI *)"' in ts and 'SCHEDULE_TZ = "America/New_York"' in ts
    # the cadences the stack accepts are the ones the handler understands
    stack_cadences = re.search(r'CADENCES = \[([^\]]+)\]', ts).group(1).replace('"', "").replace(" ", "")
    assert sorted(stack_cadences.split(",")) == sorted(lam.DONE_PK)
    assert 'DEFAULT_CADENCE = "daily"' in ts



# --------------------------------------------------------------------------- review fixes (PR #3)

def run_at(tmp_path, now, table, alpaca=None, **kw):
    deps, alpaca = make(tmp_path, now, table=table, alpaca=alpaca, **kw)
    return lam.handler({"mode": "trade"}, None, deps), deps, alpaca


def check_at(tmp_path, now, table):
    deps, _ = make(tmp_path, now, table=table)
    return lam.handler({"mode": "check"}, None, deps), deps


MON_8AM = datetime(2026, 12, 21, 8, 0, tzinfo=NY)       # before the open Friday's signal targets
MON_XMAS_8AM = datetime(2026, 12, 28, 8, 0, tzinfo=NY)  # holiday week: Thursday 12-24 signal


def test_check_alerts_when_friday_signal_run_missing(tmp_path):
    table = FakeTable()  # Friday's invocation never happened: no records at all
    out, deps = check_at(tmp_path, MON_8AM, table)
    assert out == {"status": "missing", "signal_date": "2026-12-18", "next_session": "2026-12-21"}
    assert deps.cloudwatch.metrics == ["SignalRunMissing"]
    assert "MISSED" in deps.sns.messages[0]["subject"]


def test_check_alerts_in_holiday_shortened_week(tmp_path):
    table = FakeTable()
    # Monday 12-21..Wednesday 12-23 heartbeats ran, but no Thursday 12-24 signal run
    for day in (21, 22, 23):
        run_at(tmp_path, datetime(2026, 12, day, 17, 15, tzinfo=NY), table)
    out, deps = check_at(tmp_path, MON_XMAS_8AM, table)
    assert out["status"] == "missing" and out["signal_date"] == "2026-12-24"
    assert out["next_session"] == "2026-12-28"


def test_check_is_quiet_when_signal_run_done(tmp_path):
    table = FakeTable()
    assert run_at(tmp_path, THU_XMAS_EVE, table)[0]["status"] == "submitted"
    out, deps = check_at(tmp_path, MON_XMAS_8AM, table)
    assert out["status"] == "ok" and deps.sns.messages == [] and deps.cloudwatch.metrics == []


def test_check_outside_window_does_nothing(tmp_path):
    out, deps = check_at(tmp_path, datetime(2026, 12, 22, 8, 0, tzinfo=NY), FakeTable())  # Tuesday
    assert out["status"] == "not_signal_window" and deps.sns.messages == []


def test_weekend_retry_runs_when_friday_failed(tmp_path):
    table = FakeTable()
    out, _, alpaca = run_at(tmp_path, FRI, table, fetch_ok=False)  # Friday: Yahoo down
    assert out["status"] == "stale" and alpaca.submitted == []
    sat = datetime(2026, 12, 19, 10, 15, tzinfo=NY)
    out, _, alpaca = run_at(tmp_path, sat, table, data_end=date(2026, 12, 18))
    assert out["status"] == "submitted" and len(alpaca.submitted) == 1
    sun = datetime(2026, 12, 20, 10, 15, tzinfo=NY)
    out, deps, alpaca2 = run_at(tmp_path, sun, table, data_end=date(2026, 12, 18))
    assert out["status"] == "already_done" and alpaca2.creds is None and deps.sns.messages == []
    assert check_at(tmp_path, MON_8AM, table)[0]["status"] == "ok"


def test_weekend_retry_skips_when_friday_succeeded(tmp_path):
    table = FakeTable()
    assert run_at(tmp_path, FRI, table)[0]["status"] == "submitted"
    for day in (19, 20):
        out, deps, alpaca = run_at(tmp_path, datetime(2026, 12, day, 10, 15, tzinfo=NY), table,
                                   data_end=date(2026, 12, 18))
        assert out["status"] == "already_done" and alpaca.creds is None


def test_retry_after_open_does_nothing(tmp_path):
    table = FakeTable()
    out, _, alpaca = run_at(tmp_path, datetime(2026, 12, 21, 9, 31, tzinfo=NY), table)
    assert out["status"] == "not_signal_window" and alpaca.creds is None


def test_blocked_counts_as_done_but_stale_does_not(tmp_path):
    table = FakeTable()
    out, _, _ = run_at(tmp_path, FRI, table, ssm=FakeSSM("on"))
    assert out["status"] == "blocked"
    assert lam.signal_done(table, date(2026, 12, 18), "weekly")["status"] == "blocked"
    table2 = FakeTable()
    run_at(tmp_path, FRI, table2, data_end=date(2026, 12, 17))
    assert lam.signal_done(table2, date(2026, 12, 18), "weekly") is None


def test_non_yahoo_data_refused(tmp_path):
    deps, alpaca = make(tmp_path, FRI)

    def stooq_like(path):  # what an auto fallback to Stooq would have written
        p = write_csv(Path(path), True, end=date(2026, 12, 18))
        lines = p.read_text().splitlines()
        body = [",".join(l.split(",")[:3]) for l in lines[2:]]
        p.write_text("# REAL SPY daily history. Source: Stooq CSV export\nDate,Open,Close\n" + "\n".join(body[1:]) + "\n")
        return 0

    deps.fetch_data = stooq_like
    out = lam.handler({}, None, deps)
    assert out["status"] == "stale" and alpaca.creds is None
    assert "not from Yahoo" in deps.sns.messages[0]["message"]
    assert "RunProblem" in deps.cloudwatch.metrics


def test_default_fetch_uses_yahoo_only(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(lam.paper, "_refresh_data", lambda path, source="auto": calls.append(source) or 1)
    deps, alpaca = make(tmp_path, FRI)
    deps.fetch_data = None
    out = lam.handler({}, None, deps)
    assert calls == ["yahoo"] and out["status"] == "stale" and alpaca.creds is None
    assert "data refresh failed" in deps.sns.messages[0]["message"]


def test_download_script_honours_yahoo_only(tmp_path, monkeypatch):
    import test_download as td
    tried = []
    monkeypatch.setattr(td.dl, "from_yahoo", lambda start: tried.append("yahoo") or (_ for _ in ()).throw(OSError("down")))
    monkeypatch.setattr(td.dl, "from_stooq", lambda start: tried.append("stooq") or ([], "x"))
    assert td.dl.main([str(tmp_path / "x.csv"), "--source", "yahoo"]) == 1
    assert tried == ["yahoo"]


def test_audit_keys_include_run_id_so_concurrent_runs_cannot_collide():
    table = FakeTable()
    same_second = lambda: FRI
    a, b = lam.DynamoLog(table, "runaaaa", same_second), lam.DynamoLog(table, "runbbbb", same_second)
    for log in (a, b):
        log.write("start")
        log.write("signal", signal_date=date(2026, 12, 18))
    keys = [(i["pk"], i["sk"]) for i in table.items]
    assert len(keys) == len(set(keys)) == 6  # 4 audit + 2 signal, all distinct
    assert all(("runaaaa" in sk) or ("runbbbb" in sk) for _, sk in keys)


def test_audit_put_never_overwrites():
    table = FakeTable()
    log = lam.DynamoLog(table, "run1", lambda: FRI)
    log.write("start")
    log.seq = 0  # force the same key again
    with pytest.raises(ConditionalCheckFailedException):
        log.write("start")


def test_unknown_mode_rejected(tmp_path):
    deps, _ = make(tmp_path, FRI)
    with pytest.raises(lam.ConfigError):
        lam.handler({"mode": "live"}, None, deps)



# --------------------------------------------------------------------------- review fixes 2 (PR #3)

def test_unreadable_kill_switch_alerts_and_does_not_finish_week(tmp_path):
    table = FakeTable()
    out, deps, alpaca = run_at(tmp_path, FRI, table, ssm=FakeSSM(fail=True))
    assert out["status"] == "kill_switch_unreadable" and alpaca.submitted == []
    assert lam.signal_done(table, date(2026, 12, 18), "weekly") is None
    assert "RunProblem" in deps.cloudwatch.metrics
    assert "needs attention" in deps.sns.messages[0]["message"]
    assert "kill_switch_unreadable" in table.events()
    # pre-open check still flags the week
    assert check_at(tmp_path, MON_8AM, table)[0]["status"] == "missing"


def test_weekend_retry_after_unreadable_kill_switch_needs_fresh_off(tmp_path):
    table = FakeTable()
    run_at(tmp_path, FRI, table, ssm=FakeSSM(fail=True))
    sat = datetime(2026, 12, 19, 10, 15, tzinfo=NY)
    # still unreadable on Saturday: still no order, still not done
    out, _, alpaca = run_at(tmp_path, sat, table, ssm=FakeSSM(fail=True), data_end=date(2026, 12, 18))
    assert out["status"] == "kill_switch_unreadable" and alpaca.submitted == []
    # Sunday: a fresh read says "off" and every other check passes -> order once
    sun = datetime(2026, 12, 20, 10, 15, tzinfo=NY)
    out, _, alpaca = run_at(tmp_path, sun, table, ssm=FakeSSM("off"), data_end=date(2026, 12, 18))
    assert out["status"] == "submitted" and len(alpaca.submitted) == 1
    assert lam.signal_done(table, date(2026, 12, 18), "weekly")["status"] == "submitted"


def test_kill_switch_confirmed_on_still_finishes_week(tmp_path):
    table = FakeTable()
    out, deps, _ = run_at(tmp_path, FRI, table, ssm=FakeSSM("on"))
    assert out["status"] == "blocked"
    assert lam.signal_done(table, date(2026, 12, 18), "weekly")["status"] == "blocked"


def test_read_fails_then_value_read_on_is_deliberate_block(tmp_path):
    class Flaky(FakeSSM):
        def get_parameter(self, Name):
            self.reads += 1
            if self.reads == 1:
                raise RuntimeError("throttled")
            return {"Parameter": {"Name": Name, "Value": "on"}}

    ks = lam.SsmKillSwitch(Flaky(), "/k")
    assert ks() and ks.last_read_failed
    assert ks() and not ks.last_read_failed


@pytest.mark.parametrize("status", ["rejected", "canceled", "expired"])
def test_failed_weekly_order_needs_attention_and_is_not_replaced(tmp_path, status):
    cid = "paperpilot-SPY-2026-12-18-buy"
    alpaca = FakeAlpaca(cash=100_000.0, existing={cid: {"id": "o1", "status": status}})
    table = FakeTable()
    out, deps, _ = run_at(tmp_path, FRI, table, alpaca=alpaca)
    assert out["status"] == "refused" and alpaca.submitted == []
    assert lam.signal_done(table, date(2026, 12, 18), "weekly") is None
    assert f"was {status}" in deps.sns.messages[0]["message"]
    assert "needs attention" in deps.sns.messages[0]["message"]
    assert "RunProblem" in deps.cloudwatch.metrics
    # a weekend retry still does not place a replacement
    out, _, _ = run_at(tmp_path, datetime(2026, 12, 19, 10, 15, tzinfo=NY), table, alpaca=alpaca,
                       data_end=date(2026, 12, 18))
    assert out["status"] == "refused" and alpaca.submitted == []


@pytest.mark.parametrize("status", ["new", "accepted", "filled", "partially_filled"])
def test_live_or_filled_weekly_order_is_done(tmp_path, status):
    cid = "paperpilot-SPY-2026-12-18-buy"
    alpaca = FakeAlpaca(cash=100_000.0, existing={cid: {"id": "o1", "status": status}})
    table = FakeTable()
    out, _, _ = run_at(tmp_path, FRI, table, alpaca=alpaca)
    assert out["status"] == "no_order" and alpaca.submitted == []
    assert lam.signal_done(table, date(2026, 12, 18), "weekly")["status"] == "no_order"


# --------------------------------------------------------------------------- daily cadence

TUE = datetime(2026, 12, 15, 17, 15, tzinfo=NY)
WED = datetime(2026, 12, 16, 17, 15, tzinfo=NY)


def daily_run(tmp_path, now, table, alpaca=None, **kw):
    deps, alpaca = make(tmp_path, now, table=table, alpaca=alpaca, env=DAILY_ENV, **kw)
    return lam.handler({"mode": "trade"}, None, deps), deps, alpaca


def daily_check(tmp_path, now, table):
    deps, _ = make(tmp_path, now, table=table, env=DAILY_ENV)
    return lam.handler({"mode": "check"}, None, deps), deps


def test_default_cadence_is_daily():
    env = {k: v for k, v in ENV.items() if k != "CADENCE"}
    assert lam.lambda_cadence(env) == "daily"
    with pytest.raises(lam.ConfigError):
        lam.lambda_cadence({**ENV, "CADENCE": "hourly"})


def test_bad_cadence_env_fails_loudly(tmp_path):
    deps, alpaca = make(tmp_path, WED, env={**ENV, "CADENCE": "hourly"})
    with pytest.raises(lam.ConfigError):
        lam.handler({}, None, deps)
    assert alpaca.submitted == [] and "FAILED" in deps.sns.messages[0]["subject"]


@pytest.mark.parametrize("now, inside, last", [
    (datetime(2026, 12, 14, 17, 15, tzinfo=NY), True, date(2026, 12, 14)),   # Monday
    (WED, True, date(2026, 12, 16)),                                         # midweek
    (datetime(2026, 12, 16, 15, 0, tzinfo=NY), False, date(2026, 12, 15)),   # before the close: open passed
    (datetime(2026, 12, 17, 7, 15, tzinfo=NY), True, date(2026, 12, 16)),    # pre-open retry
    (datetime(2026, 12, 17, 9, 31, tzinfo=NY), False, date(2026, 12, 16)),   # after the open
    (datetime(2026, 12, 19, 7, 15, tzinfo=NY), True, date(2026, 12, 18)),    # Saturday retry of Friday
    (datetime(2026, 11, 26, 17, 15, tzinfo=NY), True, date(2026, 11, 25)),   # Thanksgiving: Wednesday's signal
    (datetime(2026, 11, 27, 17, 15, tzinfo=NY), True, date(2026, 11, 27)),   # early close (13:00) Friday
])
def test_daily_signal_window(now, inside, last):
    got_inside, got_last, _ = lam.in_signal_window(now, cadence="daily")
    assert got_inside is inside and got_last == last


def test_daily_runs_every_session_with_per_day_order_ids(tmp_path):
    table = FakeTable()
    # Tuesday: cash -> buy.  Wednesday: still above the average, already long -> no order.
    alpaca = FakeAlpaca(cash=100_000.0)
    out, deps, _ = daily_run(tmp_path, TUE, table, alpaca=alpaca)
    assert out["status"] == "submitted" and out["signal_date"] == "2026-12-15"
    assert alpaca.submitted[0]["client_order_id"] == "paperpilot-SPY-2026-12-15-buy"
    assert alpaca.submitted[0]["notional"] == "500.00"
    assert "daily signal 2026-12-15" in deps.sns.messages[0]["subject"]
    alpaca.positions = [{"symbol": "SPY", "qty": "0.75", "side": "long"}]
    out, _, _ = daily_run(tmp_path, WED, table, alpaca=alpaca)
    assert out["status"] == "no_order" and len(alpaca.submitted) == 1
    done = {i["sk"]: i["status"] for i in table.items if i["pk"] == "DAYDONE"}
    assert done == {"2026-12-15": "submitted", "2026-12-16": "no_order"}
    assert not any(i["pk"] == "WEEKDONE" for i in table.items)
    # Wednesday's signal flips to cash -> a separate, per-day sell order.
    held = FakeAlpaca(positions=[{"symbol": "SPY", "qty": "0.75", "side": "long"}])
    out, _, _ = daily_run(tmp_path, WED, FakeTable(), alpaca=held, rising=False)
    assert held.submitted[0]["client_order_id"] == "paperpilot-SPY-2026-12-16-sell"


def test_daily_pre_open_retry_runs_after_failed_evening(tmp_path):
    table = FakeTable()
    out, _, alpaca = daily_run(tmp_path, WED, table, fetch_ok=False)  # Yahoo down at 17:15
    assert out["status"] == "stale" and alpaca.submitted == []
    assert daily_check(tmp_path, datetime(2026, 12, 17, 6, 0, tzinfo=NY), table)[0]["status"] == "missing"
    retry = datetime(2026, 12, 17, 7, 15, tzinfo=NY)
    out, _, alpaca = daily_run(tmp_path, retry, table, data_end=date(2026, 12, 16))
    assert out["status"] == "submitted" and alpaca.submitted[0]["client_order_id"] == "paperpilot-SPY-2026-12-16-buy"
    out, _, again = daily_run(tmp_path, retry, table, data_end=date(2026, 12, 16))
    assert out["status"] == "already_done" and again.creds is None
    out, deps = daily_check(tmp_path, datetime(2026, 12, 17, 8, 0, tzinfo=NY), table)
    assert out["status"] == "ok" and deps.sns.messages == []


def test_daily_pre_open_retry_skips_when_evening_run_succeeded(tmp_path):
    table = FakeTable()
    assert daily_run(tmp_path, WED, table)[0]["status"] == "submitted"
    out, deps, alpaca = daily_run(tmp_path, datetime(2026, 12, 17, 7, 15, tzinfo=NY), table,
                                  data_end=date(2026, 12, 16))
    assert out["status"] == "already_done" and alpaca.creds is None and deps.sns.messages == []


def test_daily_holiday_run_is_quiet(tmp_path):
    # Thanksgiving 17:15: latest completed session is Wednesday, already done.
    table = FakeTable()
    wed = datetime(2026, 11, 25, 17, 15, tzinfo=NY)
    assert daily_run(tmp_path, wed, table)[0]["status"] == "submitted"
    out, deps, alpaca = daily_run(tmp_path, datetime(2026, 11, 26, 17, 15, tzinfo=NY), table,
                                  data_end=date(2026, 11, 25))
    assert out["status"] == "already_done" and alpaca.creds is None
    assert deps.cloudwatch.metrics == ["RunCompleted"]


def test_daily_early_close_trades_after_close(tmp_path):
    out, _, alpaca = daily_run(tmp_path, datetime(2026, 11, 27, 17, 15, tzinfo=NY), FakeTable())
    assert out["status"] == "submitted" and out["signal_date"] == "2026-11-27"
    assert alpaca.submitted[0]["client_order_id"] == "paperpilot-SPY-2026-11-27-buy"


def test_daily_check_runs_every_trading_day(tmp_path):
    # No run recorded for Tuesday's close: Wednesday 08:00 alerts (not just Mondays).
    out, deps = daily_check(tmp_path, datetime(2026, 12, 16, 8, 0, tzinfo=NY), FakeTable())
    assert out == {"status": "missing", "signal_date": "2026-12-15", "next_session": "2026-12-16"}
    assert "MISSED daily run" in deps.sns.messages[0]["subject"]
    assert deps.cloudwatch.metrics == ["SignalRunMissing"]


def test_daily_kill_switch_and_paper_checks_unchanged(tmp_path):
    deps, alpaca = make(tmp_path, WED, env=DAILY_ENV, ssm=FakeSSM("on"))
    assert lam.handler({}, None, deps)["status"] == "blocked" and alpaca.submitted == []
    deps, alpaca = make(tmp_path, WED, env={**DAILY_ENV, "APCA_API_BASE_URL": "https://api.alpaca.markets"})
    assert lam.handler({}, None, deps)["status"] == "config" and alpaca.submitted == []
    deps, alpaca = make(tmp_path, WED, env=DAILY_ENV, alpaca=FakeAlpaca(account_number="123"))
    assert lam.handler({}, None, deps)["status"] == "config" and alpaca.submitted == []


def test_failed_daily_order_is_not_replaced_the_same_day(tmp_path):
    cid = "paperpilot-SPY-2026-12-16-buy"
    alpaca = FakeAlpaca(existing={cid: {"id": "x", "status": "rejected", "client_order_id": cid}})
    table = FakeTable()
    out, _, _ = daily_run(tmp_path, WED, table, alpaca=alpaca)
    assert out["status"] == "refused" and alpaca.submitted == []
    assert lam.signal_done(table, date(2026, 12, 16)) is None


# --------------------------------------------------------------------------- cutover + holiday checks (PR #6 review)

FRI_WEEKLY = datetime(2026, 12, 18, 17, 15, tzinfo=NY)
MON_RETRY = datetime(2026, 12, 21, 7, 15, tzinfo=NY)


@pytest.mark.parametrize("ssm, rising, status", [(FakeSSM("on"), True, "blocked"), (FakeSSM("off"), False, "no_order")])
def test_cutover_weekly_done_counts_for_daily(tmp_path, ssm, rising, status):
    # Weekly Friday run finishes (kill switch stop, or no order needed) -> WEEKDONE.
    table = FakeTable()
    out, _, alpaca = run_at(tmp_path, FRI_WEEKLY, table, ssm=ssm, rising=rising)
    assert out["status"] == status and alpaca.submitted == []
    # Switch to daily; Monday 07:15 retry with the kill switch off must not re-decide Friday.
    out, deps, alpaca = daily_run(tmp_path, MON_RETRY, table, ssm=FakeSSM("off"), data_end=date(2026, 12, 18))
    assert out == {"status": "already_done", "signal_date": "2026-12-18", "previous": status}
    assert alpaca.creds is None and alpaca.submitted == [] and deps.sns.messages == []
    assert not any(i["pk"] == "DAYDONE" for i in table.items)
    # ...and the Monday 08:00 daily check sees it as done.
    out, deps = daily_check(tmp_path, datetime(2026, 12, 21, 8, 0, tzinfo=NY), table)
    assert out["status"] == "ok" and deps.sns.messages == []


def test_cutover_daily_done_counts_for_weekly(tmp_path):
    table = FakeTable()
    assert daily_run(tmp_path, FRI_WEEKLY, table, ssm=FakeSSM("on"))[0]["status"] == "blocked"
    out, _, alpaca = run_at(tmp_path, MON_RETRY, table, data_end=date(2026, 12, 18))
    assert out["status"] == "already_done" and alpaca.submitted == []


def test_unfinished_weekly_run_does_not_block_daily(tmp_path):
    # A weekly run that failed (stale) wrote no done record: daily may still act.
    table = FakeTable()
    assert run_at(tmp_path, FRI_WEEKLY, table, fetch_ok=False)[0]["status"] == "stale"
    out, _, alpaca = daily_run(tmp_path, MON_RETRY, table, data_end=date(2026, 12, 18))
    assert out["status"] == "submitted" and len(alpaca.submitted) == 1


@pytest.mark.parametrize("holiday_8am, signal, target", [
    (datetime(2026, 11, 26, 8, 0, tzinfo=NY), "2026-11-25", date(2026, 11, 27)),  # Thanksgiving
    (datetime(2026, 12, 25, 8, 0, tzinfo=NY), "2026-12-24", date(2026, 12, 28)),  # Christmas (Friday)
])
def test_daily_check_on_holiday_waits_for_target_day(tmp_path, holiday_8am, signal, target):
    table = FakeTable()  # the signal's run is missing
    out, deps = daily_check(tmp_path, holiday_8am, table)
    assert out == {"status": "not_due", "signal_date": signal, "next_session": str(target)}
    assert deps.sns.messages == [] and deps.cloudwatch.metrics == []
    # On the targeted day's morning it alerts, once.
    out, deps = daily_check(tmp_path, datetime.combine(target, datetime.min.time(), NY).replace(hour=8), table)
    assert out["status"] == "missing" and out["signal_date"] == signal
    assert len(deps.sns.messages) == 1 and deps.cloudwatch.metrics == ["SignalRunMissing"]


def test_weekly_check_on_good_friday_waits_for_monday(tmp_path):
    table = FakeTable()
    out, deps = check_at(tmp_path, datetime(2026, 4, 3, 8, 0, tzinfo=NY), table)  # Good Friday
    assert out["status"] == "not_due" and deps.sns.messages == []
    out, _ = check_at(tmp_path, datetime(2026, 4, 6, 8, 0, tzinfo=NY), table)
    assert out["status"] == "missing" and out["signal_date"] == "2026-04-02"
