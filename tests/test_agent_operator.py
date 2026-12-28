"""Agent operator tests. Scheduler is faked; only update_schedule writes, and any other call fails."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone

import pytest

from paperpilot.agent_operator import handler as op

NOW = datetime(2026, 12, 28, 18, 0, tzinfo=timezone.utc)
TZ = "America/New_York"
DAILY_FN = "arn:aws:lambda:us-west-2:111122223333:function:PaperPilot-WeeklyPaperTrade-TEST"
WORKER_FN = "arn:aws:lambda:us-west-2:111122223333:function:paperpilot-intraday-paper"
DAILY_ROLE = "arn:aws:iam::111122223333:role/PaperPilot-SchedulerRole-TEST"
INTRADAY_ROLE = "arn:aws:iam::111122223333:role/PaperPilotIntradaySchedules-SchedulerRole-TEST"
GROUP = "paperpilot-intraday-paper"

# The same nine schedules as infra/lib/intraday-schedules-stack.ts.
INTRADAY = [
    ("scan", "45 9", "scan"), ("monitor-open", "46-59 9", "monitor"), ("monitor-midday", "* 10-14", "monitor"),
    ("monitor-late", "0-54 15", "monitor"), ("early-exit", "55 12", "exit"), ("regular-exit", "55 15", "exit"),
    ("early-flat-check", "10 13", "flat_check"), ("regular-flat-check", "10 16", "flat_check"),
    ("missed-scan-check", "0 10", "missed_scan"),
]
SPECS = [
    {"group": "default", "name": "PaperPilot-AfterClose-TEST", "mode": "trade",
     "expression": "cron(15 17 ? * MON-FRI *)", "timezone": TZ, "role_arn": DAILY_ROLE, "target_arn": DAILY_FN},
    {"group": "default", "name": "PaperPilot-PreOpenRetry-TEST", "mode": "trade",
     "expression": "cron(15 7 ? * * *)", "timezone": TZ, "role_arn": DAILY_ROLE, "target_arn": DAILY_FN},
    {"group": "default", "name": "PaperPilot-PreOpenCheck-TEST", "mode": "check",
     "expression": "cron(0 8 ? * MON-FRI *)", "timezone": TZ, "role_arn": DAILY_ROLE, "target_arn": DAILY_FN},
] + [
    {"group": GROUP, "name": f"paperpilot-intraday-{n}", "mode": mode, "expression": f"cron({t} ? * MON-FRI *)",
     "timezone": TZ, "role_arn": INTRADAY_ROLE, "target_function_arn": WORKER_FN}
    for n, t, mode in INTRADAY
]
SCAN = f"{GROUP}/paperpilot-intraday-scan"
MONITOR = f"{GROUP}/paperpilot-intraday-monitor-midday"
EXIT = f"{GROUP}/paperpilot-intraday-regular-exit"
DAILY_TRADE = "default/PaperPilot-AfterClose-TEST"
DAILY_CHECK = "default/PaperPilot-PreOpenCheck-TEST"
PROTECTION = [f"{s['group']}/{s['name']}" for s in SPECS if s["mode"] in op.PROTECTION_MODES]


def live(spec, state="DISABLED"):
    target_arn = spec.get("target_arn") or f"{spec['target_function_arn']}:7"
    payload = {"mode": spec["mode"]} if spec["group"] == "default" else {
        "workflow": "paperpilot-intraday-paper-v1", "mode": spec["mode"],
        "scheduled_at": "<aws.scheduler.scheduled-time>"}
    return {
        "Arn": f"arn:aws:scheduler:us-west-2:111122223333:schedule/{spec['group']}/{spec['name']}",
        "GroupName": spec["group"], "Name": spec["name"], "State": state,
        "ScheduleExpression": spec["expression"], "ScheduleExpressionTimezone": spec["timezone"],
        "FlexibleTimeWindow": {"Mode": "OFF"}, "Description": "PaperPilot", "ActionAfterCompletion": "NONE",
        "LastModificationDate": NOW - timedelta(days=1), "CreationDate": NOW - timedelta(days=2),
        "Target": {"Arn": target_arn, "RoleArn": spec["role_arn"], "Input": json.dumps(payload),
                   "RetryPolicy": {"MaximumRetryAttempts": 0, "MaximumEventAgeInSeconds": 60}},
    }


class FakeScheduler:
    def __init__(self, on=()):
        self.schedules = {f"{s['group']}/{s['name']}": live(s) for s in SPECS}
        for key in on:
            self.schedules[key]["State"] = "ENABLED"
        self.updates = []

    def get_schedule(self, GroupName, Name):
        return copy.deepcopy(self.schedules[f"{GroupName}/{Name}"])

    def update_schedule(self, **kwargs):
        self.updates.append(kwargs)
        self.schedules[f"{kwargs['GroupName']}/{kwargs['Name']}"]["State"] = kwargs["State"]

    def __getattr__(self, name):  # delete_schedule, create_schedule, ... fail the test
        raise AssertionError(f"operator called scheduler.{name}")


ENV = {"SCHEDULES": json.dumps(SPECS), "MIN_INTERVAL_SECONDS": "600", "SERIALIZED": "true"}
CONFIG = op.load_config(ENV)


def call(client, config=CONFIG, **event):
    return op.run(event, client, config, NOW)


def set_state(client, key, state, config=CONFIG):
    return call(client, config, action="set_schedule_state", schedule=key, state=state)


def test_turning_on_a_protection_schedule_keeps_every_field_and_turns_off_auto_delete():
    client = FakeScheduler()
    result = call(client, action="set_schedule_state", schedule=EXIT, state="ENABLED", reason="monday open")
    assert result == {"ok": True, "schedule": EXIT, "state": "ENABLED", "changed": True, "reason": "monday open"}
    [u] = client.updates
    before = live(next(s for s in SPECS if s["name"] == "paperpilot-intraday-regular-exit"))
    assert u["State"] == "ENABLED" and u["ActionAfterCompletion"] == "NONE"
    assert u["Target"] == before["Target"]
    for field in ("ScheduleExpression", "ScheduleExpressionTimezone", "FlexibleTimeWindow", "Description"):
        assert u[field] == before[field]
    assert "EndDate" not in u and u["ClientToken"]


@pytest.mark.parametrize("key", PROTECTION)
def test_protection_schedules_including_monitors_are_never_turned_off(key):
    client = FakeScheduler(on=PROTECTION)
    with pytest.raises(op.Refused, match="protection schedule"):
        set_state(client, key, "DISABLED")
    assert client.updates == []


def test_monitor_modes_are_protection():
    assert {s["mode"] for s in SPECS if f"{s['group']}/{s['name']}" in PROTECTION} == {
        "monitor", "exit", "flat_check", "missed_scan", "check"}
    assert len([k for k in PROTECTION if k.startswith(GROUP)]) == 8


def test_scan_needs_every_monitor_exit_flat_and_missed_scan_schedule_on():
    intraday_protection = [k for k in PROTECTION if k.startswith(GROUP)]
    for missing in intraday_protection:
        client = FakeScheduler(on=[k for k in intraday_protection if k != missing])
        with pytest.raises(op.Refused, match="turn on every protection schedule first"):
            set_state(client, SCAN, "ENABLED")
        assert client.updates == []
    client = FakeScheduler(on=intraday_protection)
    assert set_state(client, SCAN, "ENABLED")["changed"]


def test_daily_trade_needs_the_pre_open_check_on():
    with pytest.raises(op.Refused, match="PreOpenCheck"):
        set_state(FakeScheduler(), DAILY_TRADE, "ENABLED")
    assert set_state(FakeScheduler(on=[DAILY_CHECK]), DAILY_TRADE, "ENABLED")["changed"]


def test_entry_schedules_can_be_turned_off():
    client = FakeScheduler(on=PROTECTION + [SCAN])
    assert set_state(client, SCAN, "DISABLED")["changed"]
    assert client.updates[0]["State"] == "DISABLED"


def test_mode_comes_from_the_config_not_the_live_schedule():
    # A protection schedule whose live input was changed to look like an entry is drift: refused.
    client = FakeScheduler(on=PROTECTION)
    target = client.schedules[MONITOR]["Target"]
    target["Input"] = json.dumps({**json.loads(target["Input"]), "mode": "scan"})
    with pytest.raises(op.Refused, match="monitor-midday differs .*mode"):
        set_state(client, MONITOR, "DISABLED")
    # ...and it also blocks every other change in the group, so it can't count as a safety net.
    with pytest.raises(op.Refused, match="monitor-midday differs"):
        set_state(client, SCAN, "ENABLED")
    client.schedules[MONITOR]["Target"]["Input"] = "not json"
    with pytest.raises(op.Refused, match="mode"):
        set_state(client, SCAN, "ENABLED")
    assert client.updates == []


@pytest.mark.parametrize("change,what", [
    (lambda s: s["Target"].__setitem__("Arn", f"{WORKER_FN}:$LATEST"), "target"),
    (lambda s: s["Target"].__setitem__("RoleArn", "arn:aws:iam::111122223333:role/Other"), "role"),
    (lambda s: s.__setitem__("ScheduleExpression", "rate(1 minute)"), "expression"),
    (lambda s: s.__setitem__("ScheduleExpressionTimezone", "UTC"), "time zone"),
    (lambda s: s.__setitem__("ActionAfterCompletion", "DELETE"), "auto-delete"),
    (lambda s: s.__setitem__("EndDate", NOW + timedelta(days=1)), "end date"),
])
def test_drift_on_any_schedule_in_the_group_is_refused(change, what):
    for drifted in (EXIT, MONITOR, SCAN):
        client = FakeScheduler(on=[k for k in PROTECTION if k.startswith(GROUP)])
        change(client.schedules[drifted])
        with pytest.raises(op.Refused, match=f"differs from its reviewed definition .*{what}"):
            set_state(client, SCAN, "ENABLED")
        assert client.updates == []


def test_intraday_schedules_must_all_point_at_one_worker_version():
    client = FakeScheduler(on=[k for k in PROTECTION if k.startswith(GROUP)])
    client.schedules[EXIT]["Target"]["Arn"] = f"{WORKER_FN}:8"
    with pytest.raises(op.Refused, match="different worker versions"):
        set_state(client, SCAN, "ENABLED")


def test_daily_target_must_be_the_unqualified_daily_function():
    client = FakeScheduler()
    client.schedules[DAILY_CHECK]["Target"]["Arn"] = DAILY_FN + ":3"
    with pytest.raises(op.Refused, match="PreOpenCheck-TEST differs .*target"):
        set_state(client, DAILY_CHECK, "ENABLED")


def test_drift_in_one_group_does_not_block_the_other():
    client = FakeScheduler()
    client.schedules[EXIT]["ScheduleExpression"] = "rate(1 minute)"
    assert set_state(client, DAILY_CHECK, "ENABLED")["changed"]


def test_unknown_schedules_states_and_actions_are_refused():
    client = FakeScheduler()
    with pytest.raises(op.Refused, match="not one of the bots' schedules"):
        set_state(client, "default/SomethingElse", "ENABLED")
    with pytest.raises(op.Refused, match="state must be"):
        set_state(client, SCAN, "DELETE")
    for action in ("update_schedule", "delete_schedule", "update_function_code", None):
        with pytest.raises(op.Refused, match="action must be"):
            call(client, action=action)
    with pytest.raises(op.Refused, match="JSON object"):
        op.run(["list"], client, CONFIG, NOW)
    assert client.updates == []


def test_extra_fields_in_the_request_are_ignored_not_applied():
    client = FakeScheduler()
    call(client, action="set_schedule_state", schedule=EXIT, state="ENABLED", ScheduleExpression="rate(1 minute)",
         Target={"Arn": "arn:aws:lambda:x:y:function:evil"}, ActionAfterCompletion="DELETE", EndDate="2027-01-01")
    [u] = client.updates
    assert u["ScheduleExpression"] == "cron(55 15 ? * MON-FRI *)"
    assert u["Target"]["Arn"] == f"{WORKER_FN}:7"
    assert u["ActionAfterCompletion"] == "NONE" and "EndDate" not in u


def test_each_schedule_changes_at_most_once_per_interval_and_needs_a_last_change_time():
    client = FakeScheduler()
    client.schedules[EXIT]["LastModificationDate"] = NOW - timedelta(seconds=120)
    with pytest.raises(op.Refused, match="changed 120s ago"):
        set_state(client, EXIT, "ENABLED")
    del client.schedules[EXIT]["LastModificationDate"]
    with pytest.raises(op.Refused, match="no last-change time"):
        set_state(client, EXIT, "ENABLED")
    client.schedules[EXIT]["LastModificationDate"] = NOW - timedelta(seconds=601)
    assert set_state(client, EXIT, "ENABLED")["changed"]


def test_changes_are_off_unless_the_operator_is_serialized():
    unserialized = op.load_config({**ENV, "SERIALIZED": "false"})
    client = FakeScheduler()
    with pytest.raises(op.Refused, match="one request at a time"):
        set_state(client, EXIT, "ENABLED", config=unserialized)
    assert client.updates == []
    assert call(client, unserialized, action="list")["ok"]
    assert op.load_config({k: v for k, v in ENV.items() if k != "SERIALIZED"})["serialized"] is False


def test_no_change_when_already_in_that_state():
    client = FakeScheduler(on=[EXIT])
    assert set_state(client, EXIT, "ENABLED")["changed"] is False
    assert client.updates == []


def test_list_reports_state_mode_protection_and_drift_and_writes_nothing():
    client = FakeScheduler(on=[EXIT])
    client.schedules[SCAN]["ScheduleExpression"] = "rate(1 minute)"
    rows = {r["schedule"]: r for r in call(client, action="list")["schedules"]}
    assert len(rows) == 12
    assert rows[EXIT] == {"schedule": EXIT, "state": "ENABLED", "mode": "exit", "protection": True, "drift": []}
    assert rows[SCAN]["protection"] is False and rows[SCAN]["drift"] == ["expression"]
    assert client.updates == []


def test_unknown_mode_in_config_is_rejected():
    bad = [{**SPECS[0], "mode": "yolo"}]
    with pytest.raises(ValueError, match="unknown mode"):
        op.load_config({"SCHEDULES": json.dumps(bad)})


def test_reason_is_capped_and_the_log_line_is_bounded():
    client = FakeScheduler()
    event = {"action": "set_schedule_state", "schedule": EXIT, "state": "ENABLED", "reason": "x" * 2000,
             "Target": {"Arn": "y" * 5000}, "junk": "z" * 5000}
    result = op.run(event, client, CONFIG, NOW)
    assert len(result["reason"]) == op.MAX_REASON
    line = op.log_line(event, result)
    assert len(line) < 1000
    assert "junk" not in line and "Target" not in line and "reason" in line
    assert "yyyy" not in op.log_line(["not", "a", "dict"], {"ok": False, "refused": "the request must be a JSON object"})
