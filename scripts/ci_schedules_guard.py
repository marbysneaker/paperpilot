#!/usr/bin/env python3
"""Checks for moving the intraday schedules to the worker version that was just deployed.

Run by scripts/ci_deploy.sh after the worker stack deploys. The only thing an
automatic deploy of PaperPilotIntradaySchedules may change is which published worker
version the nine schedules call. Each schedule keeps the ENABLED or DISABLED state it
has right now: the pipeline reads the live state and passes it back unchanged, so a
deploy never switches a schedule on or off. Turning schedules on or off, the kill
switches, the alert address, the worker's name and everything else stay manual.

Usage (all fail closed: exit 0 only when every check passes):

  ci_schedules_guard.py plan OUT_DIR WORKER_STACK_JSON SCHEDULES_STACK_JSON WORKER_VERSION_JSON LIVE_DIR --account ID
      Reads the worker stack (describe-stacks Stacks[0]), the schedules stack, the
      worker version (lambda get-function-configuration) and each schedule
      (scheduler get-schedule, LIVE_DIR/<name>.json). Writes OUT_DIR/expected.json
      and OUT_DIR/parameters.txt (one cdk --parameters value per line).

  ci_schedules_guard.py check EXPECTED_JSON CHANGE_SET_JSON TEMPLATE_JSON PREVIOUS_TEMPLATE_JSON PREVIOUS_STACK_JSON --account ID
      The change set may run only if it moves the version and keeps every state.

  ci_schedules_guard.py preflight EXPECTED_JSON LIVE_DIR WORKER_STACK_JSON SCHEDULES_STACK_JSON --account ID
      Right before the change set runs: every schedule still has its planned state and
      settings and calls the old version, and neither stack changed since the plan.

  ci_schedules_guard.py live EXPECTED_JSON LIVE_DIR --account ID [--pinned]
      Every schedule still has the state and settings it had when the plan was made, and
      calls the old version, or with --pinned the new one (run after the deploy).

Not atomic: CloudFormation rewrites each schedule's state with the planned value. A switch
made in the seconds between the preflight read and that write is overwritten, and the
afterwards check can't tell. The kill switches are never touched, so they still stop
entries. See docs/auto-deploy.md.
"""
from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path

STACK = "PaperPilotIntradaySchedules"
WORKER_STACK = "PaperPilotIntradayWorker"
GROUP = "paperpilot-intraday-paper"
REGION = "us-west-2"
STATES = ("ENABLED", "DISABLED")
# Schedule name -> its state parameter. Same list as infra/lib/intraday-schedules-stack.ts
# (INTRADAY_STATE_PARAMETERS); tests/test_ci_schedules_guard.py keeps the two in step.
SCHEDULES = {
    "paperpilot-intraday-scan": "ScanState",
    "paperpilot-intraday-monitor-open": "MonitorOpenState",
    "paperpilot-intraday-monitor-midday": "MonitorMiddayState",
    "paperpilot-intraday-monitor-late": "MonitorLateState",
    "paperpilot-intraday-early-exit": "EarlyExitState",
    "paperpilot-intraday-regular-exit": "RegularExitState",
    "paperpilot-intraday-early-flat-check": "EarlyFlatCheckState",
    "paperpilot-intraday-regular-flat-check": "RegularFlatCheckState",
    "paperpilot-intraday-missed-scan-check": "MissedScanCheckState",
}
STATE_PARAMETERS = set(SCHEDULES.values())
WORKER_NAME = re.compile(r"paperpilot-intraday-paper(?:-[a-zA-Z0-9_-]{1,35})?")
VERSION = re.compile(r"[1-9][0-9]{0,9}")
CHANGE_SET_ID = r"arn:aws:cloudformation:{region}:{acct}:changeSet/[A-Za-z0-9-]+/[0-9a-f-]{{36}}"
STACK_ID = r"arn:aws:cloudformation:{region}:{acct}:stack/{stack}/[0-9a-f-]{{36}}"
SETTLED = {"CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"}


