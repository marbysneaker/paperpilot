"""PaperPilot agent operator: a fixed list of schedule changes the local agent may ask for.

The local agent has no raw AWS write rights. It invokes this function instead, which can
make exactly one kind of change: turn one of the bots' existing schedules on or off. Every
other field of the schedule is copied unchanged, and auto-delete is always off.

Rules (all checked before anything is written):
  * the schedule must be on the allow list (SCHEDULES, set at deploy time);
  * its target and role must still be the pinned ones, or the operator refuses: a schedule
    changed outside the reviewed path is a human's to fix;
  * safety schedules (exits, flat checks, missed-run and pre-open checks) may be turned on
    but never off;
  * a trading schedule may be turned on only while every safety schedule in its group is on;
  * each schedule changes at most once per MIN_INTERVAL_SECONDS;
  * ActionAfterCompletion is always NONE, so no schedule can delete itself.

Events:
  {"action": "list"}
  {"action": "set_schedule_state", "schedule": "<group>/<name>", "state": "ENABLED"|"DISABLED",
   "reason": "<why, logged>"}

This file is self-contained (standard library + boto3 from the Lambda runtime) so the
function's code holds nothing else from the repository.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone

STATES = ("ENABLED", "DISABLED")
# Target input "mode" values that are safety checks, not trades.
SAFETY_MODES = frozenset({"exit", "flat_check", "missed_scan", "check"})
MAX_REASON = 500


class Refused(Exception):
    """A request the operator will not carry out. The message says why."""


def load_config(env=None) -> dict:
    """Reads the deploy-time config from the environment.

    SCHEDULES: JSON list of {"group", "name", "role_arn", and either "target_arn" (exact)
    or "target_function_arn" (any published version of that function)}.
    """
    env = os.environ if env is None else env
    schedules = json.loads(env["SCHEDULES"])
    out = {}
    for s in schedules:
        key = f"{s['group']}/{s['name']}"
        if "target_arn" in s:
            pattern = re.escape(s["target_arn"])
        else:
            pattern = re.escape(s["target_function_arn"]) + r":[1-9][0-9]*"
        out[key] = {"group": s["group"], "name": s["name"], "role_arn": s["role_arn"],
                    "target": re.compile(f"^{pattern}$")}
    return {"schedules": out, "min_interval": int(env.get("MIN_INTERVAL_SECONDS", "600"))}


def _mode(schedule: dict) -> str:
    try:
        return str(json.loads(schedule["Target"].get("Input") or "{}").get("mode", ""))
    except (ValueError, AttributeError):
        return ""


def _is_safety(schedule: dict) -> bool:
    return _mode(schedule) in SAFETY_MODES


def _check_pinned(key: str, spec: dict, schedule: dict) -> None:
    target = schedule.get("Target") or {}
    if not spec["target"].match(str(target.get("Arn", ""))):
        raise Refused(f"{key}: its target is not the pinned bot target; a human must fix it")
    if target.get("RoleArn") != spec["role_arn"]:
        raise Refused(f"{key}: its role is not the pinned scheduler role; a human must fix it")


def _get(client, spec: dict) -> dict:
    return client.get_schedule(GroupName=spec["group"], Name=spec["name"])


def list_schedules(client, config: dict) -> dict:
    rows = []
    for key, spec in sorted(config["schedules"].items()):
        s = _get(client, spec)
        rows.append({"schedule": key, "state": s.get("State"), "mode": _mode(s), "safety": _is_safety(s)})
    return {"ok": True, "schedules": rows}


def set_schedule_state(client, config: dict, key: str, state: str, now: datetime) -> dict:
    if state not in STATES:
        raise Refused(f"state must be one of {', '.join(STATES)}")
    spec = config["schedules"].get(key)
    if spec is None:
        raise Refused(f"{key} is not one of the bots' schedules this operator may change")
    current = _get(client, spec)
    _check_pinned(key, spec, current)

    if current.get("State") == state:
        return {"ok": True, "schedule": key, "state": state, "changed": False}
    if state == "DISABLED" and _is_safety(current):
        raise Refused(f"{key} is a safety schedule: it can be turned on, never off, by the agent")
    if state == "ENABLED" and not _is_safety(current):
        for other_key, other in config["schedules"].items():
            if other["group"] != spec["group"] or other_key == key:
                continue
            s = _get(client, other)
            if _is_safety(s) and s.get("State") != "ENABLED":
                raise Refused(f"{key} is a trading schedule: turn on safety schedule {other_key} first")
    last = current.get("LastModificationDate")
    if isinstance(last, datetime):
        age = (now - last).total_seconds()
        if age < config["min_interval"]:
            raise Refused(f"{key} changed {int(age)}s ago; wait {config['min_interval']}s between changes")

    update = {
        "GroupName": spec["group"],
        "Name": spec["name"],
        "ScheduleExpression": current["ScheduleExpression"],
        "FlexibleTimeWindow": current["FlexibleTimeWindow"],
        "Target": current["Target"],
        "State": state,
        "ActionAfterCompletion": "NONE",
        "ClientToken": str(uuid.uuid4()),
    }
    for field in ("Description", "ScheduleExpressionTimezone", "StartDate", "EndDate", "KmsKeyArn"):
        if current.get(field) is not None:
            update[field] = current[field]
    client.update_schedule(**update)
    return {"ok": True, "schedule": key, "state": state, "changed": True}


def run(event, client, config: dict, now: datetime) -> dict:
    if not isinstance(event, dict):
        raise Refused("the request must be a JSON object")
    action = event.get("action")
    if action == "list":
        return list_schedules(client, config)
    if action == "set_schedule_state":
        reason = str(event.get("reason", ""))[:MAX_REASON]
        result = set_schedule_state(client, config, str(event.get("schedule", "")), str(event.get("state", "")), now)
        result["reason"] = reason
        return result
    raise Refused("action must be list or set_schedule_state")


def handler(event, context):  # pragma: no cover - thin AWS wrapper
    import boto3

    client = boto3.client("scheduler")
    try:
        result = run(event, client, load_config(), datetime.now(timezone.utc))
    except Refused as exc:
        result = {"ok": False, "refused": str(exc)}
    print(json.dumps({"request": event, "result": result}, default=str))
    return result
