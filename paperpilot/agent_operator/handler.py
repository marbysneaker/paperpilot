"""PaperPilot agent operator: a fixed list of schedule changes the local agent may ask for.

The local agent has no raw AWS write rights. It invokes this function instead, which can
make exactly one kind of change: turn one of the bots' existing schedules on or off. Every
other field of the schedule stays as the reviewed stacks define it, and auto-delete is off.

What each schedule is comes from the deploy-time config (SCHEDULES), never from the live
schedule: its group, name, expected mode, expression, time zone, target and role, and whether
it is an ENTRY schedule (scan, trade: opens positions) or a PROTECTION schedule (monitor,
exit, flat_check, missed_scan, check: protects or checks them).

Rules, all checked before anything is written:
  * the schedule must be in the config;
  * every schedule in its group must still match the config exactly (mode, expression, time
    zone, target, role, no auto-delete, no end date; the intraday ones all on the same worker
    version). Any drift is a human's to fix, and the operator refuses;
  * protection schedules may be turned on, never off;
  * an entry schedule may be turned on only while every protection schedule in its group is on;
  * each schedule changes at most once per MIN_INTERVAL_SECONDS, and a schedule without a
    last-change time is refused;
  * changes need SERIALIZED=true (the function runs with reserved concurrency 1), so two
    requests can't both pass the checks at once;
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
ENTRY_MODES = frozenset({"scan", "trade"})
PROTECTION_MODES = frozenset({"monitor", "exit", "flat_check", "missed_scan", "check"})
MAX_REASON = 500
MAX_LOGGED = 200


class Refused(Exception):
    """A request the operator will not carry out. The message says why."""


def load_config(env=None) -> dict:
    """Reads the deploy-time config from the environment.

    SCHEDULES: JSON list of {"group", "name", "mode", "expression", "timezone", "role_arn", and
    either "target_arn" (exact) or "target_function_arn" (a published version of that function,
    the same version for the whole group)}.
    """
    env = os.environ if env is None else env
    out = {}
    for s in json.loads(env["SCHEDULES"]):
        key = f"{s['group']}/{s['name']}"
        if s["mode"] not in ENTRY_MODES | PROTECTION_MODES:
            raise ValueError(f"{key}: unknown mode {s['mode']!r}")
        if "target_arn" in s:
            target = re.compile("^" + re.escape(s["target_arn"]) + "$")
        else:
            target = re.compile("^" + re.escape(s["target_function_arn"]) + r":[1-9][0-9]*$")
        out[key] = {**s, "key": key, "target": target, "protection": s["mode"] in PROTECTION_MODES}
    return {
        "schedules": out,
        "min_interval": int(env.get("MIN_INTERVAL_SECONDS", "600")),
        "serialized": env.get("SERIALIZED") == "true",
    }


def _live_mode(schedule: dict):
    try:
        return json.loads((schedule.get("Target") or {}).get("Input") or "{}").get("mode")
    except (ValueError, AttributeError):
        return None


def _drift(spec: dict, live: dict) -> list:
    """Every way the live schedule differs from the reviewed definition."""
    problems = []
    target = live.get("Target") or {}
    if not spec["target"].match(str(target.get("Arn", ""))):
        problems.append("target")
    if target.get("RoleArn") != spec["role_arn"]:
        problems.append("role")
    if _live_mode(live) != spec["mode"]:
        problems.append("mode")
    if live.get("ScheduleExpression") != spec["expression"]:
        problems.append("expression")
    if live.get("ScheduleExpressionTimezone") != spec["timezone"]:
        problems.append("time zone")
    if live.get("ActionAfterCompletion") not in (None, "NONE"):
        problems.append("auto-delete")
    if live.get("EndDate") is not None:
        problems.append("end date")
    if live.get("State") not in STATES:
        problems.append("state")
    return problems


def _group(client, config: dict, group: str) -> dict:
    """Reads every schedule in the group and refuses if any has drifted."""
    live = {}
    for key, spec in config["schedules"].items():
        if spec["group"] != group:
            continue
        s = client.get_schedule(GroupName=spec["group"], Name=spec["name"])
        problems = _drift(spec, s)
        if problems:
            raise Refused(f"{key} differs from its reviewed definition ({', '.join(problems)}); a human must fix it")
        live[key] = s
    versions = {(s.get("Target") or {}).get("Arn") for k, s in live.items()
                if "target_function_arn" in config["schedules"][k]}
    if len(versions) > 1:
        raise Refused(f"the {group} schedules point at different worker versions; a human must fix it")
    return live


def list_schedules(client, config: dict) -> dict:
    rows = []
    for key, spec in sorted(config["schedules"].items()):
        s = client.get_schedule(GroupName=spec["group"], Name=spec["name"])
        rows.append({"schedule": key, "state": s.get("State"), "mode": spec["mode"],
                     "protection": spec["protection"], "drift": _drift(spec, s)})
    return {"ok": True, "schedules": rows}


def set_schedule_state(client, config: dict, key: str, state: str, now: datetime) -> dict:
    if state not in STATES:
        raise Refused(f"state must be one of {', '.join(STATES)}")
    spec = config["schedules"].get(key)
    if spec is None:
        raise Refused(f"{key} is not one of the bots' schedules this operator may change")
    live = _group(client, config, spec["group"])
    current = live[key]

    if current["State"] == state:
        return {"ok": True, "schedule": key, "state": state, "changed": False}
    if not config["serialized"]:
        raise Refused("changes are off: the operator isn't running one request at a time (reserved concurrency 1)")
    if state == "DISABLED" and spec["protection"]:
        raise Refused(f"{key} is a protection schedule ({spec['mode']}): it can be turned on, never off, by the agent")
    if state == "ENABLED" and not spec["protection"]:
        off = sorted(k for k, s in live.items() if config["schedules"][k]["protection"] and s["State"] != "ENABLED")
        if off:
            raise Refused(f"{key} opens positions: turn on every protection schedule first ({', '.join(off)})")
    last = current.get("LastModificationDate")
    if not isinstance(last, datetime):
        raise Refused(f"{key} has no last-change time, so the change limit can't be checked")
    age = (now - last).total_seconds()
    if age < config["min_interval"]:
        raise Refused(f"{key} changed {int(age)}s ago; wait {config['min_interval']}s between changes")

    update = {
        "GroupName": spec["group"],
        "Name": spec["name"],
        "ScheduleExpression": spec["expression"],
        "ScheduleExpressionTimezone": spec["timezone"],
        "FlexibleTimeWindow": current["FlexibleTimeWindow"],
        "Target": current["Target"],
        "State": state,
        "ActionAfterCompletion": "NONE",
        "ClientToken": str(uuid.uuid4()),
    }
    for field in ("Description", "StartDate", "KmsKeyArn"):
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


def log_line(event, result: dict) -> str:
    """One bounded log line: only the known request fields, each cut short."""
    fields = event if isinstance(event, dict) else {}
    request = {k: str(fields.get(k, ""))[:MAX_LOGGED] for k in ("action", "schedule", "state", "reason") if k in fields}
    summary = {k: result[k] for k in ("ok", "schedule", "state", "changed", "refused") if k in result}
    return json.dumps({"request": request, "result": summary})


def handler(event, context):  # pragma: no cover - thin AWS wrapper
    import boto3

    client = boto3.client("scheduler")
    try:
        result = run(event, client, load_config(), datetime.now(timezone.utc))
    except Refused as exc:
        result = {"ok": False, "refused": str(exc)}
    print(log_line(event, result))
    return result