def _outputs(stack: object) -> dict[str, str]:
    out: dict[str, str] = {}
    for o in (stack.get("Outputs") or []) if isinstance(stack, dict) else []:
        if isinstance(o, dict) and isinstance(o.get("OutputKey"), str) and isinstance(o.get("OutputValue"), str):
            if o["OutputKey"] in out:
                return {}
            out[o["OutputKey"]] = o["OutputValue"]
    return out


def _parameters(items: object) -> dict[str, tuple[str, object]] | None:
    """ParameterKey -> (ParameterValue, ResolvedValue); None if anything is malformed or repeated."""
    if not isinstance(items, list):
        return None
    values: dict[str, tuple[str, object]] = {}
    for item in items:
        if not isinstance(item, dict):
            return None
        key, value = item.get("ParameterKey"), item.get("ParameterValue")
        if not isinstance(key, str) or key in values or not isinstance(value, str):
            return None
        values[key] = (value, item.get("ResolvedValue"))
    return values


def worker_arn(account: str, name: str, version: str) -> str:
    return f"arn:aws:lambda:{REGION}:{account}:function:{name}:{version}"


# ---------------------------------------------------------------- live schedules

# What each schedule must look like, from infra/lib/intraday-schedules-stack.ts.
# Schedule name -> (cron fields, worker mode).
DEFINITIONS = {
    "paperpilot-intraday-scan": ("45 9", "scan"),
    "paperpilot-intraday-monitor-open": ("46-59 9", "monitor"),
    "paperpilot-intraday-monitor-midday": ("* 10-14", "monitor"),
    "paperpilot-intraday-monitor-late": ("0-54 15", "monitor"),
    "paperpilot-intraday-early-exit": ("55 12", "exit"),
    "paperpilot-intraday-regular-exit": ("55 15", "exit"),
    "paperpilot-intraday-early-flat-check": ("10 13", "flat_check"),
    "paperpilot-intraday-regular-flat-check": ("10 16", "flat_check"),
    "paperpilot-intraday-missed-scan-check": ("0 10", "missed_scan"),
}
TARGET_KEYS = {"Arn", "RoleArn", "Input", "RetryPolicy", "DeadLetterConfig"}
# get-schedule fields that only describe the call or the clock, not what the schedule does.
VOLATILE = {"Arn", "CreationDate", "LastModificationDate", "State", "ResponseMetadata"}


def _settings(s: dict) -> dict:
    """Everything a schedule does, except its state and which version it calls."""
    out = {k: v for k, v in s.items() if k not in VOLATILE}
    if isinstance(out.get("Target"), dict):
        out["Target"] = {k: v for k, v in out["Target"].items() if k != "Arn"}
    return out


def _target_version(s: dict, account: str, name: str) -> str | None:
    """The numeric version a schedule calls, if it calls a published version of this worker."""
    arn = (s.get("Target") or {}).get("Arn") if isinstance(s.get("Target"), dict) else None
    m = re.fullmatch(rf"arn:aws:lambda:{REGION}:{re.escape(account)}:function:{re.escape(name)}:(?P<v>[0-9]+)",
                     str(arn or ""))
    return m["v"] if m and VERSION.fullmatch(m["v"]) else None


