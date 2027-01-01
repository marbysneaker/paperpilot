"""Offline failure-budget tests; no AWS, broker, credentials or network."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from threading import Barrier, Lock, local

import pytest

from paperpilot.failure_alerts import FailureAlerts, exception_category
from paperpilot import aws_lambda
from paperpilot.intraday import aws_worker
from test_aws_lambda import make, FakeSecrets, FRI
from test_intraday_aws_worker import FakeSecrets as IntradaySecrets, FakeCW, FakeTable


class ConditionalFailure(Exception):
    response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class BudgetTable:
    def __init__(self):
        self.items = {}
        self.lock = Lock()
        self.fail = False
        self.ambiguous = False

    def get_item(self, Key, ConsistentRead):
        assert ConsistentRead is True
        with self.lock:
            if self.fail:
                raise RuntimeError("read failed SECRET-NEVER-LOG")
            item = self.items.get(Key["pk"])
            return {"Item": dict(item)} if item else {}

    def put_item(self, Item, ConditionExpression, ExpressionAttributeValues=None):
        with self.lock:
            old = self.items.get(Item["pk"])
            if ConditionExpression == "attribute_not_exists(pk)":
                if old:
                    raise ConditionalFailure()
            else:
                assert ConditionExpression == "revision = :rev"
                if not old or old["revision"] != ExpressionAttributeValues[":rev"]:
                    raise ConditionalFailure()
            self.items[Item["pk"]] = dict(Item)
            if self.ambiguous:
                raise RuntimeError("write reply was lost")

    def state(self):
        return json.loads(list(self.items.values())[-1]["state"])


class Clock:
    now = datetime(2027, 1, 4, 14, 45, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


def setup():
    clock = Clock()
    table = BudgetTable()
    messages, metric = [], []
    return clock, table, messages, metric


def router(clock, table, messages, metric):
    return FailureAlerts(table, lambda s, m: messages.append((s, m)), metric.append, clock)


def test_400_concurrent_cold_starts_shared_cap_and_reserved_capacity():
    clock, table, messages, metric = setup()
    routine_categories = ["config", "broker", "stale", "refused", "unexpected", "missing_expected_account"]
    critical_categories = ["stop_missing", "position_unknown", "cancel_unknown", "overnight_exposure", "exit_uncertain"]
    tasks = [(("daily" if i % 2 else "intraday"), "trade" if i % 2 else "monitor",
              routine_categories[i % len(routine_categories)], False) for i in range(400)]
    def run(t):
        w, mode, c, critical = t
        return router(clock, table, messages, metric).report(w, mode, c, critical=critical)
    # Fill distinct routine slots first so the concurrency stress concerns
    # contention, not scheduling luck; then 400 simultaneous cold-start attempts.
    for t in tasks[:5]:
        run(t)
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(run, tasks))
    # The reserved critical slots are still available after the burst.
    for c in critical_categories:
        run(("intraday", "flat_check", c, True))
    state = table.state()
    assert state["routine"] == 5
    assert state["critical"] == 4
    assert state["summary"] == 1
    assert len(messages) == 10
    # CAS exhaustion is fail-closed and separately observable, never an
    # unrecorded email attempt. The exact transport count is still bounded.
    assert state["suppressed"] + metric.count("FailureAlertBudgetUnavailable") == 410 - 9
    assert sum("budget reached" in subject for subject, _ in messages) == 1
    assert "FailureAlertSuppressed" in metric


def test_dedup_reminder_recovery_and_rollover():
    clock, table, messages, metrics = setup()
    first = router(clock, table, messages, metrics)
    assert first.report("intraday", "monitor", "config") == "failure"
    assert router(clock, table, messages, metrics).report("intraday", "monitor", "config") == "suppressed"
    assert len(messages) == 1
    clock.now += timedelta(minutes=59)
    assert first.report("intraday", "monitor", "config") == "suppressed"
    clock.now += timedelta(minutes=1)
    assert first.report("intraday", "monitor", "config") == "failure"
    first.recover("intraday", "monitor")
    assert first.report("intraday", "monitor", "config") == "failure"
    assert table.state()["routine"] == 3
    # UTC midnight isn't a New York day boundary.
    clock.now = datetime(2027, 1, 5, 0, 1, tzinfo=timezone.utc)
    first.report("daily", "trade", "config")
    assert len(table.items) == 1
    clock.now = datetime(2027, 1, 5, 5, 1, tzinfo=timezone.utc)
    first.report("daily", "trade", "config")
    assert len(table.items) == 2
    assert table.state()["routine"] == 1
    assert list(table.items.values())[-1]["expires_at"] > int(clock.now.timestamp())


def test_publish_and_ambiguous_reservation_never_retried_or_refunded(capsys):
    clock, table, messages, metrics = setup()
    def publish(s, m):
        messages.append((s, m))
        raise RuntimeError("secret token in unexpected response")
    a = FailureAlerts(table, publish, metrics.append, clock)
    assert a.report("daily", "trade", "config") == "publish_failed"
    assert a.report("daily", "trade", "config") == "suppressed"
    assert len(messages) == 1 and table.state()["routine"] == 1
    table.ambiguous = True
    assert a.report("intraday", "monitor", "broker") == "budget_unavailable"
    assert len(messages) == 1 and table.state()["routine"] == 2
    table.ambiguous = False
    assert a.report("intraday", "monitor", "broker") == "suppressed"
    table.fail = True
    assert a.report("intraday", "exit", "exit_uncertain", critical=True) == "budget_unavailable"
    assert len(messages) == 1
    captured = capsys.readouterr().out
    assert "SECRET-NEVER-LOG" not in captured
    assert "secret token" not in captured
    assert "FailureAlertBudgetUnavailable" in metrics


def test_invalid_untrusted_fingerprint_and_low_time(capsys):
    clock, table, messages, metrics = setup()
    a = router(clock, table, messages, metrics)
    assert a.report("daily", "token=SECRET", "raw-SECRET") == "failure"
    assert "SECRET" not in capsys.readouterr().out
    assert "SECRET" not in json.dumps(messages)
    assert "SECRET" not in json.dumps(table.items)
    assert set(table.state()["incidents"]) == {"daily:unknown:unexpected"}
    b = FailureAlerts(table, lambda s,m: messages.append((s,m)), metrics.append, clock, time_left=lambda: 2)
    assert b.report("intraday", "exit", "exit_uncertain", critical=True) == "budget_unavailable"
    assert len(messages) == 1


def test_daily_and_pre_broker_intraday_share_budget(tmp_path, monkeypatch, capsys):
    clock, table, messages, metrics = setup()
    clock.now = FRI
    deps, broker = make(tmp_path, FRI, secrets=FakeSecrets(account=None))
    deps.failure_alerts = router(clock, table, messages, metrics)
    outcome = aws_lambda.handler({}, None, deps)
    assert outcome["status"] == "config"
    assert broker.submitted == []
    assert table.state()["routine"] == 1
    class SNS:
        def publish(self, TopicArn, Subject, Message):
            messages.append((Subject, Message))
    monkeypatch.setenv("APCA_API_BASE_URL", "https://paper-api.alpaca.markets")
    monkeypatch.setenv("SECRET_ID", "test")
    monkeypatch.setenv("TOPIC_ARN", "arn:paper:test")
    original = aws_worker._failure_alerts
    monkeypatch.setattr(aws_worker, "_failure_alerts", lambda env, aws, clock=None, context=None:
                        original(env, aws, clock=lambda: FRI, context=context))
    aws = {"ssm": None, "secrets": IntradaySecrets(account=None), "table": FakeTable(),
           "sns": SNS(), "cloudwatch": FakeCW(), "failure_table": table, "failure_sns": SNS()}
    for _ in range(205):
        with pytest.raises(aws_lambda.ConfigError):
            aws_worker.handler({"mode": "monitor"}, None, aws=aws)
    assert len(messages) == 2
    assert table.state()["routine"] == 2
    assert table.state()["suppressed"] == 204
    assert aws["cloudwatch"].names.count("WorkerProblem") == 205
    logs = capsys.readouterr().out
    assert "SECRETTEST" not in logs and "PKTEST" not in logs
    assert "missing_expected_account" in logs
    assert exception_category(aws_lambda.ConfigError("secret test is missing EXPECTED_ACCOUNT")) == "missing_expected_account"


def test_protective_exit_and_reconciliation_unchanged_when_budget_unavailable():
    from test_intraday_live import DAY, breakout, make as make_live, run
    deps, clock, broker, _, store, alerts, metrics = make_live(bars_after=breakout(at_minute=0))
    table = BudgetTable()
    table.fail = True
    a = FailureAlerts(table, lambda *_: pytest.fail("failure publish without reservation"),
                      metrics.append, clock)
    deps.failure_report = lambda mode, category, critical: a.report("intraday", mode, category, critical=critical)
    deps.failure_recover = lambda mode: a.recover("intraday", mode)
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "exited"
    assert run(deps, clock, "flat_check", DAY, 16, 10)["status"] == "flat"
    assert store.states[DAY]["outcome"] == "exited"
    assert not store.locks
    assert any(o["side"] == "sell" for o in broker.submitted)
    assert "FailureAlertBudgetUnavailable" in metrics


def test_critical_suppression_keeps_failure_audit_and_no_false_flat():
    from test_intraday_live import DAY, breakout, make as make_live, run
    deps, clock, broker, _, store, alerts, metrics = make_live(bars_after=breakout(at_minute=0))
    table = BudgetTable()
    messages = []
    a = FailureAlerts(table, lambda s, m: messages.append((s, m)), metrics.append, clock)
    deps.failure_report = lambda mode, category, critical: a.report("intraday", mode, category, critical=critical)
    deps.failure_recover = lambda mode: a.recover("intraday", mode)
    run(deps, clock, "scan", DAY, 9, 45)
    for c in ["stop_missing", "position_unknown", "cancel_unknown", "overnight_exposure"]:
        a.report("intraday", "flat_check", c, critical=True)
    broker.raise_before_submit = True
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.raise_before_submit = False
    broker.positions["SPY"] = 5.0  # external exposure not ours
    run(deps, clock, "monitor", DAY, 10, 0)
    run(deps, clock, "exit", DAY, 15, 55)
    out = run(deps, clock, "flat_check", DAY, 16, 10)
    assert out["status"] == "unknown_exposure"
    assert broker.positions["SPY"] == 5.0 and broker.submitted == []
    assert "FlatCheckExposure" in metrics and "WorkerProblem" in metrics
    assert any(e["event"] == "problem" for e in store.audits)
    assert table.state()["critical"] == 4
    assert table.state()["suppressed"] > 0


def test_two_workers_racing_same_fingerprint_reserve_only_once():
    clock, _, messages, metrics = setup()
    barrier = Barrier(2)
    seen = local()
    class RacingTable(BudgetTable):
        def get_item(self, Key, ConsistentRead):
            item = super().get_item(Key, ConsistentRead)
            if not getattr(seen, "read", False):
                seen.read = True
                barrier.wait(timeout=4)
            return item
    table = RacingTable()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: router(clock, table, messages, metrics).report(
            "intraday", "monitor", "config"), range(2)))
    assert sorted(results) == ["failure", "suppressed"]
    assert len(messages) == 1 and table.state()["routine"] == 1
    assert table.state()["suppressed"] == 1
