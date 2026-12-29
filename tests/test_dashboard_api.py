"""Dashboard API tests. AWS is faked; the fakes fail loudly on any write call."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from paperpilot.dashboard import api

NOW = datetime(2026, 12, 25, 18, 0, tzinfo=timezone.utc)  # Christmas: market closed
ENV = {
    "DAILY_KILL_SWITCH_PARAM": "/paperpilot/kill-switch",
    "INTRADAY_KILL_SWITCH_PARAM": "/paperpilot/intraday/kill-switch",
    "SESSIONS": "3",
}


class ReadOnlyTable:
    """Answers get_item and query from a dict of {pk: [items]}; any other call fails the test."""

    def __init__(self, partitions=None):
        self.partitions = partitions or {}
        self.calls = []

    def get_item(self, Key):
        self.calls.append(("get_item", Key))
        for item in self.partitions.get(Key["pk"], []):
            if item["sk"] == Key["sk"]:
                return {"Item": item}
        return {}

    def query(self, KeyConditionExpression, ExpressionAttributeValues, ExclusiveStartKey=None):
        self.calls.append(("query", ExpressionAttributeValues[":pk"]))
        items = self.partitions.get(ExpressionAttributeValues[":pk"], [])
        if ExclusiveStartKey is None and len(items) > 1:  # force one page break
            return {"Items": items[:1], "LastEvaluatedKey": {"pk": "x"}}
        return {"Items": items[1:] if ExclusiveStartKey else items}

    def __getattr__(self, name):
        raise AssertionError(f"dashboard called {name} on a table")


class FakeSSM:
    def __init__(self, values, fail=()):
        self.values, self.fail = values, set(fail)

    def get_parameter(self, Name):
        if Name in self.fail:
            raise PermissionError("AccessDenied for arn:aws:ssm:us-west-2:123456789012:parameter/x")
        return {"Parameter": {"Name": Name, "Value": self.values[Name],
                              "LastModifiedDate": datetime(2026, 12, 20, tzinfo=timezone.utc)}}

    def __getattr__(self, name):
        raise AssertionError(f"dashboard called ssm.{name}")


class FakeCloudWatch:
    def __init__(self, pages):
        self.pages = pages

    def describe_alarms(self, **kwargs):
        assert kwargs["AlarmNamePrefix"] == "PaperPilot"
        return self.pages[1] if kwargs.get("NextToken") else self.pages[0]

    def __getattr__(self, name):
        raise AssertionError(f"dashboard called cloudwatch.{name}")


def audit(ts, run, seq, event, **data):
    return {"pk": f"AUDIT#{ts[:10]}", "sk": f"{ts}#{run}#{seq:03d}#{event}", "event": event, "ts": ts,
            "run_id": run, **data}


DAILY = {
    "AUDIT#2026-12-23": [
        audit("2026-12-23T22:15:20+00:00", "r23", 1, "start"),
        audit("2026-12-23T22:15:40+00:00", "r23", 2, "stale", reason="data refresh failed"),
    ],
    "AUDIT#2026-12-24": [
        audit("2026-12-24T12:15:10+00:00", "r23b", 1, "start"),
        audit("2026-12-24T12:15:30+00:00", "r23b", 2, "signal", signal_date="2026-12-23",
              close=Decimal("734.44"), sma=Decimal("736.72"), hold=False),
        audit("2026-12-24T12:15:31+00:00", "r23b", 3, "plan", action="none", reason="already in cash"),
        audit("2026-12-24T22:15:20+00:00", "r24", 1, "start"),
        audit("2026-12-24T22:15:30+00:00", "r24", 2, "signal", signal_date="2026-12-24",
              close=Decimal("740.23"), sma=Decimal("737.04"), hold=True),
        audit("2026-12-24T22:15:31+00:00", "r24", 3, "plan", action="buy", reason="close above average",
              order={"symbol": "SPY", "notional": Decimal("497.5")}),
        audit("2026-12-24T22:15:32+00:00", "r24", 4, "blocked", reason="kill switch is 'on'"),
    ],
}


def state_item(day, **state):
    return {"pk": f"INTRA#{day}", "sk": "STATE", "version": Decimal(3), "state": json.dumps(state)}


INTRADAY = {
    "INTRA#2026-12-24": [state_item("2026-12-24", phase="done", outcome="no_pick", candidates=[],
                                    skipped={"AMD": "incomplete opening range"})],
    "INTRA#2026-12-23": [state_item("2026-12-23", phase="done", outcome="exited", symbol="NVDA",
                                    or_high=141.0, or_low=139.0, filled_qty=3.5, avg_entry=141.2,
                                    exit_price=142.0, rel_volume=1.8, gap=0.004, pick_type="fallback")],
}

ALARMS = [
    {"MetricAlarms": [{"AlarmName": "PaperPilot-RunProblemAlarm-X", "StateValue": "ALARM",
                       "StateUpdatedTimestamp": datetime(2026, 12, 24, 22, 16, tzinfo=timezone.utc)}],
     "NextToken": "t"},
    {"MetricAlarms": [{"AlarmName": "PaperPilotIntradayWorker-ScanMissingAlarm-Y", "StateValue": "OK"}]},
]


def deps(**over):
    d = dict(daily_table=ReadOnlyTable(DAILY), intraday_table=ReadOnlyTable(INTRADAY),
             ssm=FakeSSM({"/paperpilot/kill-switch": "on", "/paperpilot/intraday/kill-switch": "off"}),
             cloudwatch=FakeCloudWatch(ALARMS), env=dict(ENV), clock=lambda: NOW)
    d.update(over)
    return api.Deps(**d)


def event(method="GET", path="/api/dashboard", claims=True):
    ctx = {"http": {"method": method, "path": path}}
    if claims:
        ctx["authorizer"] = {"jwt": {"claims": {"sub": "u1"}}}
    return {"rawPath": path, "requestContext": ctx}


def test_recent_sessions_skip_weekends_and_christmas():
    assert api.recent_sessions(date(2026, 12, 25), 3) == [date(2026, 12, 24), date(2026, 12, 23), date(2026, 12, 22)]


def test_daily_runs_rebuilt_from_audit_events():
    body = api.dashboard(deps())
    runs = {r["run_id"]: r for r in body["daily"]["runs"]}
    assert body["daily"]["status"] == "ok"
    assert [r["run_id"] for r in body["daily"]["runs"]] == ["r24", "r23b", "r23"]  # newest first
    assert runs["r24"]["result"] == "blocked" and runs["r24"]["target"] == "SPY"
    assert runs["r24"]["spy_close"] == 740.23 and runs["r24"]["order"]["notional"] == 497.5
    assert runs["r23b"]["result"] == "no_order" and runs["r23b"]["target"] == "cash"
    assert runs["r23"]["result"] == "stale" and runs["r23"]["reason"] == "data refresh failed"


def test_intraday_sessions_with_pick_pnl_and_missing_day():
    rows = {r["session"]: r for r in api.dashboard(deps())["intraday"]["sessions"]}
    assert rows["2026-12-24"]["outcome"] == "no_pick"
    assert rows["2026-12-24"]["skipped"] == {"AMD": "incomplete opening range"}
    assert rows["2026-12-23"]["pnl_before_fees"] == pytest.approx(2.8)
    assert rows["2026-12-22"] == {"session": "2026-12-22", "recorded": False}  # missing, not zero


def test_intraday_sessions_carry_the_pick_type_and_never_guess_it():
    rows = {r["session"]: r for r in api.dashboard(deps())["intraday"]["sessions"]}
    assert rows["2026-12-23"]["pick_type"] == "fallback"
    assert rows["2026-12-24"]["pick_type"] is None  # no pick that day
    strict = ReadOnlyTable({"INTRA#2026-12-24": [state_item("2026-12-24", phase="watching", symbol="AMD",
                                                            pick_type="strict")],
                            "INTRA#2026-12-23": [state_item("2026-12-23", phase="done", symbol="SPY")],
                            "INTRA#2026-12-22": [state_item("2026-12-22", phase="done", symbol="SPY",
                                                            pick_type="something else")]})
    rows = {r["session"]: r for r in api.dashboard(deps(intraday_table=strict))["intraday"]["sessions"]}
    assert rows["2026-12-24"]["pick_type"] == "strict"
    assert rows["2026-12-23"]["pick_type"] is None  # saved before the worker recorded it
    assert rows["2026-12-22"]["pick_type"] is None  # unknown values are not passed through


def test_kill_switches_and_alarms():
    body = api.dashboard(deps())
    sw = body["kill_switches"]["switches"]
    assert sw["daily"]["value"] == "on" and sw["daily"]["blocks_orders"] is True
    assert sw["intraday"]["value"] == "off" and sw["intraday"]["blocks_orders"] is False
    assert body["alarms"]["firing"] == 1
    assert [a["name"] for a in body["alarms"]["alarms"]][0].startswith("PaperPilot-RunProblem")
    assert len(body["alarms"]["alarms"]) == 2  # both pages read


def test_failures_are_unavailable_and_never_leak_messages():
    class Broken:
        def describe_alarms(self, **kw):
            raise RuntimeError("arn:aws:cloudwatch:us-west-2:123456789012:alarm:secret")

    body = api.dashboard(deps(cloudwatch=Broken(),
                              ssm=FakeSSM({"/paperpilot/intraday/kill-switch": "on"}, fail={"/paperpilot/kill-switch"})))
    assert body["alarms"] == {"status": "unavailable", "error": "RuntimeError"}
    assert body["kill_switches"]["switches"]["daily"] == {"status": "unavailable", "error": "PermissionError"}
    assert body["kill_switches"]["switches"]["intraday"]["value"] == "on"
    assert "123456789012" not in json.dumps(body)


def test_handler_is_get_only_and_needs_claims():
    assert api.route(event(method="POST"), deps)["statusCode"] == 405
    assert api.route(event(method="DELETE"), deps)["statusCode"] == 405
    assert api.route(event(path="/api/kill-switch"), deps)["statusCode"] == 404
    assert api.route(event(claims=False), deps)["statusCode"] == 401
    ok = api.route(event(), deps)
    assert ok["statusCode"] == 200 and ok["headers"]["cache-control"] == "no-store"
    assert json.loads(ok["body"])["generated_at"] == "2026-12-25T18:00:00+00:00"


def test_module_never_names_a_write_or_secret_call():
    src = open(api.__file__, encoding="utf-8").read()
    for word in ("put_item", "update_item", "delete_item", "put_parameter", "secretsmanager",
                 "get_secret_value", "set_alarm_state", "put_metric", "invoke(", "AlpacaPaperClient"):
        assert word not in src, word