def schedule_problems(live: dict[str, object], account: str) -> list[str]:
    """Each live schedule does exactly what the stack defines (its state and version aside)."""
    found: list[str] = []
    if set(live) != set(SCHEDULES):
        missing, extra = sorted(set(SCHEDULES) - set(live)), sorted(set(live) - set(SCHEDULES))
        return [f"{STACK}: expected the nine intraday schedules (missing {missing}, extra {extra})"]
    roles, queues = set(), set()
    for name, s in live.items():
        if not isinstance(s, dict) or s.get("Name") != name or s.get("GroupName") != GROUP:
            found.append(f"{STACK}: can't read schedule {name}")
            continue
        if s.get("State") not in STATES:
            found.append(f"{STACK}: schedule {name} has state {s.get('State')!r}")
        time, mode = DEFINITIONS[name]
        t = s.get("Target") if isinstance(s.get("Target"), dict) else {}
        try:
            event = json.loads(t.get("Input") or "")
        except (TypeError, json.JSONDecodeError):
            event = None
        if (s.get("ScheduleExpression") != f"cron({time} ? * MON-FRI *)"
                or s.get("ScheduleExpressionTimezone") != "America/New_York"
                or s.get("FlexibleTimeWindow") != {"Mode": "OFF"}
                or s.get("StartDate") or s.get("EndDate") or s.get("KmsKeyArn")
                or s.get("ActionAfterCompletion", "NONE") != "NONE"
                or set(t) != TARGET_KEYS
                or event != {"workflow": "paperpilot-intraday-paper-v1", "mode": mode,
                             "scheduled_at": "<aws.scheduler.scheduled-time>"}
                or t.get("RetryPolicy") != {"MaximumEventAgeInSeconds": 60, "MaximumRetryAttempts": 0}
                or not isinstance(t.get("DeadLetterConfig"), dict)
                or set(t["DeadLetterConfig"]) != {"Arn"}):
            found.append(f"{STACK}: schedule {name}'s time, event, retry or delivery settings differ from the "
                         "stack; someone changed it by hand. Fix it by hand first")
            continue
        roles.add(t.get("RoleArn"))
        queues.add(t["DeadLetterConfig"].get("Arn"))
    if found:
        return found
    if len(roles) != 1 or not re.fullmatch(
            rf"arn:aws:iam::{re.escape(account)}:role/{STACK}-SchedulerRole[A-Za-z0-9-]*", str(next(iter(roles)))):
        found.append(f"{STACK}: the schedules don't all use the stack's scheduler role")
    if len(queues) != 1 or not re.fullmatch(
            rf"arn:aws:sqs:{REGION}:{re.escape(account)}:{STACK}-DeliveryFailures[A-Za-z0-9-]*",
            str(next(iter(queues)))):
        found.append(f"{STACK}: the schedules don't all use the stack's delivery-failure queue")
    return found


# ---------------------------------------------------------------- plan

