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
    def __init__(self, key=FAKE_KEY, secret=FAKE_SECRET, raw=None):
        self.raw = raw if raw is not None else json.dumps(
            {"APCA_API_KEY_ID": key, "APCA_API_SECRET_KEY": secret})

    def get_secret_value(self, SecretId):
        return {"SecretString": self.raw}


class FakeTable:
    def __init__(self, fail=False):
        self.items: list[dict] = []
        self.fail = fail

    def put_item(self, Item):
        if self.fail:
            raise RuntimeError("DynamoDB unavailable")
        self.items.append(Item)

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
}


def make(tmp_path, now, *, rising=True, data_end=None, alpaca=None, ssm=None, secrets=None,
         env=None, table=None, fetch_ok=True):
    alpaca = alpaca if alpaca is not None else FakeAlpaca(cash=100_000.0)
    end = data_end or now.astimezone(NY).date()

    def fetch(path):
        if not fetch_ok:
            return 1
        write_csv(Path(path), rising, end=end)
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
    assert lam.in_signal_window(now)[0] is inside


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
    assert {(i["pk"], i["sk"]) for i in deps.table.items if i["pk"] in ("SIGNAL", "ORDER")} == {
        ("SIGNAL", "2026-12-24"), ("ORDER", "paperpilot-SPY-2026-12-24-buy")}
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

@pytest.mark.parametrize("ssm", [FakeSSM("on"), FakeSSM("ON "), FakeSSM(""), FakeSSM(fail=True)])
def test_kill_switch_blocks_and_fails_closed(tmp_path, ssm):
    deps, alpaca = make(tmp_path, FRI, ssm=ssm)
    out = lam.handler({}, None, deps)
    assert out["status"] == "blocked" and alpaca.submitted == []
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
