"""PP-5 Lambda wiring with fake AWS clients (no AWS, no Alpaca, no network)."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from paperpilot.alpaca import PaperOnlyError
from paperpilot.aws_lambda import ConfigError
from paperpilot.intraday import aws_worker, live
from test_intraday_live import DAY, breakout, make, run, utc


class CondFailed(Exception):
    pass


class FakeTable:
    """Evaluates exactly the condition expressions DynamoStore uses."""

    def __init__(self):
        self.items: dict[tuple, dict] = {}

    def get_item(self, Key, ConsistentRead=False):
        item = self.items.get((Key["pk"], Key["sk"]))
        return {"Item": dict(item)} if item else {}

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeValues=None, ExpressionAttributeNames=None):
        key = (Item["pk"], Item["sk"])
        cur = self.items.get(key)
        vals = ExpressionAttributeValues or {}
        ok = {
            None: lambda: True,
            "attribute_not_exists(pk)": lambda: cur is None,
            "version = :v": lambda: cur is not None and cur.get("version") == vals.get(":v"),
            "attribute_not_exists(pk) OR expires < :now OR #o = :me":
                lambda: cur is None or cur["expires"] < vals[":now"] or cur["owner"] == vals[":me"],
        }[ConditionExpression]()
        if not ok:
            raise CondFailed("ConditionalCheckFailedException")
        self.items[key] = dict(Item)

    def delete_item(self, Key, ConditionExpression, ExpressionAttributeNames, ExpressionAttributeValues):
        cur = self.items.get((Key["pk"], Key["sk"]))
        if cur is None or cur["owner"] != ExpressionAttributeValues[":me"]:
            raise CondFailed("ConditionalCheckFailedException")
        del self.items[(Key["pk"], Key["sk"])]


class FakeSNS:
    def __init__(self):
        self.sent = []

    def publish(self, TopicArn, Subject, Message):
        self.sent.append((Subject, Message))


class FakeCW:
    def __init__(self):
        self.names = []

    def put_metric_data(self, Namespace, MetricData):
        assert Namespace == "PaperPilotIntraday"
        self.names += [m["MetricName"] for m in MetricData]


class FakeSecrets:
    def __init__(self, key="PKTEST", secret="SECRETTEST", account="PA1234", raw=None):
        payload = {"APCA_API_KEY_ID": key, "APCA_API_SECRET_KEY": secret}
        if account is not None:
            payload["EXPECTED_ACCOUNT"] = account
        self.raw = raw if raw is not None else json.dumps(payload)
        self.reads = 0

    def get_secret_value(self, SecretId):
        self.reads += 1
        return {"SecretString": self.raw}


ENV = {"APCA_API_BASE_URL": "https://paper-api.alpaca.markets", "SECRET_ID": "s", "KILL_SWITCH_PARAM": "/k",
       "TABLE_NAME": "t", "TOPIC_ARN": "arn:topic", "BUDGET": "500", "LOSS_LIMIT": "25"}


def test_store_state_versions_and_lock():
    t = FakeTable()
    s = aws_worker.DynamoStore(t, lambda: utc(DAY, 10, 0))
    assert s.get_state(DAY) is None
    s.put_state(DAY, {"version": 1, "phase": "watching", "or_high": 100.5}, expected_version=0)
    assert s.get_state(DAY)["or_high"] == 100.5
    with pytest.raises(CondFailed):
        s.put_state(DAY, {"version": 1}, expected_version=0)   # a second scan can't overwrite
    s.put_state(DAY, {"version": 2}, expected_version=1)
    with pytest.raises(CondFailed):
        s.put_state(DAY, {"version": 2}, expected_version=1)   # stale writer loses
    now = utc(DAY, 10, 0)
    assert s.acquire_lock(DAY, "a", now, live.LOCK_TTL)
    assert not s.acquire_lock(DAY, "b", now + timedelta(seconds=10), live.LOCK_TTL)
    assert s.acquire_lock(DAY, "b", now + timedelta(seconds=60), live.LOCK_TTL)  # expired
    s.release_lock(DAY, "a")  # not the owner: no effect
    assert not s.acquire_lock(DAY, "c", now + timedelta(seconds=61), live.LOCK_TTL)
    s.release_lock(DAY, "b")
    assert s.acquire_lock(DAY, "c", now + timedelta(seconds=61), live.LOCK_TTL)


def test_full_day_through_dynamo_store_and_audit():
    deps, clock, broker, *_ = make(bars_after=breakout(at_minute=0))
    table = FakeTable()
    deps.store = aws_worker.DynamoStore(table, clock)
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "exited"
    assert run(deps, clock, "flat_check", DAY, 16, 10)["status"] == "flat"
    orders = sorted(sk for pk, sk in table.items if pk == "INTRAORDER")
    assert orders == ["paperpilot-intra-2026-12-22-SPY-entry", "paperpilot-intra-2026-12-22-SPY-exit",
                      "paperpilot-intra-2026-12-22-SPY-stop"]
    assert not any(sk == "LOCK" for _, sk in table.items)
    assert json.loads(table.items[(f"INTRA#{DAY}", "STATE")]["state"])["outcome"] == "exited"


def test_build_deps_is_paper_only_and_reads_config():
    secrets = FakeSecrets()
    aws = {"ssm": None, "secrets": secrets, "table": FakeTable(), "sns": FakeSNS(), "cloudwatch": FakeCW()}
    deps = aws_worker.build_deps(ENV, aws)
    assert secrets.reads == 1  # keys and expected account come from one fetch
    assert deps.broker.base_url == "https://paper-api.alpaca.markets"
    assert (deps.config.budget, deps.config.loss_limit, deps.config.expected_account) == (500.0, 25.0, "PA1234")
    with pytest.raises(PaperOnlyError):
        aws_worker.build_deps(ENV | {"APCA_API_BASE_URL": "https://api.alpaca.markets"}, aws)
    with pytest.raises(ConfigError):
        aws_worker.build_deps(ENV, aws | {"secrets": FakeSecrets("REPLACE_ME", "REPLACE_ME")})
    with pytest.raises(ConfigError):
        aws_worker.build_deps(ENV | {"LOSS_LIMIT": "600"}, aws)
    with pytest.raises(ConfigError):  # the $500 paper account number is required in the secret
        aws_worker.build_deps(ENV, aws | {"secrets": FakeSecrets(account=None)})
    # A leftover Lambda EXPECTED_ACCOUNT setting is ignored; the secret is the source of truth.
    deps = aws_worker.build_deps(ENV | {"EXPECTED_ACCOUNT": "PA9999"}, aws | {"secrets": FakeSecrets()})
    assert deps.config.expected_account == "PA1234"
    assert "SECRETTEST" not in repr(deps.broker.__dict__.get("_creds", ""))


@pytest.mark.parametrize("account", [None, "", "   ", "123456", "pa1234", "PA 1234", 1234])
def test_expected_account_missing_or_invalid_fails_closed(account):
    secrets = FakeSecrets(account=account) if account is None or isinstance(account, str) else FakeSecrets(
        raw=json.dumps({"APCA_API_KEY_ID": "PKTEST", "APCA_API_SECRET_KEY": "SECRETTEST",
                        "EXPECTED_ACCOUNT": account}))
    aws = {"ssm": None, "secrets": secrets, "table": FakeTable(), "sns": FakeSNS(), "cloudwatch": FakeCW()}
    with pytest.raises(ConfigError) as caught:
        aws_worker.build_deps(ENV, aws)
    message = str(caught.value)
    assert "SECRETTEST" not in message and "PKTEST" not in message
    if isinstance(account, str) and account:
        assert account not in message


def test_secret_account_mismatch_is_refused_before_orders():
    secrets = FakeSecrets(account="PA9999")
    aws = {"ssm": None, "secrets": secrets, "table": FakeTable(), "sns": FakeSNS(), "cloudwatch": FakeCW()}
    deps = aws_worker.build_deps(ENV, aws)
    assert deps.config.expected_account == "PA9999"
    deps_live, clock, broker, *_ = make()
    broker.account["account_number"] = "PA1234"
    deps_live.config = deps.config
    assert run(deps_live, clock, "scan", DAY, 9, 45)["status"] == "error"
    assert broker.submitted == []


def test_fallback_pick_env_switch():
    # The paper worker defaults to the fallback pick (marby, Dec 29); "off" still turns it off.
    assert aws_worker.PAPER_FALLBACK_DEFAULT == "on"
    assert aws_worker.config_from_env(ENV, "PA1234").fallback_pick is True
    assert aws_worker.config_from_env(ENV | {"FALLBACK_PICK": "on"}, "PA1234").fallback_pick is True
    assert aws_worker.config_from_env(ENV | {"FALLBACK_PICK": " OFF "}, "PA1234").fallback_pick is False
    with pytest.raises(ConfigError):
        aws_worker.config_from_env(ENV | {"FALLBACK_PICK": "yes"}, "PA1234")


def test_fallback_pick_type_reaches_dynamo_state_and_order_records():
    deps, clock, broker, *_ = make(or_vol={"SPY": 120_000.0, "NVDA": 110_000.0}, bars_after=breakout(at_minute=0),
                                   config=live.WorkerConfig(watchlist=("SPY", "NVDA"), data_wait=timedelta(seconds=4),
                                                            expected_account="PA1234", fallback_pick=True))
    table = FakeTable()
    deps.store = aws_worker.DynamoStore(table, clock)
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "exited"
    assert json.loads(table.items[(f"INTRA#{DAY}", "STATE")]["state"])["pick_type"] == "fallback"
    orders = [v for (pk, _), v in table.items.items() if pk == "INTRAORDER"]
    assert len(orders) == 3 and all(o["pick_type"] == "fallback" for o in orders)


def test_handler_alerts_and_reraises_unexpected_errors():
    deps, clock, broker, *_, alerts, metrics = make()

    def boom(*a, **k):
        raise RuntimeError("table unavailable")
    deps.store.get_state = boom
    clock.t = utc(DAY, 10, 0, 2)
    with pytest.raises(RuntimeError):
        aws_worker.handler(live.WORKFLOW and {"workflow": live.WORKFLOW, "mode": "missed_scan",
                                              "scheduled_at": "2026-12-22T15:00:00Z"}, None, deps=deps)
    assert "WorkerProblem" in metrics and "FAILED" in alerts[-1][0]
    assert deps.store.locks == {}  # lock released even on failure