def plan(worker_stack: object, schedules_stack: object, worker_version: object,
         live: dict[str, object], account: str) -> tuple[list[str], dict | None]:
    """What the schedules should be after the deploy, from what is deployed now."""
    found: list[str] = []
    if not isinstance(worker_stack, dict) or worker_stack.get("StackName") != WORKER_STACK:
        return [f"{STACK}: can't read the {WORKER_STACK} stack"], None
    if worker_stack.get("StackStatus") not in SETTLED - {"UPDATE_ROLLBACK_COMPLETE"}:
        return [f"{STACK}: {WORKER_STACK} is in state {worker_stack.get('StackStatus')}, "
                "so its version can't be trusted"], None
    outputs = _outputs(worker_stack)
    name, version = outputs.get("PaperWorkerName", ""), outputs.get("PaperWorkerVersion", "")
    if not WORKER_NAME.fullmatch(name):
        found.append(f"{STACK}: the worker stack's PaperWorkerName output isn't the paper worker")
    if not VERSION.fullmatch(version):
        found.append(f"{STACK}: the worker stack's PaperWorkerVersion output isn't a published version number")

    if not isinstance(schedules_stack, dict) or schedules_stack.get("StackName") != STACK:
        return found + [f"{STACK}: can't read the schedules stack"], None
    if schedules_stack.get("StackStatus") not in SETTLED:
        found.append(f"{STACK}: the schedules stack is in state {schedules_stack.get('StackStatus')}; "
                     "fix it by hand first")
    if not re.fullmatch(STACK_ID.format(region=REGION, acct=re.escape(account), stack=STACK),
                        str(schedules_stack.get("StackId") or "")):
        found.append(f"{STACK}: the schedules stack isn't in this account and region")
    previous = _parameters(schedules_stack.get("Parameters", [])) or {}
    old_name = previous.get("PaperWorkerName", ("", None))[0]
    old_version = previous.get("PaperWorkerVersion", ("", None))[0]
    email = previous.get("AlertEmail", ("", None))[0]
    if old_name != name:
        found.append(f"{STACK}: the schedules call worker {old_name!r}, but the worker stack is {name!r}; "
                     "changing the worker's name is a deploy by hand")
    if not VERSION.fullmatch(old_version):
        found.append(f"{STACK}: the schedules' current PaperWorkerVersion can't be read")
    elif VERSION.fullmatch(version) and int(version) < int(old_version):
        found.append(f"{STACK}: the worker stack's version {version} is older than the schedules' "
                     f"{old_version}; moving back is a deploy by hand")
    if not email:
        found.append(f"{STACK}: the schedules stack's AlertEmail can't be read")

    if (not isinstance(worker_version, dict) or worker_version.get("FunctionName") != name
            or worker_version.get("Version") != version
            or worker_version.get("FunctionArn") != worker_arn(account, name, version)):
        found.append(f"{STACK}: worker version {version or '?'} isn't a published version of {name or '?'} "
                     "in this account and region")

    sched_found = schedule_problems(live, account)
    found.extend(sched_found)
    if not sched_found:
        # Every schedule must call the version the stack says it does. A different, mixed,
        # unpublished or foreign target means someone changed it by hand: stop.
        targets = {n: _target_version(s, account, old_name) for n, s in live.items()}
        if any(v is None for v in targets.values()):
            found.append(f"{STACK}: a schedule calls something other than a numbered version of {old_name}")
        elif set(targets.values()) != {old_version}:
            found.append(f"{STACK}: the schedules call versions {sorted(set(targets.values()), key=int)}, but the "
                         f"stack says {old_version}; someone moved them by hand. Fix it by hand first")
    if found:
        return found, None
    expected = {"account": account, "worker_name": name, "worker_version": version,
                "previous_version": old_version,
                "states": {n: live[n]["State"] for n in SCHEDULES},
                "settings": {n: _settings(live[n]) for n in SCHEDULES}}
    return [], expected


def parameter_lines(expected: dict) -> list[str]:
    """Values for `cdk deploy --parameters`; name and alert address are passed as they are now."""
    lines = [f"{STACK}:PaperWorkerVersion={expected['worker_version']}"]
    for sched_name, param in SCHEDULES.items():
        lines.append(f"{STACK}:{param}={expected['states'][sched_name]}")
    return lines


# ---------------------------------------------------------------- change set

def _schedules(template: dict) -> dict[str, tuple[str, dict]]:
    """Schedule name -> (logical ID, properties)."""
    out: dict[str, tuple[str, dict]] = {}
    for logical, r in (template.get("Resources") or {}).items():
        if isinstance(r, dict) and r.get("Type") == "AWS::Scheduler::Schedule":
            props = r.get("Properties") if isinstance(r.get("Properties"), dict) else {}
            name = props.get("Name")
            out[name if isinstance(name, str) else f"?{logical}"] = (logical, props)
    return out


def _policies(template: dict) -> list[str]:
    return [k for k, r in (template.get("Resources") or {}).items()
            if isinstance(r, dict) and r.get("Type") == "AWS::IAM::Policy"]


def _invoke_statements(policy: dict) -> list[dict]:
    statements = (((policy.get("Properties") or {}).get("PolicyDocument") or {}).get("Statement") or [])
    return [s for s in statements if isinstance(s, dict) and s.get("Action") == "lambda:InvokeFunction"]


