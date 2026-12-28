"""Agent operator tests. Scheduler is faked; only update_schedule writes, and every call is recorded."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone

import pytest

from paperpilot.agent_operator import handler as op

NOW = datetime(2026, 12, 28, 18, 0, tzinfo=timezone.utc)
DAILY_FN = "arn:aws:lambda:us-west-2:111122223333:function:PaperPilot-WeeklyPaperTrade-TEST"
WORKER_FN = "arn:aws:lambda:us-west-2:111122223333:function:paperpilot-intraday-paper"
DAILY_ROLE = "arn:aws:iam::111122223333:role/PaperPilot-SchedulerRole-TEST"
INTRADAY_ROLE = "arn:aws:iam::111122223333:role/PaperPilotIntradaySchedules-SchedulerRole-TEST"
GROUP = "paperpilot-intraday-paper"

SPECS = [
    {"group": "default", "name": "PaperPilot-AfterClose-TEST", "role_arn": DAILY_ROLE, "target_arn": DAILY_FN},
    {"group": "default", "name": "PaperPilot-PreOpenCheck-TEST", "role_arn": DAILY_ROLE, "target_arn": DAILY_FN},
    {"group": GROUP, "name": "paperpilot-intraday-scan", "role_arn": INTRADAY_ROLE, "target_function_arn": WORKER_FN},
    {"group": GROUP, "name": "paperpilot-intraday-regular-exit", "role_arn": INTRADAY_ROLE,
     "target_function_arn": WORKER_FN},
]
MODES = {"PaperPilot-AfterClose-TEST": "trade", "PaperPilot-PreOpenCheck-TEST": "check",
         "paperpilot-intraday-scan": "scan", "paperpilot-intraday-regular-exit": "exit"}


def schedule(spec, state="DISABLED", modified=NOW - timedelta(days=1)):
    target_arn = spec.get("target_arn") or f"{spec['target_function_arn']}:7"
    return {
        "Arn": f"arn:aws:scheduler:us-west-2:111122223333:schedule/{spec['group']}/{spec['name']}",
        "GroupName": spec["group"], "Name": spec["name"], "State": state,
        "ScheduleExpression": "cron(45 9 ? * MON-FRI *)", "ScheduleExpressionTimezone": "America/New_York",
        "FlexibleTimeWindow": {"Mode": "OFF"}, "Description": "PaperPilot",
        "ActionAfterCompletion": "NONE", "LastModificationDate": modified, "CreationDate": modified,
        "Target": {"Arn": target_arn, "RoleArn": spec["role_arn"],
                   "Input": json.dumps({"mode": MODES[spec["name"]]}),
                   "RetryPolicy": {"MaximumRetryAttempts": 0, "MaximumEventAgeInSeconds": 60}},
    }


class FakeScheduler:
    def __init__(self, states=None):
        states = states or {}
        self.schedules = {f"{s['group']}/{s['name']}": schedule(s, states.get(s["name"], "DISABLED")) for s in SPECS}
        self.updates = []

    def get_schedule(self, GroupName, Name):
        return copy.deepcopy(self.schedules[f"{GroupName}/{Name}"])

    def update_schedule(self, **kwargs):
        self.updates.append(kwargs)
        self.schedules[f"{kwargs['GroupName']}/{kwargs['Name']}"]["State"] = kwargs["State"]

    def __getattr__(self, name):  # any other call (delete_schedule, create_schedule, ...) fails the test
        raise AssertionError(f"operator called scheduler.{name}")


CONFIG = op.load_config({"SCHEDULES": json.dumps(SPECS), "MIN_INTERVAL_SECONDS": "600"})


def call(client, **event):
    return op.run(event, client, CONFIG, NOW)


def test_turning_on_a_safety_schedule_copies_every_field_and_turns_off_auto_delete():
    client = FakeScheduler()
    result = call(client, action="set_schedule_state", schedule=f"{GROUP}/paperpilot-intraday-regular-exit",
                  state="ENABLED", reason="monday open")
    assert result == {"ok": True, "schedule": f"{GROUP}/paperpilot-intraday-regular-exit", "state": "ENABLED",
                      "changed": True, "reason": "monday open"}
    [u] = client.updates
    before = schedule(SPECS[3])
    assert u["State"] == "ENABLED"
    assert u["ActionAfterCompletion"] == "NONE"
    assert u["Target"] == before["Target"]
    for field in ("ScheduleExpression", "ScheduleExpressionTimezone", "FlexibleTimeWindow", "Description"):
        assert u[field] == before[field]
    assert u["GroupName"] == GROUP and u["Name"] == "paperpilot-intraday-regular-exit"
    assert u["ClientToken"]


def test_safety_schedules_are_never_turned_off():
    client = FakeScheduler({"paperpilot-intraday-regular-exit": "ENABLED", "PaperPilot-PreOpenCheck-TEST": "ENABLED"})
    for key in (f"{GROUP}/paperpilot-intraday-regular-exit", "default/PaperPilot-PreOpenCheck-TEST"):
        with pytest.raises(op.Refused, match="safety schedule"):
            call(client, action="set_schedule_state", schedule=key, state="DISABLED")
    assert client.updates == []


def test_trading_schedule_needs_its_groups_safety_schedules_on_first():
    client = FakeScheduler()
    with pytest.raises(op.Refused, match="turn on safety schedule .*regular-exit"):
        call(client, action="set_schedule_state", schedule=f"{GROUP}/paperpilot-intraday-scan", state="ENABLED")
    with pytest.raises(op.Refused, match="PreOpenCheck"):
        call(client, action="set_schedule_state", schedule="default/PaperPilot-AfterClose-TEST", state="ENABLED")
    assert client.updates == []
    client = FakeScheduler({"paperpilot-intraday-regular-exit": "ENABLED"})
    assert call(client, action="set_schedule_state", schedule=f"{GROUP}/paperpilot-intraday-scan",
                state="ENABLED")["changed"]


def test_trading_schedules_can_be_turned_off():
    client = FakeScheduler({"paperpilot-intraday-scan": "ENABLED", "paperpilot-intraday-regular-exit": "ENABLED"})
    assert call(client, action="set_schedule_state", schedule=f"{GROUP}/paperpilot-intraday-scan",
                state="DISABLED")["changed"]
    assert client.updates[0]["State"] == "DISABLED"


def test_unknown_schedules_states_and_actions_are_refused():
    client = FakeScheduler()
    with pytest.raises(op.Refused, match="not one of the bots' schedules"):
        call(client, action="set_schedule_state", schedule="default/SomethingElse", state="ENABLED")
    with pytest.raises(op.Refused, match="state must be"):
        call(client, action="set_schedule_state", schedule=f"{GROUP}/paperpilot-intraday-scan", state="DELETE")
    for action in ("update_schedule", "delete_schedule", "update_function_code", None):
        with pytest.raises(op.Refused, match="action must be"):
            call(client, action=action)
    with pytest.raises(op.Refused, match="JSON object"):
        op.run(["list"], client, CONFIG, NOW)
    assert client.updates == []


def test_extra_fields_in_the_request_are_ignored_not_applied():
    client = FakeScheduler()
    call(client, action="set_schedule_state", schedule=f"{GROUP}/paperpilot-intraday-regular-exit", state="ENABLED",
         ScheduleExpression="rate(1 minute)", Target={"Arn": "arn:aws:lambda:x:y:function:evil"},
         ActionAfterCompletion="DELETE", EndDate="2027-01-01")
    [u] = client.updates
    assert u["ScheduleExpression"] == "cron(45 9 ? * MON-FRI *)"
    assert u["Target"]["Arn"] == f"{WORKER_FN}:7"
    assert u["ActionAfterCompletion"] == "NONE"
    assert "EndDate" not in u


def test_schedule_changed_outside_the_reviewed_path_is_refused():
    client = FakeScheduler()
    key = f"{GROUP}/paperpilot-intraday-regular-exit"
    client.schedules[key]["Target"]["Arn"] = f"{WORKER_FN}:$LATEST"
    with pytest.raises(op.Refused, match="pinned bot target"):
        call(client, action="set_schedule_state", schedule=key, state="ENABLED")
    client = FakeScheduler()
    client.schedules[key]["Target"]["RoleArn"] = "arn:aws:iam::111122223333:role/Other"
    with pytest.raises(op.Refused, match="pinned scheduler role"):
        call(client, action="set_schedule_state", schedule=key, state="ENABLED")
    client = FakeScheduler()
    client.schedules["default/PaperPilot-PreOpenCheck-TEST"]["Target"]["Arn"] = DAILY_FN + ":3"
    with pytest.raises(op.Refused, match="pinned bot target"):
        call(client, action="set_schedule_state", schedule="default/PaperPilot-PreOpenCheck-TEST", state="ENABLED")
    assert client.updates == []


def test_each_schedule_changes_at_most_once_per_interval():
    client = FakeScheduler()
    key = f"{GROUP}/paperpilot-intraday-regular-exit"
    client.schedules[key]["LastModificationDate"] = NOW - timedelta(seconds=120)
    with pytest.raises(op.Refused, match="changed 120s ago"):
        call(client, action="set_schedule_state", schedule=key, state="ENABLED")
    client.schedules[key]["LastModificationDate"] = NOW - timedelta(seconds=601)
    assert call(client, action="set_schedule_state", schedule=key, state="ENABLED")["changed"]


def test_no_change_when_already_in_that_state():
    client = FakeScheduler({"paperpilot-intraday-regular-exit": "ENABLED"})
    result = call(client, action="set_schedule_state", schedule=f"{GROUP}/paperpilot-intraday-regular-exit",
                  state="ENABLED")
    assert result["changed"] is False
    assert client.updates == []


def test_list_reports_state_mode_and_safety_and_writes_nothing():
    client = FakeScheduler({"paperpilot-intraday-regular-exit": "ENABLED"})
    rows = {r["schedule"]: r for r in call(client, action="list")["schedules"]}
    assert rows[f"{GROUP}/paperpilot-intraday-regular-exit"] == {
        "schedule": f"{GROUP}/paperpilot-intraday-regular-exit", "state": "ENABLED", "mode": "exit", "safety": True}
    assert rows["default/PaperPilot-AfterClose-TEST"]["safety"] is False
    assert client.updates == []


def test_reason_is_capped():
    client = FakeScheduler()
    result = call(client, action="set_schedule_state", schedule=f"{GROUP}/paperpilot-intraday-regular-exit",
                  state="ENABLED", reason="x" * 2000)
    assert len(result["reason"]) == op.MAX_REASON