def _pinned_arn(template: dict) -> tuple[list[str], object]:
    """Every schedule must call the same ARN, ending in PaperWorkerName ':' PaperWorkerVersion."""
    arns = [p.get("Target", {}).get("Arn") if isinstance(p.get("Target"), dict) else None
            for _, p in _schedules(template).values()]
    if not arns or any(a != arns[0] for a in arns):
        return ["the schedules don't all call the same worker"], None
    arn = arns[0]
    parts = arn.get("Fn::Join") if isinstance(arn, dict) and set(arn) == {"Fn::Join"} else None
    if (not isinstance(parts, list) or len(parts) != 2 or parts[0] != "" or not isinstance(parts[1], list)
            or parts[1][-3:] != [{"Ref": "PaperWorkerName"}, ":", {"Ref": "PaperWorkerVersion"}]
            or not any(isinstance(p, str) and p.endswith(":function:") for p in parts[1][:-3])):
        return ["the schedules' target isn't the worker pinned to PaperWorkerVersion"], None
    return [], arn


def _versions_arn(pinned: dict) -> dict:
    """The same function, any published version: ...:function:<PaperWorkerName>:*"""
    parts = pinned["Fn::Join"][1]
    return {"Fn::Join": ["", [*parts[:-2], ":*"]]}


def _normalized(template: dict, versions_ok: tuple) -> object:
    """The template without the parts this deploy may change (checked on their own)."""
    t = copy.deepcopy(template)
    params = t.get("Parameters")
    if isinstance(params, dict):
        for p in STATE_PARAMETERS:
            params.pop(p, None)
    for _, (logical, _) in _schedules(t).items():
        t["Resources"][logical].get("Properties", {}).pop("State", None)
    for logical in _policies(t):
        for s in _invoke_statements(t["Resources"][logical]):
            if s.get("Resource") in versions_ok:
                s["Resource"] = "<the worker's invoke permission>"
    meta = (t.get("Resources") or {}).get("CDKMetadata")
    if isinstance(meta, dict) and isinstance(meta.get("Properties"), dict):
        meta["Properties"].pop("Analytics", None)
    return t


def template_problems(template: object, previous: object) -> list[str]:
    if not isinstance(template, dict) or not isinstance(template.get("Resources"), dict):
        return [f"{STACK}: the change set's template can't be read"]
    if not isinstance(previous, dict) or not isinstance(previous.get("Resources"), dict):
        return [f"{STACK}: the deployed template can't be read"]
    if template.get("Transform") or any(not isinstance(r, dict) for r in template["Resources"].values()):
        return [f"{STACK}: the template has a transform or an unreadable resource"]
    if any(r.get("Type") == "AWS::CloudFormation::Stack" for r in template["Resources"].values()):
        return [f"{STACK}: nested stacks aren't allowed"]
    found: list[str] = []
    schedules = _schedules(template)
    if set(schedules) != set(SCHEDULES):
        return [f"{STACK}: the template doesn't hold exactly the nine intraday schedules"]
    groups = [k for k, r in template["Resources"].items() if r.get("Type") == "AWS::Scheduler::ScheduleGroup"]
    for sched_name, (_, props) in schedules.items():
        if len(groups) != 1 or props.get("GroupName") != {"Ref": groups[0]}:
            found.append(f"{STACK}: schedule {sched_name} isn't in the stack's schedule group")
        if props.get("State") != {"Ref": SCHEDULES[sched_name]}:
            found.append(f"{STACK}: schedule {sched_name}'s state isn't its {SCHEDULES[sched_name]} parameter")
    params = template.get("Parameters") or {}
    for p in sorted(STATE_PARAMETERS):
        d = params.get(p)
        if not isinstance(d, dict) or d.get("Type") != "String" or d.get("AllowedValues") != list(STATES) \
                or d.get("Default") != "DISABLED" or set(d) - {"Type", "AllowedValues", "Default", "Description"}:
            found.append(f"{STACK}: parameter {p} isn't ENABLED/DISABLED with DISABLED as its default")
    arn_found, pinned = _pinned_arn(template)
    found.extend(f"{STACK}: {p}" for p in arn_found)
    if pinned is None:
        return found
    _, old_pinned = _pinned_arn(previous)
    if old_pinned != pinned:
        found.append(f"{STACK}: the schedules' target changes shape, not only its version")
    versions = _versions_arn(pinned)
    policies = _policies(template)
    if len(policies) != 1:
        found.append(f"{STACK}: expected one IAM policy, found {len(policies)}")
    else:
        invokes = _invoke_statements(template["Resources"][policies[0]])
        if len(invokes) != 1 or invokes[0].get("Resource") != versions or invokes[0].get("Effect") != "Allow" \
                or set(invokes[0]) - {"Action", "Effect", "Resource"}:
            found.append(f"{STACK}: the invoke permission isn't exactly the worker's published versions")
    # The deployed template may have the old exact-version permission; the new one is
    # checked above. Either way, nothing else may differ.
    if _normalized(previous, (pinned, versions)) != _normalized(template, (versions,)):
        found.append(f"{STACK}: the template changes more than the schedules' state parameters "
                     "and the worker's invoke permission; that needs a reviewed deploy by hand")
    return found


def change_set_problems(expected: dict, change_set: object, template: object, previous_template: object,
                        previous_stack: object, account: str) -> list[str]:
    if not isinstance(expected, dict) or expected.get("account") != account:
        return [f"{STACK}: the plan is for another account"]
    if not isinstance(change_set, dict):
        return [f"{STACK}: the change set isn't a JSON object"]
    if change_set.get("StackName") != STACK:
        return [f"{STACK}: the change set is for stack {change_set.get('StackName')!r}"]
    acct = re.escape(account)
    if not re.fullmatch(CHANGE_SET_ID.format(region=REGION, acct=acct), str(change_set.get("ChangeSetId") or "")):
        return [f"{STACK}: the change set ID isn't one in this account and region"]
    stack_id = str(change_set.get("StackId") or "")
    if not re.fullmatch(STACK_ID.format(region=REGION, acct=acct, stack=STACK), stack_id):
        return [f"{STACK}: the change set's stack isn't {STACK} in this account and region"]
    if not isinstance(previous_stack, dict) or previous_stack.get("StackId") != stack_id:
        return [f"{STACK}: the deployed stack doesn't match the change set's stack"]
    if change_set.get("Status") != "CREATE_COMPLETE" or change_set.get("ExecutionStatus") != "AVAILABLE":
        return [f"{STACK}: the change set isn't ready to run"]
    if change_set.get("NextToken"):
        return [f"{STACK}: the change set has more pages than were checked"]
    if change_set.get("ParentChangeSetId") or change_set.get("RootChangeSetId") not in (
            None, "", change_set.get("ChangeSetId")):
        return [f"{STACK}: nested stacks aren't allowed"]

    found: list[str] = []
    # Parameters: only the version and the nine states may differ from what's deployed,
    # and each must be exactly what the plan read.
    new = _parameters(change_set.get("Parameters", []))
    old = _parameters(previous_stack.get("Parameters", []))
    if new is None or old is None:
        return [f"{STACK}: the parameters can't be read"]
    deployed = old.get("PaperWorkerVersion", ("",))[0]
    if deployed != expected["previous_version"] or not VERSION.fullmatch(deployed) \
            or int(deployed) > int(expected["worker_version"]):
        found.append(f"{STACK}: the deployed stack is on version {deployed}, not the {expected['previous_version']} "
                     "the plan read, or it is newer than the planned version")
    want = {"PaperWorkerVersion": expected["worker_version"]}
    want.update({param: expected["states"][name] for name, param in SCHEDULES.items()})
    if set(new) != set(old) | STATE_PARAMETERS:
        found.append(f"{STACK}: the change set's parameters aren't the deployed ones plus the nine states")
    for key in sorted(set(new)):
        if key in want:
            if new[key][0] != want[key]:
                found.append(f"{STACK}: parameter {key} isn't the planned value")
        elif key not in old or new[key][0] != old[key][0]:
            found.append(f"{STACK}: changes parameter {key}, which only a deploy by hand may change")
    if new.get("PaperWorkerName", ("",))[0] != expected["worker_name"]:
        found.append(f"{STACK}: the schedules would call another worker")

    found.extend(template_problems(template, previous_template))
    sched_ids = {logical for logical, _ in _schedules(template).values()} if isinstance(template, dict) else set()
    policy_ids = set(_policies(template)) if isinstance(template, dict) else set()
    changes = change_set.get("Changes")
    if not isinstance(changes, list) or not changes:
        return found + [f"{STACK}: the change set lists no changes"]
    for item in changes:
        rc = item.get("ResourceChange") if isinstance(item, dict) else None
        if not isinstance(rc, dict) or item.get("Type") != "Resource" or rc.get("ChangeSetId"):
            found.append(f"{STACK}: unrecognised change set entry")
            continue
        logical, rtype, action = rc.get("LogicalResourceId"), rc.get("ResourceType"), rc.get("Action")
        label = f"{action} {rtype} {logical}"
        # CloudFormation flags the CDK analytics resource as a conditional replacement
        # (seen in run #20); that is telemetry, so only it may carry that flag.
        analytics = rtype == "AWS::CDK::Metadata" and logical == "CDKMetadata"
        if rtype == "AWS::Scheduler::Schedule" and logical in sched_ids:
            allowed = {"State", "Target"}
        elif rtype == "AWS::IAM::Policy" and logical in policy_ids:
            allowed = {"PolicyDocument"}
        elif analytics:
            allowed = {"Analytics"}
        else:
            found.append(f"{STACK}: {str(action).lower()} on a resource that isn't on the allowlist: {label}")
            continue
        replacement = ("False", "Conditional") if analytics else ("False",)
        recreation = ("Never", "Conditionally") if analytics else ("Never",)
        if action != "Modify" or rc.get("Replacement") not in replacement:
            found.append(f"{STACK}: only in-place changes may run automatically: {label} "
                         f"(replacement {rc.get('Replacement')})")
            continue
        if rc.get("Scope") != ["Properties"]:
            found.append(f"{STACK}: changes more than properties: {label}")
            continue
        details = rc.get("Details")
        if not isinstance(details, list) or not details:
            found.append(f"{STACK}: a change with no details: {label}")
            continue
        names = set()
        for d in details:
            t = d.get("Target") if isinstance(d, dict) else None
            if not isinstance(t, dict) or t.get("Attribute") != "Properties" \
                    or t.get("RequiresRecreation") not in recreation:
                names.add(None)
            else:
                names.add(t.get("Name"))
        if names - allowed:
            found.append(f"{STACK}: changes {sorted(str(n) for n in names - allowed)} on {label}")
    return found


# ---------------------------------------------------------------- before and after the run

def live_problems(expected: dict, live: dict[str, object], account: str, pinned: bool) -> list[str]:
    """Each schedule still has its planned state and settings, and calls the planned version:
    the old one before the run, the new one after it (pinned)."""
    if expected.get("account") != account:
        return [f"{STACK}: the plan is for another account"]
    found = schedule_problems(live, account)
    if found:
        return found
    want = expected["worker_version"] if pinned else expected["previous_version"]
    for name in SCHEDULES:
        s = live[name]
        if s.get("State") != expected["states"][name]:
            found.append(f"{STACK}: schedule {name} is {s.get('State')}, but it was "
                         f"{expected['states'][name]} when this deploy started")
        if _settings(s) != expected["settings"][name]:
            found.append(f"{STACK}: schedule {name}'s settings changed since this deploy started")
        if _target_version(s, account, expected["worker_name"]) != want:
            found.append(f"{STACK}: schedule {name} doesn't call worker version {want}")
    return found


def preflight_problems(expected: dict, live: dict[str, object], worker_stack: object,
                       schedules_stack: object, account: str) -> list[str]:
    """Right before the change set runs: nothing moved since the plan."""
    found = live_problems(expected, live, account, pinned=False)
    outputs = _outputs(worker_stack)
    if (not isinstance(worker_stack, dict) or worker_stack.get("StackStatus") not in SETTLED - {"UPDATE_ROLLBACK_COMPLETE"}
            or outputs.get("PaperWorkerName") != expected["worker_name"]
            or outputs.get("PaperWorkerVersion") != expected["worker_version"]):
        found.append(f"{STACK}: the worker stack changed since the plan (another deploy?)")
    params = _parameters(schedules_stack.get("Parameters", [])) if isinstance(schedules_stack, dict) else None
    if (not isinstance(schedules_stack, dict) or schedules_stack.get("StackStatus") not in SETTLED or params is None
            or params.get("PaperWorkerVersion", ("",))[0] != expected["previous_version"]):
        found.append(f"{STACK}: the schedules stack changed since the plan (another deploy?)")
    return found


# ---------------------------------------------------------------- command line

def _load(path: str) -> object:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    # GetTemplate TemplateBody is a string; the CLI may serialize it once more.
    return json.loads(data) if isinstance(data, str) else data


def _load_live(directory: str) -> dict[str, object]:
    live: dict[str, object] = {}
    for name in SCHEDULES:
        path = Path(directory) / f"{name}.json"
        if path.exists():
            live[name] = _load(str(path))
    return live


def _report(found: list[str], ok: str) -> int:
    if found:
        print("Schedules not moved. These need a look by hand:")
        for p in found:
            print(f"  - {p}")
        return 1
    print(ok)
    return 0


def main(argv: list[str]) -> int:
    args = list(argv[1:])
    account = ""
    if "--account" in args:
        i = args.index("--account")
        account = args[i + 1] if i + 1 < len(args) else ""
        del args[i:i + 2]
    pinned = "--pinned" in args
    if pinned:
        args.remove("--pinned")
    if not re.fullmatch(r"\d{12}", account) or not args:
        print(__doc__, file=sys.stderr)
        return 2
    cmd, rest = args[0], args[1:]
    try:
        if cmd == "plan" and len(rest) == 5:
            out_dir, worker, schedules, version, live_dir = rest
            found, expected = plan(_load(worker), _load(schedules), _load(version), _load_live(live_dir), account)
            if expected is not None:
                Path(out_dir, "expected.json").write_text(json.dumps(expected, indent=2, sort_keys=True))
                Path(out_dir, "parameters.txt").write_text("\n".join(parameter_lines(expected)) + "\n")
                for name, state in expected["states"].items():
                    print(f"  {name}: {state}")
                print(f"Planned: schedules move from worker version {expected['previous_version']} "
                      f"to {expected['worker_version']}, each keeping the state above.")
            return _report(found, f"{STACK}: plan ready")
        if cmd == "check" and len(rest) == 5:
            exp, cs, tpl, prev_tpl, prev_stack = rest
            found = change_set_problems(_load(exp), _load(cs), _load(tpl), _load(prev_tpl), _load(prev_stack),
                                        account)
            return _report(found, f"{STACK}: the change set only moves the worker version and keeps every "
                                  "schedule's state; safe to deploy automatically")
        if cmd == "preflight" and len(rest) == 4:
            exp, live_dir, worker, schedules = rest
            found = preflight_problems(_load(exp), _load_live(live_dir), _load(worker), _load(schedules), account)
            return _report(found, f"{STACK}: nothing changed since the plan")
        if cmd == "live" and len(rest) == 2:
            exp, live_dir = rest
            expected = _load(exp)
            found = live_problems(expected, _load_live(live_dir), account, pinned)
            ok = (f"{STACK}: all nine schedules call worker version {expected['worker_version']} and kept "
                  "their state and settings" if pinned else f"{STACK}: no schedule changed since the plan")
            return _report(found, ok)
    except (OSError, json.JSONDecodeError, KeyError, TypeError, AttributeError) as exc:
        print(f"Schedules not moved: can't read the inputs ({type(exc).__name__}: {exc}).")
        return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
