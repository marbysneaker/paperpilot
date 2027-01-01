#!/usr/bin/env python3
"""Decide whether a deploy is safe to run without a person reviewing it.

Usage:
  python scripts/ci_deploy_guard.py STACK DIFF_FILE [--account ACCOUNT_ID]  # cdk diff --no-color output
  python scripts/ci_deploy_guard.py --change-set STACK CHANGE_SET_JSON TEMPLATE_JSON --account ACCOUNT_ID
      # CHANGE_SET_JSON: aws cloudformation describe-change-set, by the change set's ID
      # TEMPLATE_JSON: that change set's template (get-template --change-set-name ID)

Exit 0 means only allowlisted changes; exit 1 prints why not. Both checks fail
closed: anything they don't recognise needs a reviewed deploy by hand. The
change-set check is the one that authorises a deploy, because the workflow
executes exactly that change set.

Allowed automatically, and nothing else:
- No changes.
- CDK-only analytics metadata changes and proven unchanged daily Lambda ARN references,
  checked against the deployed template and parameters, not actual scheduler or IAM edits.
- A new copy of a known Lambda's code: `PaperPilot/WeeklyPaperTrade` or
  `PaperPilotIntradayWorker/Worker`, with only `Code` (and the asset `Metadata`)
  changing. Any other property, such as `Environment` (kill switch parameter,
  secret name, broker address, budget, loss limit, account),
  `ReservedConcurrentExecutions`, `Role`, `Timeout` or `Runtime`, is blocked.
- One-time, and only on `PaperPilotIntradayWorker` / `Worker`: removing the
  Lambda environment key `EXPECTED_ACCOUNT` (removal only, that key only).
  The worker now reads the paper account number from Secrets Manager, so this
  one environment removal must be allowed for the automatic deploy that
  migrates it. The change-set check allows it only while the deployed template
  still has `EXPECTED_ACCOUNT`; after that removal the exception cannot fire
  again. That removal is allowed only with the matched retained-old/new worker
  version pair, the retry qualifier moving to the new version, and the version
  output pointing at the new version. A value change, any other environment
  key, any other stack, a removal without that version pair, or any other
  resource change riding along is still blocked.
- On `PaperPilotIntradayWorker` only, the worker's new published version as one
  matched pair: exactly one new `Worker/CurrentVersion` added and exactly one old
  one removed and retained (`orphan`, or `PolicyAction: Retain` in a change set,
  never `destroy`). With that pair, the worker's `EventInvokeConfig` may be replaced
  only because its `Qualifier` moves from the old version to the new one, and the
  `PaperWorkerVersion` output may follow the new version.
- One-time PP-57 failure notification budget migration: exact reviewed new table,
  private retained queue and alarm, scoped grants and SNS-to-SQS destination
  change. The full previous/proposed template comparison and ordinary code/version
  checks must both pass; no other change, partial migration, or repeat allowed.
- On `PaperPilotIntradayWorker` only, adding the scanner heartbeat alarm
  (`ScheduleHeartbeatAlarm`): an `Add`, never a change or removal, and in the
  template it must be exactly `HEARTBEAT_ALARM` below (metric math on the
  worker's own invocations, one action: the stack's own notifications topic).
  An alarm can't trade or change anything; any other alarm, or any edit to this
  one, still needs a reviewed deploy by hand.

`PaperPilotDashboard` (the read-only dashboard, issue #17) has its own rules, because it
can be created by the pipeline: see `_dashboard_template_problems`. Its change set may
add, change or remove only the dashboard's own kinds of resources (page bucket,
CloudFront, Cognito, HTTP API, its Lambdas and their roles), never a bot resource, and its
template must keep the reader read-only: no IAM role trusted by anything but Lambda, no
write, secret, invoke or schedule permission, the sign-in admin-only with MFA on, and
only GET routes behind a JWT authorizer. Deleting or replacing its user pool is blocked.

`PaperPilotAgentAccess` (the local agent's fenced access) can be created by the pipeline
too: see `agent_template_problems`. Only adds and in-place changes run automatically, never a
removal or replacement. Its template may hold only its own kinds of resources (never an access
key or login), exactly three roles each trusted by its one principal, an agent role whose allows
stay on infra/agent-access-actions.json and whose required denies stay, an operator limited to
the twelve bot schedules and two scheduler roles that the deploy variables name, and an armed
freeze: a deny-everything policy that the budget action attaches automatically.

Blocked, among everything else: any kill switch parameter, the Alpaca keys secret,
any schedule, IAM changes other than the exact PP-57 migration, versions on the daily stack, an unpaired or deleted
version, any other added, removed or replaced resource, an empty section, and an
empty, unreadable, truncated or mismatched diff or change set.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
RESOURCE_LINE = re.compile(
    r"^\[(?P<op>[+~-])\] (?P<type>AWS::[A-Za-z0-9]+::[A-Za-z0-9]+) (?P<path>\S+) (?P<logical>\S+)(?: (?P<flag>.+))?$")
# First-level property under a resource, e.g. " ├─ [~] Code" or " └─ [~] Qualifier (requires replacement)".
TOP_PROPERTY = re.compile(r"^ [├└]─ \[(?P<op>[+~-])\] (?P<name>[A-Za-z0-9]+)(?P<rest>.*)$")
DEEPER = re.compile(r"^ +\S")  # nested property lines and their values are indented
OUTPUT_LINE = re.compile(r"^\[(?P<op>[+~-])\] Output (?P<name>\S+)(?P<rest>.*)$")
NO_DIFF = "There were no differences"
KNOWN_SECTIONS = {
    "Resources", "Outputs", "Parameters", "Conditions", "Mappings", "Other Changes",
    "IAM Statement Changes", "IAM Policy Changes", "Security Group Changes",
}
REVIEW_SECTIONS = KNOWN_SECTIONS - {"Resources", "Outputs"}
NOISE = re.compile(
    r"^(✨\s+Number of stacks with differences: \d+"
    r"|Hold on while we create a read-only change set.*"
    r"|Creating a change set.*"
    r"|Could not create a change set.*"
    r"|Bundling asset .*"
    r"|AI agent detected"
    r"|WARNING: .*"
    r"|.*feature flags are not configured.*"
    r")$")
PROTECTED_TYPES = {
    "AWS::SSM::Parameter": "a kill switch parameter",
    "AWS::SecretsManager::Secret": "the Alpaca keys secret",
    "AWS::Scheduler::Schedule": "a trading schedule",
    "AWS::Scheduler::ScheduleGroup": "the schedule group",
}
REGION = "us-west-2"
REPLACE_FLAG = re.compile(r"\b(replace|may replace|requires replacement|may be replaced)\b", re.IGNORECASE)

# What each stack may change automatically. Logical IDs come from the synthesized templates.
STACKS = {
    "PaperPilot": {
        "functions": {"PaperPilot/WeeklyPaperTrade": "WeeklyPaperTrade22736586"},
    },
    "PaperPilotIntradayWorker": {
        "functions": {"PaperPilotIntradayWorker/Worker": "Worker11F36D0F"},
        "version_path": "PaperPilotIntradayWorker/Worker/CurrentVersion",
        "version_id": re.compile(r"^WorkerCurrentVersion8AEC97EC[0-9a-f]{32}$"),
        "config_path": "PaperPilotIntradayWorker/Worker/CurrentVersion/EventInvokeConfig",
        "config_id": "WorkerCurrentVersionEventInvokeConfig213850B8",
        "version_output": "PaperWorkerVersion",
        # path in `cdk diff` -> logical ID; the template must hold exactly HEARTBEAT_ALARM there
        "alarms": {"PaperPilotIntradayWorker/ScheduleHeartbeatAlarm": "ScheduleHeartbeatAlarm8852FF3C"},
    },
}
# The scanner heartbeat alarm, exactly as infra/lib/intraday-worker-stack.ts synthesizes it
# (tests/fixtures/heartbeat_alarm.json; the infra test checks the synth against the same file).
HEARTBEAT_ALARM = {
    "Type": "AWS::CloudWatch::Alarm",
    "Properties": {
        "AlarmActions": [{"Ref": "Notifications87298708"}],
        "AlarmDescription": "PaperPilot intraday: the scanner schedules stopped invoking the worker "
                            "(no runs in two market hours in a row on a weekday)",
        "ComparisonOperator": "LessThanThreshold",
        "DatapointsToAlarm": 2,
        "EvaluationPeriods": 2,
        "Metrics": [
            {"Expression": "IF(DAY(FILL(invocations, 0)) < 6 AND HOUR(FILL(invocations, 0)) >= 15 AND "
                           "HOUR(FILL(invocations, 0)) <= 19, FILL(invocations, 0), 1)",
             "Id": "expr_1", "Label": "Worker invocations in market hours (1 outside them)", "ReturnData": True},
            {"Id": "invocations",
             "MetricStat": {"Metric": {"Dimensions": [{"Name": "FunctionName", "Value": {"Ref": "Worker11F36D0F"}}],
                                       "MetricName": "Invocations", "Namespace": "AWS/Lambda"},
                            "Period": 3600, "Stat": "Sum"},
             "ReturnData": False},
        ],
        "Threshold": 1,
        "TreatMissingData": "breaching",
    },
    "Metadata": {"aws:cdk:path": "PaperPilotIntradayWorker/ScheduleHeartbeatAlarm/Resource"},
}
ALARM_SHAPES = {"ScheduleHeartbeatAlarm8852FF3C": HEARTBEAT_ALARM}
DASHBOARD = "PaperPilotDashboard"
STACKS[DASHBOARD] = {"dashboard": True}
AGENT_STACK = "PaperPilotAgentAccess"
STACKS[AGENT_STACK] = {"agent": True}
CODE_PROPERTIES = {"Code", "Metadata"}
# One-time migration: the worker stops taking the paper account from Lambda env.
WORKER_STACK = "PaperPilotIntradayWorker"
WORKER_FN = "Worker11F36D0F"
WORKER_PATH = "PaperPilotIntradayWorker/Worker"
EXPECTED_ACCOUNT_ENV = "EXPECTED_ACCOUNT"
ASSET_METADATA_KEYS = {"aws:asset:path", "aws:asset:property", "aws:asset:is-bundled"}
# cdk diff prints a removed map key as "[-] Removed: .KEY" (aws-cdk cloudformation-diff).
ENV_REMOVAL_LINE = re.compile(r"^\[-\] Removed: \.EXPECTED_ACCOUNT$")
ENV_ANY_CHANGE = re.compile(r"^\[[+~-]\] ")


def _version_pair(stack: str, rules: dict, added: list[dict], removed: list[dict],
                  retained) -> tuple[list[str], tuple[str, str] | None]:
    """The worker's version change must be none, or exactly one new and one kept old version."""
    if not added and not removed:
        return [], None
    if "version_id" not in rules:
        return [f"{stack}: has a Lambda version change, which this stack never makes"], None
    found: list[str] = []
    for v in added + removed:
        if not rules["version_id"].match(v["logical"]) or v.get("path", rules["version_path"]) != rules["version_path"]:
            found.append(f"{stack}: a Lambda version that isn't the worker's current version: {v['line']}")
    for v in removed:
        if not retained(v):
            found.append(f"{stack}: deletes a worker version instead of keeping it (schedules may use it): {v['line']}")
    if len(added) != 1 or len(removed) != 1:
        found.append(f"{stack}: worker versions must change as one new version and one kept old version "
                     f"(got {len(added)} added, {len(removed)} removed)")
    if found:
        return found, None
    return [], (removed[0]["logical"], added[0]["logical"])


def _strip_tree(line: str) -> str:
    return re.sub(r"^[\s│]*[├└]─\s*", "", line).strip()


def _diff_depth(line: str) -> int:
    """Column of the change tag; nested cdk diff lines sit further right."""
    i = line.find("[")
    return i if i >= 0 else len(line)


def _environment_subtree(body: list[str]) -> list[str] | None:
    start = None
    env_indent = 0
    for i, line in enumerate(body):
        parsed = TOP_PROPERTY.match(line)
        if parsed and parsed["name"] == "Environment":
            start = i
            env_indent = _diff_depth(line)
            break
    if start is None:
        return None
    sub = [body[start]]
    for line in body[start + 1:]:
        if TOP_PROPERTY.match(line) or _diff_depth(line) <= env_indent:
            break
        sub.append(line)
    return sub


def _diff_expected_account_removal(stack: str, resource: dict) -> bool:
    """True only for the one-time worker EXPECTED_ACCOUNT removal in cdk diff text."""
    if stack != WORKER_STACK:
        return False
    if resource.get("path") != WORKER_PATH or resource.get("logical") != WORKER_FN:
        return False
    names = {name for _, name, _ in resource["props"]}
    if "Environment" not in names or names - (CODE_PROPERTIES | {"Environment"}):
        return False
    env_ops = [(op, rest) for op, name, rest in resource["props"] if name == "Environment"]
    if env_ops != [("~", "")]:
        return False
    subtree = _environment_subtree(resource.get("body") or [])
    if not subtree:
        return False
    changes = [_strip_tree(line) for line in subtree[1:] if ENV_ANY_CHANGE.match(_strip_tree(line))]
    if len(changes) != 2:
        return False
    if changes[0] not in ("[~] .Variables:", "[~] .Variables"):
        return False
    return bool(ENV_REMOVAL_LINE.match(changes[1]))


def _worker_env_vars(template: object) -> dict | None:
    if not isinstance(template, dict) or not isinstance(template.get("Resources"), dict):
        return None
    fn = template["Resources"].get(WORKER_FN)
    if not isinstance(fn, dict) or fn.get("Type") != "AWS::Lambda::Function":
        return None
    props = fn.get("Properties")
    if not isinstance(props, dict):
        return None
    env = props.get("Environment")
    if env is None:
        return {}
    if not isinstance(env, dict):
        return None
    variables = env.get("Variables")
    if variables is None:
        return {}
    return variables if isinstance(variables, dict) else None


def _fn_without_code_env_assets(resource: object) -> dict | None:
    """Lambda fields other than Code, Environment, and Metadata (asset hashes / Checkov skip)."""
    if not isinstance(resource, dict):
        return None
    copied = json.loads(json.dumps(resource))
    props = copied.get("Properties")
    if isinstance(props, dict):
        props.pop("Code", None)
        props.pop("Environment", None)
    copied.pop("Metadata", None)
    return copied


def _one_time_expected_account_removal(previous_template: object, template: object) -> bool:
    """Deployed worker still has EXPECTED_ACCOUNT; the new template drops only that key."""
    old_vars = _worker_env_vars(previous_template)
    new_vars = _worker_env_vars(template)
    if not isinstance(old_vars, dict) or not isinstance(new_vars, dict):
        return False
    if EXPECTED_ACCOUNT_ENV not in old_vars or EXPECTED_ACCOUNT_ENV in new_vars:
        return False
    old_rest = {k: v for k, v in old_vars.items() if k != EXPECTED_ACCOUNT_ENV}
    if old_rest != new_vars:
        return False
    old_fn = previous_template["Resources"].get(WORKER_FN) if isinstance(previous_template, dict) else None
    new_fn = template["Resources"].get(WORKER_FN) if isinstance(template, dict) else None
    if _fn_without_code_env_assets(old_fn) != _fn_without_code_env_assets(new_fn):
        return False
    old_env = ((old_fn or {}).get("Properties") or {}).get("Environment")
    new_env = ((new_fn or {}).get("Properties") or {}).get("Environment")
    stripped = _environment_without_expected_account(old_env)
    # CloudFormation Lambda Environment may only contain Variables; compare the
    # complete object anyway, after removing exactly Variables.EXPECTED_ACCOUNT.
    return stripped is not None and stripped == new_env


def _environment_without_expected_account(env: object) -> dict | None:
    if not isinstance(env, dict):
        return None
    copied = json.loads(json.dumps(env))
    variables = copied.get("Variables")
    if not isinstance(variables, dict) or EXPECTED_ACCOUNT_ENV not in variables:
        return None
    variables = dict(variables)
    variables.pop(EXPECTED_ACCOUNT_ENV)
    copied["Variables"] = variables
    return copied


# ---------------------------------------------------------------- cdk diff text

def _clean(text: str) -> list[str]:
    return [ANSI.sub("", line).rstrip() for line in text.splitlines()]


def _resources(lines: list[str]) -> list[dict]:
    """Group the Resources section into entries with their properties and nested lines."""
    out: list[dict] = []
    for line in lines:
        m = RESOURCE_LINE.match(line)
        if m:
            out.append({**m.groupdict(), "flag": m["flag"] or "", "line": line,
                        "props": [], "body": [], "unparsed": []})
            continue
        if not out:
            out.append({"type": None, "line": line})
            continue
        p = TOP_PROPERTY.match(line)
        if p:
            out[-1]["props"].append((p["op"], p["name"], p["rest"].strip()))
            out[-1]["body"].append(line)
        elif DEEPER.match(line):
            out[-1]["body"].append(line)
        else:
            out[-1]["unparsed"].append(line)
    return out



# PP-57: a one-time, exact infrastructure migration. Diff text is only a
# preliminary shape check; the complete previous/proposed templates and concrete
# change set below must match the reviewed delta before anything executes.
ALERT_TABLE = "FailureAlertBudget6133FE1C"
ALERT_QUEUE = "WorkerExecutionFailures65CF7499"
ALERT_QUEUE_POLICY = "WorkerExecutionFailuresPolicy808D4C30"
ALERT_QUEUE_ALARM = "WorkerExecutionFailureQueueAlarm17B6F402"
ALERT_LATEST_CONFIG = "WorkerEventInvokeConfig3C332003"
ALERT_ROLE_POLICY = {
    "PaperPilot": ("WeeklyPaperTradeServiceRoleDefaultPolicy9491B523",
                   "PaperPilot/WeeklyPaperTrade/ServiceRole/DefaultPolicy"),
    "PaperPilotIntradayWorker": ("WorkerServiceRoleDefaultPolicyAE71B5FA",
                                 "PaperPilotIntradayWorker/Worker/ServiceRole/DefaultPolicy"),
}
ALERT_ADDITIONS = {
    "PaperPilot": {ALERT_TABLE: ("AWS::DynamoDB::Table", "PaperPilot/FailureAlertBudget")},
    "PaperPilotIntradayWorker": {
        ALERT_QUEUE: ("AWS::SQS::Queue", "PaperPilotIntradayWorker/WorkerExecutionFailures"),
        ALERT_QUEUE_POLICY: ("AWS::SQS::QueuePolicy", "PaperPilotIntradayWorker/WorkerExecutionFailures/Policy"),
        ALERT_QUEUE_ALARM: ("AWS::CloudWatch::Alarm", "PaperPilotIntradayWorker/WorkerExecutionFailureQueueAlarm"),
    },
}
ALERT_TOPIC = {"Ref": "Notifications87298708"}
ALERT_QUEUE_ARN = {"Fn::GetAtt": [ALERT_QUEUE, "Arn"]}
ALERT_TABLE_SHAPE = {
    "Type": "AWS::DynamoDB::Table",
    "Properties": {"AttributeDefinitions": [{"AttributeName": "pk", "AttributeType": "S"}],
                   "BillingMode": "PAY_PER_REQUEST", "KeySchema": [{"AttributeName": "pk", "KeyType": "HASH"}],
                   "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": True},
                   "TableName": "paperpilot-failure-alert-budget",
                   "TimeToLiveSpecification": {"AttributeName": "expires_at", "Enabled": True}},
    "UpdateReplacePolicy": "Retain", "DeletionPolicy": "Retain",
}
ALERT_QUEUE_SHAPE = {"Type": "AWS::SQS::Queue",
                     "Properties": {"MessageRetentionPeriod": 1209600, "SqsManagedSseEnabled": True},
                     "UpdateReplacePolicy": "Retain", "DeletionPolicy": "Retain"}
ALERT_POLICY_SHAPE = {
    "Type": "AWS::SQS::QueuePolicy",
    "Properties": {"PolicyDocument": {"Statement": [
        {"Action": "sqs:*", "Condition": {"Bool": {"aws:SecureTransport": "false"}},
         "Effect": "Deny", "Principal": {"AWS": "*"}, "Resource": ALERT_QUEUE_ARN}],
        "Version": "2012-10-17"}, "Queues": [{"Ref": ALERT_QUEUE}]},
}
ALERT_ALARM_SHAPE = {
    "Type": "AWS::CloudWatch::Alarm",
    "Properties": {"AlarmActions": [ALERT_TOPIC],
        "AlarmDescription": "PaperPilot worker execution failures are retained; inspect, never replay",
        "ComparisonOperator": "GreaterThanOrEqualToThreshold",
        "Dimensions": [{"Name": "QueueName", "Value": {"Fn::GetAtt": [ALERT_QUEUE, "QueueName"]}}],
        "EvaluationPeriods": 1, "MetricName": "ApproximateNumberOfMessagesVisible",
        "Namespace": "AWS/SQS", "Period": 60, "Statistic": "Maximum",
        "Threshold": 1, "TreatMissingData": "notBreaching"},
}
ALERT_SHAPES = {ALERT_TABLE: ALERT_TABLE_SHAPE, ALERT_QUEUE: ALERT_QUEUE_SHAPE,
                ALERT_QUEUE_POLICY: ALERT_POLICY_SHAPE, ALERT_QUEUE_ALARM: ALERT_ALARM_SHAPE}


def _alert_diff_candidate(stack, sections):
    additions = ALERT_ADDITIONS.get(stack, {})
    if not additions:
        return False
    resources = _resources(sections.get("Resources", []))
    return all(sum(r.get("logical") == logical and r.get("type") == kind
                   and r.get("path") == path and r.get("op") == "+"
                   and not r.get("flag") and not r.get("unparsed") for r in resources) == 1
               for logical, (kind, path) in additions.items())


def _diff_problems(stack: str, rules: dict, sections: dict[str, list[str]]) -> list[str]:
    found: list[str] = []
    versions_added: list[dict] = []
    versions_removed: list[dict] = []
    configs: list[dict] = []
    env_migration = False
    alert_migration = _alert_diff_candidate(stack, sections)
    version_output_moved = False
    for r in _resources(sections.get("Resources", [])):
        if r["type"] is None:
            found.append(f"{stack}: unrecognised line in Resources: {r['line']}")
            continue
        if r["unparsed"]:
            found.append(f"{stack}: unrecognised diff line under {r['line']}: {r['unparsed'][0]}")
            continue
        rtype, op, line = r["type"], r["op"], r["line"]
        # A template-only diff can omit the old construct path. Only for
        # this exact migration, recognize the complete old version logical ID
        # followed by orphan; the final guard verifies retention and the pair.
        if (alert_migration and stack == "PaperPilotIntradayWorker"
                and rtype == "AWS::Lambda::Version" and op == "-"
                and rules["version_id"].fullmatch(r["path"])
                and r["logical"] == "orphan" and not r["flag"] and not r["props"] and not r["body"]):
            r = dict(r, logical=r["path"], path=rules["version_path"], flag="orphan")
        names = {name for _, name, _ in r["props"]}
        if alert_migration and r["logical"] in ALERT_ADDITIONS[stack]:
            kind, path = ALERT_ADDITIONS[stack][r["logical"]]
            if rtype != kind or r["path"] != path or op != "+" or r["flag"]:
                found.append(f"{stack}: unexpected failure-budget addition: {line}")
        elif alert_migration and r["logical"] == ALERT_ROLE_POLICY[stack][0]:
            if (rtype != "AWS::IAM::Policy" or op != "~" or names != {"PolicyDocument"}
                    or r["path"] != ALERT_ROLE_POLICY[stack][1] or REPLACE_FLAG.search(r["flag"])):
                found.append(f"{stack}: unexpected failure-budget policy change: {line}")
        elif alert_migration and stack == "PaperPilotIntradayWorker" and r["logical"] == ALERT_LATEST_CONFIG:
            if (rtype != "AWS::Lambda::EventInvokeConfig" or op != "~"
                    or r["path"] != f"{stack}/Worker/EventInvokeConfig"
                    or names != {"DestinationConfig"} or REPLACE_FLAG.search(r["flag"])):
                found.append(f"{stack}: unexpected failure destination change: {line}")
        elif rtype in PROTECTED_TYPES:
            found.append(f"{stack}: changes {PROTECTED_TYPES[rtype]}: {line}")
        elif rtype == "AWS::Lambda::Version" and op in "+-":
            (versions_added if op == "+" else versions_removed).append(r)
        elif rtype == "AWS::Lambda::EventInvokeConfig" and op == "~":
            configs.append(r)
        elif rtype == "AWS::CloudWatch::Alarm" and rules.get("alarms", {}).get(r["path"]) == r["logical"]:
            # Only adding it; its exact content is checked in the change set's template.
            if op != "+" or r["flag"] or r["props"] or r["body"]:
                found.append(f"{stack}: changes or removes the heartbeat alarm instead of adding it: {line}")
        elif rtype == "AWS::Lambda::Function" and op == "~":
            if rules["functions"].get(r["path"]) != r["logical"]:
                found.append(f"{stack}: changes a Lambda that isn't on the allowlist: {line}")
            elif REPLACE_FLAG.search(r["flag"]) or any(REPLACE_FLAG.search(rest) for _, _, rest in r["props"]):
                found.append(f"{stack}: replaces a Lambda function: {line}")
            elif not names:
                found.append(f"{stack}: Lambda change with no properties shown: {line}")
            elif names - CODE_PROPERTIES:
                extra = names - CODE_PROPERTIES
                if extra == {"Environment"} and _diff_expected_account_removal(stack, r):
                    env_migration = True
                else:
                    found.append(f"{stack}: changes Lambda settings {', '.join(sorted(extra))}, "
                                 f"not just its code: {line}")
        else:
            verb = {"+": "adds", "-": "removes", "~": "changes"}[op]
            found.append(f"{stack}: {verb} a resource that isn't on the allowlist: {line}")

    version_found, pair = _version_pair(stack, rules, versions_added, versions_removed,
                                        retained=lambda v: v["flag"] == "orphan")
    found.extend(version_found)
    for c in configs:
        line = c["line"]
        names = {name for _, name, _ in c["props"]}
        body = "\n".join(c["body"])
        if c["path"] != rules.get("config_path") or c["logical"] != rules.get("config_id"):
            found.append(f"{stack}: changes a Lambda retry setting that isn't the worker's: {line}")
        elif names != {"Qualifier"} and not (alert_migration and names == {"Qualifier", "DestinationConfig"}):
            found.append(f"{stack}: changes the worker's retry or failure settings: {line}")
        elif pair is None:
            found.append(f"{stack}: moves the worker's retry settings without a new worker version: {line}")
        else:
            old, new = pair
            if not (re.search(rf"\[-\].*\b{re.escape(old)}\b", body)
                    and re.search(rf"\[\+\].*\b{re.escape(new)}\b", body)):
                found.append(f"{stack}: the worker's retry settings don't move to the new version: {line}")

    for line in sections.get("Outputs", []):
        m = OUTPUT_LINE.match(line)
        if m is None:
            if not DEEPER.match(line):
                found.append(f"{stack}: unrecognised line in Outputs: {line}")
            continue
        if m["name"] != rules.get("version_output") or m["op"] != "~" or pair is None:
            found.append(f"{stack}: changes an output that isn't on the allowlist: {line}")
        elif pair[1] not in m["rest"].split(" to ", 1)[-1]:
            found.append(f"{stack}: the version output doesn't point to the new version: {line}")
        else:
            version_output_moved = True
    if env_migration:
        if pair is None:
            found.append(f"{stack}: {EXPECTED_ACCOUNT_ENV} removal requires a new published worker version")
        if not configs:
            found.append(f"{stack}: {EXPECTED_ACCOUNT_ENV} removal requires the retry qualifier to move "
                         "to the new worker version")
        if not version_output_moved:
            found.append(f"{stack}: {EXPECTED_ACCOUNT_ENV} removal requires the version output to follow "
                         "the new worker version")
    return found


def problems(stack: str, diff: str, account: str | None = None) -> list[str]:
    """Check `cdk diff --no-color` output for one stack."""
    rules = STACKS.get(stack)
    if rules is None:
        return [f"{stack}: not a stack this workflow may deploy"]
    lines = _clean(diff)
    if not any(line.strip() for line in lines):
        return [f"{stack}: the diff is empty, so it can't be checked"]
    if not (rules.get("dashboard") or rules.get("agent")) and any(
            re.search(r"does not exist|doesn't exist|no stack named", line, re.IGNORECASE) for line in lines):
        return [f"{stack}: the stack isn't deployed here yet; deploy it by hand the first time"]
    headers = [i for i, line in enumerate(lines) if line.startswith("Stack ")]
    expected_headers = {f"Stack {stack}"}
    # Live CDK diff includes the target environment; fixtures and template-only
    # diffs may omit it. Never accept a qualified header without an exact account.
    if account and re.fullmatch(r"\d{12}", account):
        expected_headers.add(f"Stack {stack} (aws://{account}/{REGION})")
    if len(headers) != 1 or lines[headers[0]] not in expected_headers:
        return [f"{stack}: the diff isn't cdk diff output for this one stack"]

    # Lines before the "Stack" header are build output (bundling, pip, construct
    # warnings); cdk lists every change after the header.
    sections: dict[str, list[str]] = {}
    current: str | None = None
    found: list[str] = []
    saw_no_diff = False
    for line in lines[headers[0] + 1:]:
        if not line.strip():
            current = None
        elif line == NO_DIFF:
            saw_no_diff, current = True, None
        elif line in KNOWN_SECTIONS:
            current = line
            sections.setdefault(current, [])
        elif current is not None:
            sections[current].append(line)
        elif not NOISE.match(line):
            found.append(f"{stack}: unrecognised diff line: {line}")

    if saw_no_diff and sections:
        found.append(f"{stack}: the diff says 'no differences' and also lists changes")
    if not saw_no_diff and not sections:
        found.append(f"{stack}: the diff shows neither changes nor 'There were no differences'")
    if rules.get("dashboard"):
        return found + _dashboard_diff_problems(stack, sections)
    if rules.get("agent"):
        return found + _agent_diff_problems(stack, sections)
    alert_migration = _alert_diff_candidate(stack, sections)
    for name in sorted(sections):
        if alert_migration and name in {"IAM Statement Changes", "IAM Policy Changes"} and sections[name]:
            # Preliminary diff only; full exact-policy delta checked from the
            # prepared change set and prior template before execution.
            continue
        if name in REVIEW_SECTIONS:
            found.append(f"{stack}: the diff has {name}, which need a reviewed deploy")
        elif not sections[name]:
            found.append(f"{stack}: the {name} section is empty, so the diff looks cut off")
    found.extend(_diff_problems(stack, rules, sections))
    return found


# ---------------------------------------------------------------- change set JSON

def _targets(details: list) -> tuple[set, set, set]:
    attrs, names, causes = set(), set(), set()
    for d in details:
        target = (d.get("Target") or {}) if isinstance(d, dict) else {}
        attrs.add(target.get("Attribute"))
        if target.get("Attribute") == "Properties":
            names.add(target.get("Name"))
        if isinstance(d, dict) and d.get("CausingEntity"):
            causes.add(str(d["CausingEntity"]))
    return attrs, names, causes



# CloudFormation reports dependent resources even when their template expression
# is unchanged. Only these exact daily resources depend on the unqualified ARN
# of the in-place Lambda code update. Never whitelist an actual schedule or IAM
# edit, a parameter change, a replacement, or an unknown dependency.
DAILY_FN = "WeeklyPaperTrade22736586"
DAILY_DEPENDENTS = {
    "AfterCloseSchedule": ("AWS::Scheduler::Schedule", "Target"),
    "PreOpenCheckSchedule": ("AWS::Scheduler::Schedule", "Target"),
    "PreOpenRetrySchedule": ("AWS::Scheduler::Schedule", "Target"),
    "SchedulerRoleDefaultPolicy66F774B8": ("AWS::IAM::Policy", "PolicyDocument"),
}
ASSET_METADATA = {"aws:asset:path", "aws:asset:property", "aws:asset:is-bundled"}


def _parameter_values(items: object) -> dict | None:
    if not isinstance(items, list):
        return None
    values = {}
    for item in items:
        if not isinstance(item, dict):
            return None
        key, value = item.get("ParameterKey"), item.get("ParameterValue")
        if not isinstance(key, str) or key in values or not isinstance(value, str):
            return None
        values[key] = (value, item.get("ResolvedValue"))
    return values


def _same_parameters(change_set: dict, previous_stack: object) -> bool:
    if not isinstance(previous_stack, dict):
        return False
    if previous_stack.get("StackId") != change_set.get("StackId"):
        return False
    old = _parameter_values(previous_stack.get("Parameters", []))
    new = _parameter_values(change_set.get("Parameters", []))
    return old is not None and new is not None and old == new


def _metadata_only(old: object, new: object) -> bool:
    """The CDK analytics resource is not an application setting."""
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    if old.get("Type") != "AWS::CDK::Metadata" or new.get("Type") != "AWS::CDK::Metadata":
        return False
    old_props, new_props = old.get("Properties"), new.get("Properties")
    if not isinstance(old_props, dict) or not isinstance(new_props, dict):
        return False
    if set(old_props) != {"Analytics"} or set(new_props) != {"Analytics"}:
        return False
    if not all(isinstance(p["Analytics"], str) and p["Analytics"] for p in (old_props, new_props)):
        return False
    return {k: v for k, v in old.items() if k != "Properties"} == {
        k: v for k, v in new.items() if k != "Properties"}


def _cdk_analytics_change(rc: dict, previous: dict, proposed: dict) -> bool:
    if rc.get("LogicalResourceId") != "CDKMetadata" or rc.get("ResourceType") != "AWS::CDK::Metadata":
        return False
    if rc.get("Action") != "Modify" or rc.get("Replacement") not in ("False", "Conditional"):
        return False
    if rc.get("Scope") != ["Properties"]:
        return False
    # Run #20 reports CDK Analytics as a conditional replacement. This is
    # only for the telemetry resource; never permit that flag for Lambda/IAM/schedules.
    recreation = {"False": "Never", "Conditional": "Conditionally"}[rc["Replacement"]]
    details = rc.get("Details")
    return (isinstance(details, list) and bool(details)
            and all(isinstance(d, dict) and isinstance(d.get("Target"), dict)
                    and d["Target"].get("Attribute") == "Properties"
                    and d["Target"].get("Name") == "Analytics"
                    and d["Target"].get("RequiresRecreation") == recreation
                    and d.get("ChangeSource") == "DirectModification"
                    and d.get("Evaluation") == "Static" for d in details)
            and _metadata_only(previous.get("CDKMetadata"), proposed.get("CDKMetadata")))


def _daily_without_code_or_analytics(template: dict) -> dict:
    # Work on a copy; the actual template is still used by the existing checks.
    result = json.loads(json.dumps(template))
    resources = result["Resources"]
    fn = resources.get(DAILY_FN, {})
    props = fn.get("Properties", {})
    props.pop("Code", None)
    metadata = fn.get("Metadata")
    if isinstance(metadata, dict):
        for key in ASSET_METADATA:
            metadata.pop(key, None)
        if not metadata:
            fn.pop("Metadata", None)
    cdk_metadata = resources.get("CDKMetadata")
    if isinstance(cdk_metadata, dict) and isinstance(cdk_metadata.get("Properties"), dict):
        cdk_metadata["Properties"].pop("Analytics", None)
    return result


def _contains_arn_reference(value: object) -> bool:
    if value == {"Fn::GetAtt": [DAILY_FN, "Arn"]}:
        return True
    if isinstance(value, dict):
        return any(_contains_arn_reference(v) for v in value.values())
    if isinstance(value, list):
        return any(_contains_arn_reference(v) for v in value)
    return False


def _daily_dependency_change(rc: dict, change_set: dict, previous_template: object,
                             template: object, previous_stack: object) -> bool:
    logical = rc.get("LogicalResourceId")
    if logical not in DAILY_DEPENDENTS:
        return False
    rtype, prop = DAILY_DEPENDENTS[logical]
    if (rc.get("ResourceType") != rtype or rc.get("Action") != "Modify"
            or rc.get("Replacement") != "False" or rc.get("Scope") != ["Properties"]):
        return False
    if not isinstance(previous_template, dict) or not isinstance(template, dict):
        return False
    old, new = previous_template.get("Resources"), template.get("Resources")
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    if not _same_parameters(change_set, previous_stack):
        return False
    resource = old.get(logical)
    if not isinstance(resource, dict) or resource != new.get(logical) or resource.get("Type") != rtype:
        return False
    if not _contains_arn_reference((resource.get("Properties") or {}).get(prop)):
        return False
    old_fn, new_fn = old.get(DAILY_FN), new.get(DAILY_FN)
    if not isinstance(old_fn, dict) or not isinstance(new_fn, dict):
        return False
    if old_fn.get("Type") != "AWS::Lambda::Function" or new_fn.get("Type") != "AWS::Lambda::Function":
        return False
    if not isinstance(old_fn.get("Properties"), dict) or not isinstance(new_fn.get("Properties"), dict):
        return False
    if old_fn["Properties"].get("Code") == new_fn["Properties"].get("Code"):
        return False
    if old.get("CDKMetadata") != new.get("CDKMetadata") and not _metadata_only(
            old.get("CDKMetadata"), new.get("CDKMetadata")):
        return False
    # Every other resource, output, condition, mapping, parameter definition,
    # role, schedule expression, state, target and policy must be unchanged.
    if _daily_without_code_or_analytics(previous_template) != _daily_without_code_or_analytics(template):
        return False
    # Independently require a single in-place Lambda change in this very set.
    fn_changes = [i.get("ResourceChange") for i in change_set["Changes"] if isinstance(i, dict)
                  and isinstance(i.get("ResourceChange"), dict)
                  and i["ResourceChange"].get("LogicalResourceId") == DAILY_FN]
    if len(fn_changes) != 1:
        return False
    fn_change = fn_changes[0]
    attrs, names, _ = _targets(fn_change.get("Details") or [])
    if (fn_change.get("Action") != "Modify" or fn_change.get("ResourceType") != "AWS::Lambda::Function"
            or fn_change.get("Replacement") != "False" or "Code" not in names
            or attrs - {"Properties", "Metadata"} or names - {"Code"}
            or set(fn_change.get("Scope") or []) - {"Properties", "Metadata"}):
        return False
    details = rc.get("Details")
    if not isinstance(details, list) or not details:
        return False
    for detail in details:
        if not isinstance(detail, dict) or not isinstance(detail.get("Target"), dict):
            return False
        target = detail["Target"]
        if (detail.get("ChangeSource") != "ResourceAttribute" or detail.get("Evaluation") != "Dynamic"
                or detail.get("CausingEntity") != f"{DAILY_FN}.Arn"
                or target.get("Attribute") != "Properties" or target.get("Name") != prop
                or target.get("RequiresRecreation") != "Never"):
            return False
        # If CloudFormation supplied both values, a difference is not a no-op.
        if "BeforeValue" in target and "AfterValue" in target and target["BeforeValue"] != target["AfterValue"]:
            return False
    return True


def _safe_change_details(change_set: object) -> None:
    """Print field names and classifications, never property/parameter values."""
    if not isinstance(change_set, dict) or not isinstance(change_set.get("Changes"), list):
        return
    for item in change_set["Changes"]:
        rc = item.get("ResourceChange") if isinstance(item, dict) else None
        if not isinstance(rc, dict):
            continue
        summary = {"resource": rc.get("LogicalResourceId"), "type": rc.get("ResourceType"),
                   "action": rc.get("Action"), "replacement": rc.get("Replacement"),
                   "scope": rc.get("Scope"), "details": []}
        for d in rc.get("Details") or []:
            if not isinstance(d, dict) or not isinstance(d.get("Target"), dict):
                continue
            t = d["Target"]
            summary["details"].append({k: v for k, v in {
                "source": d.get("ChangeSource"), "evaluation": d.get("Evaluation"),
                "cause": d.get("CausingEntity"), "attribute": t.get("Attribute"),
                "name": t.get("Name"), "recreation": t.get("RequiresRecreation"),
                "values_equal": ("BeforeValue" in t and "AfterValue" in t
                                 and t["BeforeValue"] == t["AfterValue"]) }.items()
                if v is not None})
        print("Change-set detail:", json.dumps(summary, sort_keys=True))



def _alert_migration_projection(stack, change_set, template, previous_template, previous_stack, account):
    """Return normalized inputs only after validating every actual migration delta.

    The normalized template and change set then pass the original code/version
    guard again. Never authorize partial, repeated or unrelated migrations.
    """
    additions = ALERT_ADDITIONS.get(stack, {})
    if not additions or not isinstance(template, dict) or not isinstance(template.get("Resources"), dict):
        return None
    new = template["Resources"]
    old = previous_template.get("Resources") if isinstance(previous_template, dict) else None
    # Detect from actual template and changes, not a user-controlled flag.
    listed = {i.get("ResourceChange", {}).get("LogicalResourceId") for i in change_set["Changes"]
              if isinstance(i, dict) and isinstance(i.get("ResourceChange"), dict)
              and i["ResourceChange"].get("Action") == "Add"}
    candidate = bool(set(additions) & listed) or (isinstance(old, dict)
                 and any(logical in new and logical not in old for logical in additions))
    if not candidate:
        return None
    def require(ok, reason):
        if not ok:
            raise ValueError(reason)

    require(isinstance(old, dict) and account and re.fullmatch(r"\d{12}", account)
            and _same_parameters(change_set, previous_stack), "previous template, account and identical parameters required")
    require(not (set(additions) & set(old)) and set(additions) <= set(new), "must add all new alert resources once")
    require(not template.get("Transform") and not previous_template.get("Transform"), "transforms prohibited")
    projected = json.loads(json.dumps(template))
    resources = projected["Resources"]
    projected_changes = []
    removed = set()

    for logical, (kind, path) in additions.items():
        resource = dict(resources[logical])
        metadata = resource.pop("Metadata", None)
        require(metadata is None or metadata == {"aws:cdk:path": f"{path}/Resource"},
                "unexpected metadata on alert resource")
        require(resource == ALERT_SHAPES[logical], "alert resource is not exactly the reviewed shape")
        resources.pop(logical)

    policy_id = ALERT_ROLE_POLICY[stack][0]
    old_policy, new_policy = old.get(policy_id), resources.get(policy_id)
    require(isinstance(old_policy, dict) and isinstance(new_policy, dict)
            and old_policy.get("Type") == new_policy.get("Type") == "AWS::IAM::Policy", "missing worker policy")
    old_policy_copy, new_policy_copy = json.loads(json.dumps(old_policy)), json.loads(json.dumps(new_policy))
    before = old_policy_copy["Properties"]["PolicyDocument"].pop("Statement")
    after = new_policy_copy["Properties"]["PolicyDocument"].pop("Statement")
    require(isinstance(before, list) and isinstance(after, list) and old_policy_copy == new_policy_copy,
            "worker policy may only add exact statements")
    if stack == "PaperPilot":
        table_arn = {"Fn::GetAtt": [ALERT_TABLE, "Arn"]}
        expected = [{"Action": ["dynamodb:GetItem", "dynamodb:PutItem"], "Effect": "Allow", "Resource": table_arn}]
    else:
        table_arn = {"Fn::Join": ["", ["arn:", {"Ref": "AWS::Partition"},
                     f":dynamodb:{REGION}:{account}:table/paperpilot-failure-alert-budget"]]}
        expected = [
            {"Action": ["dynamodb:GetItem", "dynamodb:PutItem"], "Effect": "Allow", "Resource": table_arn},
            {"Action": ["sqs:SendMessage", "sqs:GetQueueAttributes", "sqs:GetQueueUrl"],
             "Effect": "Allow", "Resource": ALERT_QUEUE_ARN},
        ]
    canonical = lambda v: json.dumps(v, sort_keys=True, separators=(",", ":"))
    require(sorted(map(canonical, after)) == sorted(map(canonical, before + expected)),
            "worker policy delta is not exactly the dedicated table/queue grants")
    resources[policy_id] = old_policy

    config_id = STACKS[stack].get("config_id")
    configs = {ALERT_LATEST_CONFIG, config_id} if stack == "PaperPilotIntradayWorker" else set()
    for logical in configs:
        before_config, after_config = old.get(logical), resources.get(logical)
        require(isinstance(before_config, dict) and isinstance(after_config, dict)
                and before_config.get("Type") == after_config.get("Type") == "AWS::Lambda::EventInvokeConfig",
                "missing worker failure destination")
        bp, ap = before_config["Properties"], after_config["Properties"]
        require(bp.get("DestinationConfig") == {"OnFailure": {"Destination": ALERT_TOPIC}}
                and ap.get("DestinationConfig") == {"OnFailure": {"Destination": ALERT_QUEUE_ARN}},
                "only SNS-to-dedicated-SQS failure destination migration allowed")
        require(bp.get("FunctionName") == ap.get("FunctionName") == {"Ref": WORKER_FN}
                and bp.get("MaximumRetryAttempts") == ap.get("MaximumRetryAttempts") == 0
                and bp.get("MaximumEventAgeInSeconds") == ap.get("MaximumEventAgeInSeconds") == 60,
                "worker retry/age/function settings must remain unchanged")
        ap["DestinationConfig"] = bp["DestinationConfig"]
        if logical == ALERT_LATEST_CONFIG:
            require(before_config == after_config and bp.get("Qualifier") == "$LATEST", "latest retry config changed")

    for item in change_set["Changes"]:
        rc = item.get("ResourceChange") if isinstance(item, dict) else None
        require(isinstance(rc, dict) and item.get("Type") == "Resource"
                and not rc.get("ChangeSetId") and not item.get("ChangeSetId"), "unrecognized or nested change")
        logical = rc.get("LogicalResourceId")
        if logical in additions:
            require(logical not in removed and rc.get("Action") == "Add"
                    and rc.get("ResourceType") == additions[logical][0]
                    and rc.get("Replacement") in (None, "", "False")
                    and not rc.get("Details") and not rc.get("PolicyAction"),
                    "alert resources must be new additions")
            removed.add(logical)
            continue
        if logical == policy_id or logical in configs:
            require(logical not in removed and rc.get("Action") == "Modify"
                    and set(rc.get("Scope") or []) == {"Properties"}, "invalid or repeated alert migration modification")
            names = {"PolicyDocument"} if logical == policy_id else {"DestinationConfig"}
            if logical == config_id:
                names.add("Qualifier")
            attrs, actual, _ = _targets(rc.get("Details") or [])
            require(attrs == {"Properties"} and actual == names, "unexpected migration property change")
            require(rc.get("ResourceType") == ("AWS::IAM::Policy" if logical == policy_id
                                               else "AWS::Lambda::EventInvokeConfig"), "wrong resource type")
            if logical != config_id:
                require(rc.get("Replacement") == "False", "no replacement of policy or latest config")
            removed.add(logical)
            if logical == config_id:
                # Preserve the qualifier change for the existing version-pair guard.
                item = json.loads(json.dumps(item))
                item["ResourceChange"]["Details"] = [d for d in item["ResourceChange"]["Details"]
                                                     if d["Target"].get("Name") == "Qualifier"]
                projected_changes.append(item)
            continue
        projected_changes.append(item)
    require(removed == set(additions) | {policy_id} | configs, "all reviewed migration changes must be present")

    # No extra template edits, even if the change-set summary failed to list one.
    # Preserve the actual version pair/qualifier for the ordinary guard.
    old_compare = json.loads(json.dumps(previous_template))
    new_compare = json.loads(json.dumps(projected))
    o, n = old_compare["Resources"], new_compare["Resources"]
    fn = next(iter(STACKS[stack]["functions"].values()))
    require(o[fn]["Properties"].get("Code") != n[fn]["Properties"].get("Code"), "migration requires new worker code")
    fn_changes = [item["ResourceChange"] for item in projected_changes
                  if item["ResourceChange"].get("LogicalResourceId") == fn]
    require(len(fn_changes) == 1 and fn_changes[0].get("Action") == "Modify"
            and fn_changes[0].get("ResourceType") == "AWS::Lambda::Function"
            and _targets(fn_changes[0].get("Details") or [])[1] == {"Code"},
            "migration needs one real code-change entry")
    for rs in (o, n):
        r = rs[fn]
        r["Properties"].pop("Code")
        for key in ASSET_METADATA:
            if isinstance(r.get("Metadata"), dict):
                r["Metadata"].pop(key, None)
        if r.get("Metadata") == {}:
            r.pop("Metadata")
    if o.get("CDKMetadata") != n.get("CDKMetadata"):
        require(_metadata_only(o.get("CDKMetadata"), n.get("CDKMetadata")), "unexpected CDK metadata edit")
        n["CDKMetadata"] = o["CDKMetadata"]
    if config_id:
        old_versions = [k for k, r in o.items() if r.get("Type") == "AWS::Lambda::Version"]
        new_versions = [k for k, r in n.items() if r.get("Type") == "AWS::Lambda::Version"]
        require(len(old_versions) == len(new_versions) == 1 and old_versions != new_versions,
                "migration requires a fresh worker version and retention of the old one")
        ov, nv = old_versions[0], new_versions[0]
        require(STACKS[stack]["version_id"].fullmatch(ov) and STACKS[stack]["version_id"].fullmatch(nv),
                "unexpected worker version ID")
        require(o[ov] == n[nv] and o[ov].get("DeletionPolicy") == "Retain",
                "worker version resource settings changed")
        n.pop(nv)
        n[ov] = o[ov]
        oq, nq = {"Fn::GetAtt": [ov, "Version"]}, {"Fn::GetAtt": [nv, "Version"]}
        require(o[config_id]["Properties"]["Qualifier"] == oq and n[config_id]["Properties"]["Qualifier"] == nq,
                "retry configuration must move to the new version")
        n[config_id]["Properties"]["Qualifier"] = oq
        require(old_compare["Outputs"]["PaperWorkerVersion"]["Value"] == oq
                and new_compare["Outputs"]["PaperWorkerVersion"]["Value"] == nq,
                "version output must follow the new worker version")
        new_compare["Outputs"]["PaperWorkerVersion"]["Value"] = oq
    require(old_compare == new_compare, "additional template changes are not allowed in the alert migration")
    # The existing complete change-set guard checks code, version retention,
    # qualifier movement, outputs and any dependent resources independently.
    cs = dict(change_set, Changes=projected_changes)
    return cs, projected


def change_set_problems(stack: str, change_set: object, template: object = None,
                        account: str | None = None, previous_template: object = None,
                        previous_stack: object = None,
                        dashboard_tables: tuple[str, str] | None = None,
                        agent_expected: dict | None = None) -> list[str]:
    """Check `aws cloudformation describe-change-set` output: the change set that will run.

    With `template` (the change set's own template) and `account`, also check that the
    change set ID and stack ID are in that account and region, and that the new worker
    version and its retry setting point at the worker function and that version.
    """
    rules = STACKS.get(stack)
    if rules is None:
        return [f"{stack}: not a stack this workflow may deploy"]
    if not isinstance(change_set, dict):
        return [f"{stack}: the change set isn't a JSON object"]
    if change_set.get("StackName") != stack:
        return [f"{stack}: the change set is for stack {change_set.get('StackName')!r}"]
    acct = re.escape(account) if account else r"\d{12}"
    cs_id = str(change_set.get("ChangeSetId") or "")
    stack_id = str(change_set.get("StackId") or "")
    if not re.fullmatch(rf"arn:aws:cloudformation:{REGION}:{acct}:changeSet/[A-Za-z0-9-]+/[0-9a-f-]{{36}}", cs_id):
        return [f"{stack}: the change set ID isn't one in this account and region"]
    if not re.fullmatch(rf"arn:aws:cloudformation:{REGION}:{acct}:stack/{re.escape(stack)}/[0-9a-f-]{{36}}", stack_id):
        return [f"{stack}: the change set's stack isn't {stack} in this account and region"]
    if change_set.get("Status") != "CREATE_COMPLETE" or change_set.get("ExecutionStatus") != "AVAILABLE":
        return [f"{stack}: the change set isn't ready to run "
                f"(status {change_set.get('Status')}, execution {change_set.get('ExecutionStatus')})"]
    if change_set.get("NextToken"):
        return [f"{stack}: the change set has more pages than were checked"]
    # CDK prepares ordinary UPDATE change sets with IncludeNestedStacks=True.
    # That request option is not evidence of a nested resource. Reject actual
    # nested/child change-set links and require a flat, fully checked template.
    include_nested = change_set.get("IncludeNestedStacks")
    if include_nested is not None and not isinstance(include_nested, bool):
        return [f"{stack}: malformed IncludeNestedStacks metadata"]
    if change_set.get("ParentChangeSetId") or change_set.get("RootChangeSetId") not in (None, "", cs_id):
        return [f"{stack}: nested stacks aren't allowed"]
    if template is None:
        return [f"{stack}: the change set's template is required to rule out nested stacks"]
    changes = change_set.get("Changes")
    if not isinstance(changes, list) or not changes:
        return [f"{stack}: the change set lists no changes"]
    if rules.get("dashboard"):
        return _dashboard_change_set_problems(stack, changes, template, account, dashboard_tables)
    if rules.get("agent"):
        return _agent_change_set_problems(stack, changes, template, account, agent_expected)
    try:
        migration = _alert_migration_projection(stack, change_set, template, previous_template, previous_stack, account)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        return [f"{stack}: failure-alert migration refused ({type(exc).__name__}): " + (str(exc) if isinstance(exc, ValueError) else "malformed migration metadata")]
    if migration is not None:
        normalized_cs, normalized_template = migration
        return change_set_problems(stack, normalized_cs, normalized_template, account,
                                   previous_template, previous_stack, dashboard_tables, agent_expected)

    found: list[str] = []
    added: list[dict] = []
    removed: list[dict] = []
    configs: list[tuple[dict, str]] = []
    env_migration = False
    for item in changes:
        rc = item.get("ResourceChange") if isinstance(item, dict) else None
        if not isinstance(item, dict) or item.get("Type") != "Resource" or not isinstance(rc, dict):
            found.append(f"{stack}: unrecognised change set entry"[:300])
            continue
        if rc.get("ChangeSetId") or item.get("ChangeSetId"):
            found.append(f"{stack}: nested child change-set links are not allowed")
            continue
        action, rtype, logical = rc.get("Action"), rc.get("ResourceType"), rc.get("LogicalResourceId")
        label = f"{action} {rtype} {logical}"
        details = rc.get("Details") or []
        scope = set(rc.get("Scope") or [])
        old_resources = previous_template.get("Resources") if isinstance(previous_template, dict) else None
        new_resources = template.get("Resources") if isinstance(template, dict) else None
        if (isinstance(old_resources, dict) and isinstance(new_resources, dict)
                and _cdk_analytics_change(rc, old_resources, new_resources)
                and _same_parameters(change_set, previous_stack)):
            continue
        if stack == "PaperPilot" and _daily_dependency_change(
                rc, change_set, previous_template, template, previous_stack):
            continue
        if rtype in PROTECTED_TYPES:
            found.append(f"{stack}: changes {PROTECTED_TYPES[rtype]}: {label}")
        elif rtype == "AWS::Lambda::Version" and action in ("Add", "Remove"):
            entry = {"logical": logical or "", "line": label, "policy": rc.get("PolicyAction")}
            (added if action == "Add" else removed).append(entry)
        elif rtype == "AWS::Lambda::EventInvokeConfig" and action == "Modify":
            configs.append((rc, label))
        elif rtype == "AWS::CloudWatch::Alarm" and logical in rules.get("alarms", {}).values():
            # Only adding it; template_problems requires its exact shape.
            if action != "Add" or details or rc.get("Replacement") not in (None, "") or rc.get("PolicyAction"):
                found.append(f"{stack}: changes or removes the heartbeat alarm instead of adding it: {label}")
            elif not isinstance(template, dict) or logical not in (template.get("Resources") or {}):
                found.append(f"{stack}: adds the heartbeat alarm but the template doesn't hold it: {label}")
        elif rtype == "AWS::Lambda::Function" and action == "Modify":
            attrs, names, _ = _targets(details)
            if logical not in rules["functions"].values():
                found.append(f"{stack}: changes a Lambda that isn't on the allowlist: {label}")
            elif rc.get("Replacement") != "False":
                found.append(f"{stack}: may replace a Lambda function: {label}")
            elif not scope or scope - {"Properties", "Metadata"}:
                found.append(f"{stack}: changes Lambda parts {sorted(scope)}: {label}")
            elif not details or attrs - {"Properties", "Metadata"} or names - {"Code", "Environment"}:
                found.append(f"{stack}: changes Lambda settings {sorted(n for n in names if n)}, "
                             f"not just its code: {label}")
            elif "Environment" in names:
                if (stack == WORKER_STACK and logical == WORKER_FN
                        and _one_time_expected_account_removal(previous_template, template)):
                    env_migration = True
                else:
                    found.append(f"{stack}: changes Lambda settings ['Environment'], "
                                 f"not just its code: {label}")
        else:
            found.append(f"{stack}: {str(action).lower()} on a resource that isn't on the allowlist: {label}")

    version_found, pair = _version_pair(stack, rules, added, removed,
                                        retained=lambda v: v["policy"] == "Retain")
    found.extend(version_found)
    for rc, label in configs:
        attrs, names, causes = _targets(rc.get("Details") or [])
        if rc.get("LogicalResourceId") != rules.get("config_id"):
            found.append(f"{stack}: changes a Lambda retry setting that isn't the worker's: {label}")
        elif attrs != {"Properties"} or names != {"Qualifier"}:
            found.append(f"{stack}: changes the worker's retry or failure settings: {label}")
        elif pair is None:
            found.append(f"{stack}: moves the worker's retry settings without a new worker version: {label}")
        elif not any(c.split(".")[0] == pair[1] for c in causes):
            found.append(f"{stack}: the worker's retry settings don't move to the new version: {label}")
    # Templates can show the one-time removal even if the change-set summary omits Environment.
    if _one_time_expected_account_removal(previous_template, template):
        env_migration = True
    if env_migration:
        if pair is None:
            found.append(f"{stack}: {EXPECTED_ACCOUNT_ENV} removal requires a new published worker version")
        if not configs:
            found.append(f"{stack}: {EXPECTED_ACCOUNT_ENV} removal requires the retry qualifier to move "
                         "to the new worker version")
    if template is not None:
        found.extend(template_problems(stack, rules, template, pair, previous_template, env_migration))
    return found


def _exact_alarm(resource: object, shape: dict) -> bool:
    """Type and Properties exactly as reviewed; besides them, only CDK's own path metadata (or none)."""
    if not isinstance(resource, dict) or set(resource) - {"Type", "Properties", "Metadata"}:
        return False
    if resource.get("Type") != shape["Type"] or resource.get("Properties") != shape["Properties"]:
        return False
    return resource.get("Metadata", shape["Metadata"]) == shape["Metadata"]


def template_problems(stack: str, rules: dict, template: object, pair: tuple[str, str] | None,
                      previous_template: object = None, env_migration: bool = False) -> list[str]:
    """Check the change set's template: the new version and its retry setting belong to the worker."""
    if not isinstance(template, dict) or not isinstance(template.get("Resources"), dict):
        return [f"{stack}: the change set's template can't be read"]
    resources = template["Resources"]
    if template.get("Transform") or any(not isinstance(r, dict) or not isinstance(r.get("Type"), str)
                                        for r in resources.values()):
        return [f"{stack}: the change set template contains a transform or unreadable resource"]
    if any(r["Type"] == "AWS::CloudFormation::Stack" for r in resources.values()):
        return [f"{stack}: nested stacks aren't allowed in the change set template"]
    found: list[str] = []
    for logical in rules.get("alarms", {}).values():
        if logical in resources and not _exact_alarm(resources[logical], ALARM_SHAPES[logical]):
            found.append(f"{stack}: the heartbeat alarm {logical} isn't exactly the reviewed alarm")
    versions = [k for k, r in resources.items() if isinstance(r, dict) and r.get("Type") == "AWS::Lambda::Version"]
    if "version_id" not in rules:
        return found + ([f"{stack}: the template has a Lambda version, which this stack never has"] if versions else [])
    worker = next(iter(rules["functions"].values()))
    new_vars = _worker_env_vars(template) if stack == WORKER_STACK else None
    if stack == WORKER_STACK and isinstance(new_vars, dict) and EXPECTED_ACCOUNT_ENV in new_vars:
        found.append(f"{stack}: the worker template still sets {EXPECTED_ACCOUNT_ENV}")
    old_vars = _worker_env_vars(previous_template) if stack == WORKER_STACK else None
    template_migration = _one_time_expected_account_removal(previous_template, template)
    if (stack == WORKER_STACK and isinstance(old_vars, dict) and EXPECTED_ACCOUNT_ENV in old_vars
            and not _one_time_expected_account_removal(previous_template, template)):
        found.append(f"{stack}: {EXPECTED_ACCOUNT_ENV} can only be removed once, with every other "
                     "worker environment key unchanged")
    if len(versions) != 1:
        return found + [f"{stack}: the template should hold exactly one worker version, not {len(versions)}"]
    current = versions[0]
    migration = env_migration or template_migration
    if migration and pair is None:
        found.append(f"{stack}: {EXPECTED_ACCOUNT_ENV} removal requires a new published worker version")
    if pair is not None and current != pair[1]:
        found.append(f"{stack}: the template's worker version isn't the one the change set adds")
    if migration:
        outputs = template.get("Outputs") if isinstance(template, dict) else None
        output = outputs.get(rules.get("version_output")) if isinstance(outputs, dict) else None
        want = {"Fn::GetAtt": [pair[1], "Version"]} if pair is not None else None
        if not isinstance(output, dict) or output.get("Value") != want:
            found.append(f"{stack}: {EXPECTED_ACCOUNT_ENV} removal requires the PaperWorkerVersion "
                         "output to be exactly the new worker version")
    if (resources[current].get("Properties") or {}).get("FunctionName") != {"Ref": worker}:
        found.append(f"{stack}: the new version isn't a version of the worker function")
    config = (resources.get(rules["config_id"]) or {}).get("Properties") or {}
    if config.get("FunctionName") != {"Ref": worker}:
        found.append(f"{stack}: the worker's retry settings aren't on the worker function")
    if config.get("Qualifier") != {"Fn::GetAtt": [current, "Version"]}:
        found.append(f"{stack}: the worker's retry settings don't point at the current worker version")
    return found


# ---------------------------------------------------------------- dashboard stack

# Every kind of resource the dashboard stack may hold. A bot resource type (table,
# kill switch, secret, schedule, topic, queue, alarm) is never on this list.
DASHBOARD_TYPES = {
    "AWS::S3::Bucket", "AWS::S3::BucketPolicy", "Custom::S3AutoDeleteObjects", "Custom::CDKBucketDeployment",
    "AWS::IAM::Role", "AWS::IAM::Policy", "AWS::Lambda::Function", "AWS::Lambda::Permission",
    "AWS::Lambda::LayerVersion", "AWS::Logs::LogGroup",
    "AWS::CloudFront::Distribution", "AWS::CloudFront::OriginAccessControl",
    "AWS::Cognito::UserPool", "AWS::Cognito::UserPoolDomain", "AWS::Cognito::UserPoolClient",
    "AWS::ApiGatewayV2::Api", "AWS::ApiGatewayV2::Stage", "AWS::ApiGatewayV2::Route",
    "AWS::ApiGatewayV2::Integration", "AWS::ApiGatewayV2::Authorizer",
    "AWS::CDK::Metadata",
}
DASHBOARD_OUTPUTS = {"DashboardUrl", "UserPoolId", "ApiUrl"}
DASHBOARD_READER_DESCRIPTION = "PaperPilot dashboard: read-only"
READER_ALLOWED = {"dynamodb:GetItem", "dynamodb:Query", "ssm:GetParameter", "cloudwatch:DescribeAlarms",
                  "logs:CreateLogStream", "logs:PutLogEvents"}
READER_REQUIRED_DENIES = {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "ssm:PutParameter",
                          "secretsmanager:*", "lambda:InvokeFunction", "scheduler:*"}
KILL_SWITCH_SUFFIXES = (":parameter/paperpilot/kill-switch", ":parameter/paperpilot/intraday/kill-switch")
# The CDK helper Lambdas (page upload, emptying the bucket on delete) only touch S3 and invalidate CloudFront.
HELPER_READ = {"s3:GetObject*", "s3:GetBucket*", "s3:List*"}
HELPER_WRITE = {"s3:DeleteObject*", "s3:PutObject", "s3:PutObjectLegalHold", "s3:PutObjectRetention",
                "s3:PutObjectTagging", "s3:PutObjectVersionTagging", "s3:Abort*", "s3:PutBucketPolicy"}
HELPER_OTHER = {"cloudfront:GetInvalidation", "cloudfront:CreateInvalidation"}
LAMBDA_BASIC = "iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
# The only top-level properties each dashboard resource may set. A property that adds a way
# in (an API's quick-create Target/RouteKey or imported Body, a sign-in trigger Lambda, a
# custom domain, credentials for an integration or authorizer, Lambda@Edge) isn't listed,
# so a template that sets one stops, whatever else it does.
DASHBOARD_PROPERTIES = {
    "AWS::S3::Bucket": {"BucketEncryption", "PublicAccessBlockConfiguration", "Tags", "VersioningConfiguration",
                        "OwnershipControls", "LifecycleConfiguration"},
    "AWS::S3::BucketPolicy": {"Bucket", "PolicyDocument"},
    "AWS::IAM::Role": {"AssumeRolePolicyDocument", "ManagedPolicyArns", "Description", "Policies", "Tags"},
    "AWS::IAM::Policy": {"PolicyDocument", "PolicyName", "Roles"},
    "AWS::Lambda::Function": {"Architectures", "Code", "Description", "Environment", "Handler", "LoggingConfig",
                              "MemorySize", "Role", "Runtime", "Timeout", "Layers", "Tags"},
    "AWS::Lambda::Permission": {"Action", "FunctionName", "Principal", "SourceArn", "SourceAccount"},
    "AWS::Lambda::LayerVersion": {"Content", "Description", "CompatibleRuntimes", "LicenseInfo"},
    "AWS::Logs::LogGroup": {"RetentionInDays", "LogGroupName", "Tags"},
    "AWS::CloudFront::OriginAccessControl": {"OriginAccessControlConfig"},
    "AWS::CloudFront::Distribution": {"DistributionConfig", "Tags"},
    "AWS::Cognito::UserPool": {"AccountRecoverySetting", "AdminCreateUserConfig", "AutoVerifiedAttributes",
                               "EmailVerificationMessage", "EmailVerificationSubject", "EnabledMfas",
                               "MfaConfiguration", "Policies", "SmsVerificationMessage", "UserPoolTier",
                               "UsernameAttributes", "VerificationMessageTemplate", "DeletionProtection",
                               "UserPoolTags", "UserPoolName"},
    "AWS::Cognito::UserPoolDomain": {"Domain", "UserPoolId", "ManagedLoginVersion"},
    "AWS::Cognito::UserPoolClient": {"AccessTokenValidity", "AllowedOAuthFlows", "AllowedOAuthFlowsUserPoolClient",
                                     "AllowedOAuthScopes", "CallbackURLs", "GenerateSecret", "IdTokenValidity",
                                     "LogoutURLs", "PreventUserExistenceErrors", "RefreshTokenValidity",
                                     "SupportedIdentityProviders", "TokenValidityUnits", "UserPoolId",
                                     "ClientName", "EnableTokenRevocation", "AuthSessionValidity"},
    "AWS::ApiGatewayV2::Api": {"CorsConfiguration", "Description", "Name", "ProtocolType",
                               "DisableExecuteApiEndpoint", "Tags"},
    "AWS::ApiGatewayV2::Stage": {"ApiId", "AutoDeploy", "DefaultRouteSettings", "StageName", "Description", "Tags"},
    "AWS::ApiGatewayV2::Integration": {"ApiId", "IntegrationType", "IntegrationUri", "PayloadFormatVersion",
                                       "TimeoutInMillis", "Description"},
    "AWS::ApiGatewayV2::Route": {"ApiId", "AuthorizationType", "AuthorizerId", "RouteKey", "Target",
                                 "OperationName"},
    "AWS::ApiGatewayV2::Authorizer": {"ApiId", "AuthorizerType", "IdentitySource", "JwtConfiguration", "Name"},
    "AWS::CDK::Metadata": {"Analytics"},
}
DISTRIBUTION_CONFIG = {"DefaultCacheBehavior", "DefaultRootObject", "Enabled", "HttpVersion", "IPV6Enabled",
                       "Origins", "PriceClass", "Comment", "CustomErrorResponses"}
CACHE_BEHAVIOR = {"AllowedMethods", "CachedMethods", "CachePolicyId", "Compress", "TargetOriginId",
                  "ViewerProtocolPolicy", "ResponseHeadersPolicyId"}
CDK_ASSETS_BUCKET = re.compile(r":s3:::cdk-hnb659fds-assets-\d{12}-us-west-2(/\*)?$")


def _dashboard_diff_problems(stack: str, sections: dict[str, list[str]]) -> list[str]:
    """The diff text check for the dashboard: right kinds of resources, nothing of the bots'.

    The change set and its template are checked in full before anything runs; this
    first pass only stops a diff that already shows something the dashboard never has.
    """
    found: list[str] = []
    allowed = {"Resources", "Outputs", "Parameters", "IAM Statement Changes", "IAM Policy Changes"}
    for name in sorted(sections):
        if name not in allowed:
            found.append(f"{stack}: the diff has {name}, which the dashboard never has")
        elif not sections[name]:
            found.append(f"{stack}: the {name} section is empty, so the diff looks cut off")
    for line in sections.get("Parameters", []):
        if not DEEPER.match(line) and not re.match(r"^\[[+~-]\] Parameter BootstrapVersion ", line):
            found.append(f"{stack}: changes a parameter other than CDK's BootstrapVersion: {line}")
    for line in sections.get("Outputs", []):
        m = OUTPUT_LINE.match(line)
        if m is None:
            if not DEEPER.match(line):
                found.append(f"{stack}: unrecognised line in Outputs: {line}")
        elif m["name"] not in DASHBOARD_OUTPUTS:
            found.append(f"{stack}: changes an output the dashboard doesn't have: {line}")
    for r in _resources(sections.get("Resources", [])):
        if r["type"] is None:
            found.append(f"{stack}: unrecognised line in Resources: {r['line']}")
            continue
        rtype, line = r["type"], r["line"]
        if rtype in PROTECTED_TYPES:
            found.append(f"{stack}: changes {PROTECTED_TYPES[rtype]}: {line}")
        elif rtype not in DASHBOARD_TYPES:
            found.append(f"{stack}: has a kind of resource the dashboard never has: {line}")
        elif rtype == "AWS::Cognito::UserPool" and (
                r["op"] == "-" or REPLACE_FLAG.search(r["flag"])
                or any(REPLACE_FLAG.search(rest) for _, _, rest in r["props"])):
            found.append(f"{stack}: deletes or replaces the sign-in user pool (the login would be lost): {line}")
    return found


def _dashboard_change_set_problems(stack: str, changes: list, template: object, account: str | None,
                                   tables: tuple[str, str] | None) -> list[str]:
    found: list[str] = []
    for item in changes:
        rc = item.get("ResourceChange") if isinstance(item, dict) else None
        if not isinstance(item, dict) or item.get("Type") != "Resource" or not isinstance(rc, dict):
            found.append(f"{stack}: unrecognised change set entry")
            continue
        if rc.get("ChangeSetId") or item.get("ChangeSetId"):
            found.append(f"{stack}: nested child change-set links are not allowed")
            continue
        action, rtype, logical = rc.get("Action"), rc.get("ResourceType"), rc.get("LogicalResourceId")
        label = f"{action} {rtype} {logical}"
        if action not in ("Add", "Modify", "Remove"):
            found.append(f"{stack}: unrecognised change action: {label}")
        elif rtype in PROTECTED_TYPES:
            found.append(f"{stack}: changes {PROTECTED_TYPES[rtype]}: {label}")
        elif rtype not in DASHBOARD_TYPES:
            found.append(f"{stack}: has a kind of resource the dashboard never has: {label}")
        elif rtype == "AWS::Cognito::UserPool" and (action == "Remove" or rc.get("Replacement") in ("True", "Conditional")):
            found.append(f"{stack}: deletes or replaces the sign-in user pool (the login would be lost): {label}")
    found.extend(_dashboard_template_problems(stack, template, account, tables))
    return found


def _actions(statement: dict) -> list[str] | None:
    if "NotAction" in statement or "NotResource" in statement or "NotPrincipal" in statement:
        return None
    a = statement.get("Action")
    if isinstance(a, str):
        return [a]
    if isinstance(a, list) and a and all(isinstance(x, str) for x in a):
        return a
    return None


def _resources_of(statement: dict) -> list:
    r = statement.get("Resource")
    return r if isinstance(r, list) else [r]


def _ref(value: object) -> str | None:
    """The logical ID if `value` is exactly {"Ref": id}."""
    if isinstance(value, dict) and set(value) == {"Ref"} and isinstance(value["Ref"], str):
        return value["Ref"]
    return None


def _getatt(value: object) -> tuple[str, str] | None:
    """(logical ID, attribute) if `value` is exactly one Fn::GetAtt."""
    if not isinstance(value, dict) or set(value) != {"Fn::GetAtt"}:
        return None
    g = value["Fn::GetAtt"]
    if isinstance(g, list) and len(g) == 2 and all(isinstance(x, str) for x in g):
        return g[0], g[1]
    if isinstance(g, str) and g.count(".") == 1:
        a, b = g.split(".")
        return a, b
    return None


def _arn_of(value: object, logical_ids: set[str]) -> str | None:
    """The logical ID if `value` is exactly {"Fn::GetAtt": [id, "Arn"]} for one of these resources."""
    g = _getatt(value)
    return g[0] if g is not None and g[1] == "Arn" and g[0] in logical_ids else None


def _render(value: object, account: str, names: dict | None = None) -> str | None:
    """Spell out a template string: plain text, pseudo parameters, Fn::Join with "", and
    Fn::Sub of pseudo parameters only.

    `names` maps ("Ref", id) or ("GetAtt", id, attr) of this stack's own resources to
    placeholders, so a check can say exactly which resource a string points at. Anything
    else (another function, a reference not in `names`) can't be spelled out: None.
    """
    names = names or {}
    if isinstance(value, str):
        return value
    r = _ref(value)
    if r is not None:
        return {"AWS::Partition": "aws", "AWS::Region": REGION, "AWS::AccountId": account}.get(r) \
            or names.get(("Ref", r))
    g = _getatt(value)
    if g is not None:
        return names.get(("GetAtt",) + g)
    if isinstance(value, dict) and set(value) == {"Fn::Sub"} and isinstance(value["Fn::Sub"], str):
        # Only the pseudo parameters may be substituted; any other ${...} can't be spelled out.
        pseudo = {"AWS::Partition": "aws", "AWS::Region": REGION, "AWS::AccountId": account}
        text = re.sub(r"\$\{(AWS::Partition|AWS::Region|AWS::AccountId)\}", lambda m: pseudo[m[1]], value["Fn::Sub"])
        return None if "${" in text else text
    if isinstance(value, dict) and set(value) == {"Fn::Join"}:
        j = value["Fn::Join"]
        if isinstance(j, list) and len(j) == 2 and j[0] == "" and isinstance(j[1], list):
            parts = [_render(x, account, names) for x in j[1]]
            if all(isinstance(p, str) for p in parts):
                return "".join(parts)
    return None


def _as_list(value: object) -> list:
    return value if isinstance(value, list) else [value]


def _dashboard_template_problems(stack: str, template: object, account: str | None,
                                 tables: tuple[str, str] | None) -> list[str]:
    """The dashboard's change-set template must keep the dashboard private and read-only.

    Every reference is checked by its exact shape ({"Ref": id}, {"Fn::GetAtt": [id, "Arn"]}
    or a Fn::Join spelled out to an exact string), never by searching the text, so an extra
    principal, table or target can't ride along next to an allowed one.
    """
    if not isinstance(template, dict) or not isinstance(template.get("Resources"), dict):
        return [f"{stack}: the change set's template can't be read"]
    resources = template["Resources"]
    if template.get("Transform") or any(not isinstance(r, dict) or not isinstance(r.get("Type"), str)
                                        for r in resources.values()):
        return [f"{stack}: the change set template contains a transform or unreadable resource"]
    if not account or not re.fullmatch(r"\d{12}", account):
        return [f"{stack}: the account to deploy to isn't known, so the template can't be checked"]
    if not tables or not all(isinstance(t, str) and re.fullmatch(r"[A-Za-z0-9_.-]{3,255}", t) for t in tables):
        return [f"{stack}: the deploy didn't say which two bot tables the dashboard reads"]
    found: list[str] = []
    by_type: dict[str, set[str]] = {}
    for logical, r in resources.items():
        by_type.setdefault(r["Type"], set()).add(logical)
        if r["Type"] not in DASHBOARD_TYPES:
            found.append(f"{stack}: the template has a kind of resource the dashboard never has: {r['Type']} {logical}")
        if "Condition" in r:
            found.append(f"{stack}: resource {logical} is conditional, which the dashboard never is")
    if "{{resolve:" in json.dumps(template):
        found.append(f"{stack}: the template reads a secret or parameter value at deploy time")
    if found:
        return found
    props = {k: (r.get("Properties") or {}) for k, r in resources.items()}
    if any(not isinstance(p, dict) for p in props.values()):
        return [f"{stack}: the template has a resource whose properties can't be read"]

    for logical, r in resources.items():
        allowed = DASHBOARD_PROPERTIES.get(r["Type"])
        if allowed is not None:
            for key in sorted(set(props[logical]) - allowed):
                found.append(f"{stack}: {r['Type']} {logical} sets {key}, which the dashboard never uses")

    def of(rtype: str) -> set[str]:
        return by_type.get(rtype, set())

    roles, buckets, functions = of("AWS::IAM::Role"), of("AWS::S3::Bucket"), of("AWS::Lambda::Function")
    log_groups, distributions, layers = of("AWS::Logs::LogGroup"), of("AWS::CloudFront::Distribution"), \
        of("AWS::Lambda::LayerVersion")
    pools, clients = of("AWS::Cognito::UserPool"), of("AWS::Cognito::UserPoolClient")
    apis, authorizers, integrations = of("AWS::ApiGatewayV2::Api"), of("AWS::ApiGatewayV2::Authorizer"), \
        of("AWS::ApiGatewayV2::Integration")
    # Placeholders for this stack's own resources, used when spelling out ARNs.
    names: dict = {}
    for b in buckets:
        names[("GetAtt", b, "Arn")] = f"<bucket:{b}>"
    for lg in log_groups:
        names[("GetAtt", lg, "Arn")] = f"<logs:{lg}>"
    for d in distributions:
        names[("Ref", d)] = f"<cdn:{d}>"
        names[("GetAtt", d, "DomainName")] = f"<cdnhost:{d}>"
    for pool in pools:
        names[("Ref", pool)] = f"<pool:{pool}>"
    for api in apis:
        names[("Ref", api)] = f"<api:{api}>"
    for i in integrations:
        names[("Ref", i)] = f"<integration:{i}>"

    def spelled(value: object) -> str | None:
        return _render(value, account, names)

    bucket_arns = {f"<bucket:{b}>" for b in buckets} | {f"<bucket:{b}>/*" for b in buckets}
    assets_bucket = f"cdk-hnb659fds-assets-{account}-{REGION}"
    assets_arns = {f"arn:aws:s3:::{assets_bucket}", f"arn:aws:s3:::{assets_bucket}/*"}
    table_arns = {f"arn:aws:dynamodb:{REGION}:{account}:table/{t}" for t in tables}
    switch_arns = {f"arn:aws:ssm:{REGION}:{account}{s}" for s in KILL_SWITCH_SUFFIXES}
    log_arns = {f"<logs:{lg}>" for lg in log_groups} | {f"<logs:{lg}>:*" for lg in log_groups}

    # Roles: only Lambda may use them, and the only managed policy is basic logging.
    statements: dict[str, list[dict]] = {r: [] for r in roles}
    for role in roles:
        p = props[role]
        trust = (p.get("AssumeRolePolicyDocument") or {}).get("Statement") or []
        if not trust or any(not isinstance(t, dict) or t.get("Effect") != "Allow"
                            or t.get("Action") != "sts:AssumeRole" or "Condition" in t
                            or t.get("Principal") != {"Service": "lambda.amazonaws.com"} for t in trust):
            found.append(f"{stack}: role {role} can be used by something other than Lambda")
        managed = p.get("ManagedPolicyArns") or []
        if not isinstance(managed, list) or any(spelled(m) != f"arn:aws:{LAMBDA_BASIC}" for m in managed):
            found.append(f"{stack}: role {role} has a managed policy other than basic Lambda logging")
        for doc in p.get("Policies") or []:
            statements[role].extend(_as_list(((doc or {}).get("PolicyDocument") or {}).get("Statement") or []))
    for logical in of("AWS::IAM::Policy"):
        p = props[logical]
        attached = p.get("Roles") or []
        if p.get("Users") or p.get("Groups") or not isinstance(attached, list) or not attached:
            found.append(f"{stack}: policy {logical} isn't attached only to this stack's roles")
            continue
        for ref in attached:
            target = _ref(ref)
            if target not in roles:
                found.append(f"{stack}: policy {logical} is attached to a role outside this stack")
                continue
            statements[target].extend(_as_list((p.get("PolicyDocument") or {}).get("Statement") or []))

    readers = [r for r in roles if props[r].get("Description") == DASHBOARD_READER_DESCRIPTION]
    if len(readers) != 1:
        found.append(f"{stack}: the template should have exactly one read-only reader role, not {len(readers)}")
    for role, sts in statements.items():
        is_reader = role in readers
        denied: set[str] = set()
        for st in sts:
            actions = _actions(st) if isinstance(st, dict) else None
            if actions is None:
                found.append(f"{stack}: role {role} has a policy statement that can't be checked")
                continue
            if st.get("Effect") == "Deny":
                # A deny only counts when nothing narrows it: every resource, no condition.
                if _resources_of(st) == ["*"] and "Condition" not in st:
                    denied.update(actions)
                continue
            if st.get("Effect") != "Allow":
                found.append(f"{stack}: role {role} has a statement that is neither Allow nor Deny")
                continue
            res = [spelled(x) for x in _resources_of(st)]
            for a in actions:
                if is_reader:
                    if a not in READER_ALLOWED:
                        found.append(f"{stack}: the reader may not be allowed {a}")
                    elif a == "ssm:GetParameter" and not set(res) <= switch_arns:
                        found.append(f"{stack}: the reader may read only the two kill switch parameters")
                    elif a.startswith("logs:") and not set(res) <= log_arns:
                        found.append(f"{stack}: the reader may log only to its own log group")
                    elif a.startswith("dynamodb:") and not set(res) <= table_arns:
                        found.append(f"{stack}: the reader may read only the two bot tables, in this account")
                    elif a == "cloudwatch:DescribeAlarms" and res != ["*"]:
                        found.append(f"{stack}: the reader's alarm read can't be checked")
                elif a in HELPER_OTHER:
                    if res != ["*"]:
                        found.append(f"{stack}: role {role} has a CloudFront permission that can't be checked")
                elif a in HELPER_READ:
                    if not set(res) <= bucket_arns | assets_arns:
                        found.append(f"{stack}: role {role} may read S3 outside the page and CDK asset buckets")
                elif a in HELPER_WRITE:
                    if not set(res) <= bucket_arns:
                        found.append(f"{stack}: role {role} may write S3 outside the dashboard's page bucket")
                else:
                    found.append(f"{stack}: role {role} may not be allowed {a}")
        if is_reader and not READER_REQUIRED_DENIES <= denied:
            found.append(f"{stack}: the reader role is missing its explicit denies on writes, secrets and invokes")

    # Lambdas: each runs with one of this stack's roles; exactly one runs as the reader.
    reader_fns: set[str] = set()
    for f in functions:
        p = props[f]
        role = _arn_of(p.get("Role"), roles)
        if role is None:
            found.append(f"{stack}: Lambda {f} runs with a role outside this stack")
        elif role in readers:
            reader_fns.add(f)
        if any(_ref(x) not in layers for x in p.get("Layers") or []):
            found.append(f"{stack}: Lambda {f} uses a layer from outside this stack")
        env = ((p.get("Environment") or {}).get("Variables") or {})
        if any("SECRET" in k.upper() for k in env) or "secretsmanager" in json.dumps(env):
            found.append(f"{stack}: Lambda {f} is pointed at a secret")
    if len(reader_fns) != 1:
        found.append(f"{stack}: exactly one Lambda should run as the reader, not {len(reader_fns)}")
    for f in reader_fns:
        env = ((props[f].get("Environment") or {}).get("Variables") or {})
        if (env.get("DAILY_TABLE"), env.get("INTRADAY_TABLE")) != tuple(tables):
            found.append(f"{stack}: the reader isn't pointed at the two bot tables the deploy named")
    helper_fns = functions - reader_fns

    # The CDK helpers must run this stack's own helper Lambdas on this stack's bucket and CDN.
    for logical in of("Custom::S3AutoDeleteObjects"):
        p = props[logical]
        if set(p) != {"ServiceToken", "BucketName"} or _arn_of(p.get("ServiceToken"), helper_fns) is None \
                or _ref(p.get("BucketName")) not in buckets:
            found.append(f"{stack}: the bucket clean-up {logical} doesn't run this stack's helper on its page bucket")
    deployment_keys = {"ServiceToken", "SourceBucketNames", "SourceObjectKeys", "SourceMarkers",
                       "SourceMarkersConfig", "DestinationBucketName", "DestinationBucketKeyPrefix",
                       "WaitForDistributionInvalidation", "Prune", "DistributionId", "DistributionPaths",
                       "OutputObjectKeys", "Extract", "RetainOnDelete"}
    for logical in of("Custom::CDKBucketDeployment"):
        p = props[logical]
        sources = p.get("SourceBucketNames")
        if (not set(p) <= deployment_keys or _arn_of(p.get("ServiceToken"), helper_fns) is None
                or _ref(p.get("DestinationBucketName")) not in buckets
                or ("DistributionId" in p and _ref(p["DistributionId"]) not in distributions)
                or not isinstance(sources, list) or not sources
                or any(spelled(s) != assets_bucket for s in sources)):
            found.append(f"{stack}: the page upload {logical} doesn't run this stack's helper "
                         f"from the CDK asset bucket into its page bucket and CDN")

    # The page bucket: private, and its policy grants only CloudFront and this stack's helper roles.
    for b in buckets:
        block = props[b].get("PublicAccessBlockConfiguration") or {}
        if not all(block.get(k) is True for k in
                   ("BlockPublicAcls", "BlockPublicPolicy", "IgnorePublicAcls", "RestrictPublicBuckets")):
            found.append(f"{stack}: the page bucket {b} doesn't block all public access")
    cdn_arns = {f"arn:aws:cloudfront::{account}:distribution/<cdn:{d}>" for d in distributions}
    helper_roles = roles - set(readers)
    for logical in of("AWS::S3::BucketPolicy"):
        p = props[logical]
        bucket = _ref(p.get("Bucket"))
        if bucket not in buckets:
            found.append(f"{stack}: bucket policy {logical} is on a bucket outside this stack")
            continue
        own = {f"<bucket:{bucket}>", f"<bucket:{bucket}>/*"}
        for st in _as_list((p.get("PolicyDocument") or {}).get("Statement") or []):
            actions = _actions(st) if isinstance(st, dict) else None
            if actions is None:
                found.append(f"{stack}: bucket policy {logical} has a statement that can't be checked")
                continue
            if st.get("Effect") == "Deny":
                continue
            principal = st.get("Principal")
            res = {spelled(x) for x in _resources_of(st)}
            condition = st.get("Condition")
            cdn_only = (
                principal == {"Service": "cloudfront.amazonaws.com"} and actions == ["s3:GetObject"]
                and res == {f"<bucket:{bucket}>/*"}
                and isinstance(condition, dict) and set(condition) == {"StringEquals"}
                and isinstance(condition["StringEquals"], dict)
                and set(condition["StringEquals"]) == {"AWS:SourceArn"}
                and spelled(condition["StringEquals"]["AWS:SourceArn"]) in cdn_arns)
            role_only = (
                isinstance(principal, dict) and set(principal) == {"AWS"}
                and _arn_of(principal["AWS"], helper_roles) is not None
                and "Condition" not in st and set(actions) <= HELPER_READ | HELPER_WRITE and res <= own)
            if not (cdn_only or role_only):
                found.append(f"{stack}: bucket policy {logical} grants access to something other than "
                             f"CloudFront or this stack's helper roles")

    # Sign-in: one admin-only pool with MFA; its client and domain belong to it.
    for logical in pools:
        p = props[logical]
        if (p.get("AdminCreateUserConfig") or {}).get("AllowAdminCreateUserOnly") is not True \
                or p.get("MfaConfiguration") != "ON":
            found.append(f"{stack}: the user pool allows self sign-up or sign-in without MFA")
    if len(pools) != 1:
        found.append(f"{stack}: the template should have exactly one user pool")
    for logical in clients | of("AWS::Cognito::UserPoolDomain"):
        if _ref(props[logical].get("UserPoolId")) not in pools:
            found.append(f"{stack}: {logical} belongs to a user pool outside this stack")
    for logical in pools:
        admin = (props[logical].get("AdminCreateUserConfig") or {})
        if not set(admin) <= {"AllowAdminCreateUserOnly", "InviteMessageTemplate", "UnusedAccountValidityDays"}:
            found.append(f"{stack}: the user pool's sign-up settings can't be checked")
    # The page's sign-in may send you back only to this stack's CloudFront page, by code grant.
    pages = {f"https://<cdnhost:{d}>/" for d in distributions}
    for logical in clients:
        p = props[logical]
        urls = [*_as_list(p.get("CallbackURLs") or []), *_as_list(p.get("LogoutURLs") or [])]
        if (not p.get("CallbackURLs") or any(spelled(u) not in pages for u in urls)
                or p.get("AllowedOAuthFlows") != ["code"] or p.get("AllowedOAuthFlowsUserPoolClient") is not True
                or p.get("GenerateSecret") not in (None, False)
                or p.get("SupportedIdentityProviders") != ["COGNITO"]
                or not isinstance(p.get("AllowedOAuthScopes"), list)
                or not set(p["AllowedOAuthScopes"]) <= {"openid", "email", "profile"}):
            found.append(f"{stack}: the sign-in client {logical} may send you somewhere other than the "
                         f"dashboard page, or uses a grant other than code")
    # CloudFront serves only the page bucket, through its origin access control, with no edge code.
    oacs = of("AWS::CloudFront::OriginAccessControl")
    for logical in distributions:
        config = props[logical].get("DistributionConfig") or {}
        origins = config.get("Origins") if isinstance(config, dict) else None
        behavior = config.get("DefaultCacheBehavior") if isinstance(config, dict) else None
        if (not isinstance(config, dict) or not set(config) <= DISTRIBUTION_CONFIG
                or not isinstance(behavior, dict) or not set(behavior) <= CACHE_BEHAVIOR
                or not isinstance(origins, list) or not origins
                or any(not isinstance(o, dict) or set(o) != {"DomainName", "Id", "OriginAccessControlId",
                                                             "S3OriginConfig"}
                       or _getatt(o["DomainName"]) not in {(b, "RegionalDomainName") for b in buckets}
                       or _getatt(o["OriginAccessControlId"]) not in {(a, "Id") for a in oacs}
                       or o["S3OriginConfig"] != {"OriginAccessIdentity": ""} for o in origins)):
            found.append(f"{stack}: the CloudFront distribution {logical} serves something other than the "
                         f"page bucket, or runs code at the edge")

    # The API: one HTTP API whose only door is a JWT check against this stack's pool and client,
    # and whose only target is the reader.
    if len(apis) != 1 or len(authorizers) != 1:
        found.append(f"{stack}: the template should have exactly one API with one sign-in check")
    pool_issuers = {f"https://cognito-idp.{REGION}.amazonaws.com/<pool:{pool}>" for pool in pools}
    for logical in apis:
        if props[logical].get("ProtocolType") != "HTTP":
            found.append(f"{stack}: the API {logical} isn't an HTTP API")
    for logical in authorizers:
        p = props[logical]
        jwt = p.get("JwtConfiguration") or {}
        audience = jwt.get("Audience") if isinstance(jwt, dict) else None
        if (_ref(p.get("ApiId")) not in apis or p.get("AuthorizerType") != "JWT"
                or p.get("IdentitySource") != ["$request.header.Authorization"]
                or not isinstance(audience, list) or not audience
                or any(_ref(x) not in clients for x in audience)
                or spelled(jwt.get("Issuer")) not in pool_issuers):
            found.append(f"{stack}: the API's sign-in check {logical} doesn't accept only this stack's "
                         f"user pool and client")
    for logical in integrations:
        p = props[logical]
        if (_ref(p.get("ApiId")) not in apis or p.get("IntegrationType") != "AWS_PROXY"
                or _arn_of(p.get("IntegrationUri"), reader_fns) is None):
            found.append(f"{stack}: API integration {logical} calls something other than the reader")
    targets = {f"integrations/<integration:{i}>" for i in integrations}
    for logical in of("AWS::ApiGatewayV2::Route"):
        p = props[logical]
        if (not str(p.get("RouteKey", "")).startswith("GET ") or p.get("AuthorizationType") != "JWT"
                or _ref(p.get("AuthorizerId")) not in authorizers or _ref(p.get("ApiId")) not in apis
                or spelled(p.get("Target")) not in targets):
            found.append(f"{stack}: API route {logical} isn't a signed-in GET route to the reader")
    for logical in of("AWS::ApiGatewayV2::Stage"):
        if _ref(props[logical].get("ApiId")) not in apis:
            found.append(f"{stack}: API stage {logical} is on an API outside this stack")
    source_arn = re.compile(rf"arn:aws:execute-api:{REGION}:{account}:<api:[A-Za-z0-9]+>/[A-Za-z0-9*$/_-]+")
    for logical in of("AWS::Lambda::Permission"):
        p = props[logical]
        fn = _arn_of(p.get("FunctionName"), reader_fns) or (
            _ref(p.get("FunctionName")) if _ref(p.get("FunctionName")) in reader_fns else None)
        arn = spelled(p.get("SourceArn"))
        if (p.get("Principal") != "apigateway.amazonaws.com" or p.get("Action") != "lambda:InvokeFunction"
                or fn is None or "SourceAccount" in p and p["SourceAccount"] != account
                or arn is None or not source_arn.fullmatch(arn)):
            found.append(f"{stack}: Lambda permission {logical} lets something other than this stack's API "
                         f"call the reader")
    return found


# ---------------------------------------------------------------- local agent access stack

AGENT_ACTIONS = json.loads((Path(__file__).resolve().parent.parent / "infra" / "agent-access-actions.json")
                           .read_text(encoding="utf-8"))
AGENT_ALLOWED = set(AGENT_ACTIONS["agent_allowed"])
OPERATOR_ALLOWED = set(AGENT_ACTIONS["operator_allowed"])
# The operator's pinned schedule definitions; the deploy variables fill in names, roles and targets.
AGENT_PINNED = json.loads((Path(__file__).resolve().parent.parent / "infra" / "agent-operator-schedules.json")
                          .read_text(encoding="utf-8"))
# The only agent actions that may be allowed on "*": listing and metric reads that take no resource.
AGENT_ANY_RESOURCE = {
    "cloudformation:ListStacks", "lambda:ListFunctions", "scheduler:ListSchedules", "scheduler:ListScheduleGroups",
    "cloudwatch:DescribeAlarms", "cloudwatch:DescribeAlarmHistory", "cloudwatch:GetMetricData",
    "cloudwatch:GetMetricStatistics", "cloudwatch:ListMetrics", "logs:DescribeLogGroups", "logs:GetQueryResults",
    "logs:StopQuery",
}
# Every kind of resource the agent access stack may hold. An access key, login profile,
# group, bot resource or anything else is never on this list.
AGENT_TYPES = {
    "AWS::IAM::User", "AWS::IAM::Role", "AWS::IAM::Policy", "AWS::IAM::ManagedPolicy",
    "AWS::Lambda::Function", "AWS::Lambda::EventInvokeConfig", "AWS::Logs::LogGroup",
    "AWS::Budgets::Budget", "AWS::Budgets::BudgetsAction", "AWS::CDK::Metadata",
}
AGENT_OUTPUTS = {"AgentUserName", "AgentRoleArn", "FreezePolicyArn", "BudgetName", "OperatorFunctionName"}
AGENT_USER_NAME = "paperpilot-local-agent"
AGENT_ROLE_NAME = "PaperPilotLocalAgent"
FREEZE_POLICY_NAME = "PaperPilotLocalAgentFreeze"
OPERATOR_FUNCTION_NAME = "paperpilot-agent-operator"
INTRADAY_FUNCTION_NAME = "paperpilot-intraday-paper"
AGENT_BUDGET_NAME = "PaperPilotMonthly"
AGENT_DEFAULT_MONTHLY_LIMIT = 50
INTRADAY_SCHEDULE_GROUP = "paperpilot-intraday-paper"
INTRADAY_SCHEDULE_NAMES = (
    "scan", "monitor-open", "monitor-midday", "monitor-late", "early-exit", "regular-exit",
    "early-flat-check", "regular-flat-check", "missed-scan-check")
# Denies the agent role must carry on every resource, whatever else changes.
AGENT_REQUIRED_DENIES = {
    "iam:Attach*", "iam:Detach*", "iam:Create*", "iam:Put*", "iam:Update*", "iam:Delete*", "iam:PassRole",
    "sts:*", "secretsmanager:*", "budgets:*", "organizations:*", "lambda:UpdateFunctionCode",
    "lambda:UpdateFunctionConfiguration", "lambda:CreateFunction", "lambda:AddPermission",
    "scheduler:UpdateSchedule", "scheduler:CreateSchedule", "scheduler:DeleteSchedule",
    "cloudformation:Create*", "cloudformation:Update*", "cloudformation:Delete*", "cloudformation:Execute*",
    "dynamodb:DeleteTable", "dynamodb:PutItem", "cloudtrail:StopLogging",
}
AGENT_PROPERTIES = {
    "AWS::IAM::User": {"UserName", "Tags"},
    "AWS::IAM::Role": {"AssumeRolePolicyDocument", "Description", "Policies", "RoleName", "MaxSessionDuration", "Tags"},
    "AWS::IAM::Policy": {"PolicyDocument", "PolicyName", "Roles", "Users"},
    "AWS::IAM::ManagedPolicy": {"PolicyDocument", "ManagedPolicyName", "Description", "Path"},
    "AWS::Lambda::Function": {"Architectures", "Code", "Description", "Environment", "FunctionName", "Handler",
                              "LoggingConfig", "MemorySize", "ReservedConcurrentExecutions", "Role", "Runtime",
                              "Timeout", "Tags"},
    "AWS::Lambda::EventInvokeConfig": {"FunctionName", "Qualifier", "MaximumRetryAttempts"},
    "AWS::Logs::LogGroup": {"RetentionInDays", "Tags"},
    "AWS::Budgets::Budget": {"Budget", "NotificationsWithSubscribers"},
    "AWS::Budgets::BudgetsAction": {"ActionThreshold", "ActionType", "ApprovalModel", "BudgetName", "Definition",
                                    "ExecutionRoleArn", "NotificationType", "Subscribers"},
    "AWS::CDK::Metadata": {"Analytics"},
}


def agent_expected_from_env(env: dict) -> dict | None:
    """The names the agent stack was deployed for, from the deploy variables, or None if any is missing."""
    keys = ("AGENT_DAILY_FUNCTION", "AGENT_DAILY_SCHEDULES", "AGENT_DAILY_SCHEDULER_ROLE",
            "AGENT_INTRADAY_SCHEDULER_ROLE", "DASHBOARD_DAILY_TABLE", "DASHBOARD_INTRADAY_TABLE")
    if not all(env.get(k) for k in keys):
        return None
    daily = [n.strip() for n in env["AGENT_DAILY_SCHEDULES"].split(",") if n.strip()]
    limit: object = env.get("AGENT_MONTHLY_LIMIT") or AGENT_DEFAULT_MONTHLY_LIMIT
    try:
        limit = float(limit)
    except ValueError:
        pass  # left as text, so it matches no budget amount and the deploy stops
    return {"daily_function": env["AGENT_DAILY_FUNCTION"], "daily_schedules": daily, "monthly_limit": limit,
            "daily_role": env["AGENT_DAILY_SCHEDULER_ROLE"], "intraday_role": env["AGENT_INTRADAY_SCHEDULER_ROLE"],
            "tables": (env["DASHBOARD_DAILY_TABLE"], env["DASHBOARD_INTRADAY_TABLE"])}


OPERATOR_SOURCE = Path(__file__).resolve().parent.parent / "paperpilot" / "agent_operator"
CDK_ASSET_BUCKET_SUB = "cdk-hnb659fds-assets-${AWS::AccountId}-${AWS::Region}"


def cdk_asset_bucket_ok(value: object, account: str | None, *, in_template: bool) -> bool:
    """True only for the CDK asset bucket of this account and region, in either of the two
    forms the default synthesizer writes: the pseudo-parameter form when the stack has no
    environment ({"Fn::Sub": ...} in a template, the bare placeholder string in an assets
    manifest), or the exact concrete name when the stack is bound to an account and region,
    as bin/paperpilot-agent-access.ts is in CI. Any other bucket, account or region is refused."""
    if value == ({"Fn::Sub": CDK_ASSET_BUCKET_SUB} if in_template else CDK_ASSET_BUCKET_SUB):
        return True
    return isinstance(account, str) and re.fullmatch(r"\d{12}", account) is not None \
        and value == f"cdk-hnb659fds-assets-{account}-{REGION}"


def agent_assets_from_manifest(path: str, account: str | None = None) -> dict:
    """The zip assets this run's own synth staged, from cdk.out's <stack>.assets.json:
    object key in the CDK asset bucket -> the staged directory it was zipped from.
    Destinations count only in this account's and region's CDK asset bucket."""
    manifest = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("dockerImages"):
        raise ValueError("unexpected assets manifest")
    out = {}
    for asset in (manifest.get("files") or {}).values():
        source = asset.get("source") or {}
        if source.get("packaging") != "zip" or not isinstance(source.get("path"), str):
            continue
        staged = (Path(path).parent / source["path"]).resolve()
        for dest in (asset.get("destinations") or {}).values():
            if cdk_asset_bucket_ok(dest.get("bucketName"), account, in_template=False) \
                    and isinstance(dest.get("objectKey"), str):
                out[dest["objectKey"]] = staged
    return out


def _source_files(root: Path) -> dict | None:
    """Relative path -> bytes for every file under `root`, without Python caches."""
    if not root.is_dir():
        return None
    return {str(f.relative_to(root)): f.read_bytes() for f in sorted(root.rglob("*"))
            if f.is_file() and "__pycache__" not in f.parts and f.suffix != ".pyc"}


def _agent_diff_problems(stack: str, sections: dict[str, list[str]]) -> list[str]:
    """First pass on the diff text: only the agent stack's own kinds of resources, nothing removed or replaced.

    The change set and its whole template are checked before anything runs.
    """
    found: list[str] = []
    allowed = {"Resources", "Outputs", "Parameters", "Conditions", "IAM Statement Changes", "IAM Policy Changes"}
    for name in sorted(sections):
        if name not in allowed:
            found.append(f"{stack}: the diff has {name}, which the agent stack never has")
        elif not sections[name]:
            found.append(f"{stack}: the {name} section is empty, so the diff looks cut off")
    for line in sections.get("Parameters", []):
        if not DEEPER.match(line) and not re.match(r"^\[[+~-]\] Parameter BootstrapVersion ", line):
            found.append(f"{stack}: changes a parameter other than CDK's BootstrapVersion: {line}")
    for line in sections.get("Outputs", []):
        m = OUTPUT_LINE.match(line)
        if m is None:
            if not DEEPER.match(line):
                found.append(f"{stack}: unrecognised line in Outputs: {line}")
        elif m["name"] not in AGENT_OUTPUTS:
            found.append(f"{stack}: changes an output the agent stack doesn't have: {line}")
    for r in _resources(sections.get("Resources", [])):
        if r["type"] is None:
            found.append(f"{stack}: unrecognised line in Resources: {r['line']}")
            continue
        rtype, line = r["type"], r["line"]
        if rtype in PROTECTED_TYPES:
            found.append(f"{stack}: changes {PROTECTED_TYPES[rtype]}: {line}")
        elif rtype not in AGENT_TYPES:
            found.append(f"{stack}: has a kind of resource the agent stack never has: {line}")
        elif r["op"] == "-" or REPLACE_FLAG.search(r["flag"]) or any(REPLACE_FLAG.search(rest) for _, _, rest in r["props"]):
            found.append(f"{stack}: removes or replaces a resource (the freeze or the fence could be lost): {line}")
    return found


def _agent_change_set_problems(stack: str, changes: list, template: object, account: str | None,
                               expected: dict | None) -> list[str]:
    found: list[str] = []
    for item in changes:
        rc = item.get("ResourceChange") if isinstance(item, dict) else None
        if not isinstance(item, dict) or item.get("Type") != "Resource" or not isinstance(rc, dict):
            found.append(f"{stack}: unrecognised change set entry")
            continue
        if rc.get("ChangeSetId") or item.get("ChangeSetId"):
            found.append(f"{stack}: nested child change-set links are not allowed")
            continue
        action, rtype, logical = rc.get("Action"), rc.get("ResourceType"), rc.get("LogicalResourceId")
        label = f"{action} {rtype} {logical}"
        if action not in ("Add", "Modify"):
            found.append(f"{stack}: only adds and changes are automatic; {label} needs a reviewed deploy")
        elif rtype in PROTECTED_TYPES:
            found.append(f"{stack}: changes {PROTECTED_TYPES[rtype]}: {label}")
        elif rtype not in AGENT_TYPES:
            found.append(f"{stack}: has a kind of resource the agent stack never has: {label}")
        elif action == "Modify" and rc.get("Replacement") in ("True", "Conditional"):
            found.append(f"{stack}: may replace a resource (the freeze or the fence could be lost): {label}")
    actions = [(item.get("ResourceChange") or {}).get("Action") for item in changes if isinstance(item, dict)]
    if changes and all(a == "Add" for a in actions) and isinstance(template, dict) \
            and isinstance(template.get("Resources"), dict):
        # A create must make every resource in the template: none may be left out of it.
        added = {(item.get("ResourceChange") or {}).get("LogicalResourceId") for item in changes}
        missing = sorted(set(template["Resources"]) - added)
        if missing:
            found.append(f"{stack}: creating the stack leaves out {', '.join(missing)}")
    found.extend(agent_template_problems(stack, template, account, expected))
    return found


def _statements(doc: object) -> list | None:
    if not isinstance(doc, dict):
        return None
    st = doc.get("Statement")
    st = st if isinstance(st, list) else [st]
    return st if all(isinstance(s, dict) for s in st) else None


def _trust(role: dict) -> list:
    """The principals a role's trust policy allows, as (kind, value) pairs."""
    out = []
    for s in _statements(role.get("AssumeRolePolicyDocument")) or [None]:
        if not isinstance(s, dict) or s.get("Effect") != "Allow" or s.get("Action") != "sts:AssumeRole" \
                or set(s) - {"Effect", "Action", "Principal", "Condition"} or not isinstance(s.get("Principal"), dict):
            out.append(("unreadable", None))
            continue
        for kind, value in s["Principal"].items():
            for v in _as_list(value):
                out.append((kind, json.dumps(v, sort_keys=True), s.get("Condition")))
    return out


def agent_template_problems(stack: str, template: object, account: str | None, expected: dict | None) -> list[str]:
    """The agent stack's template must keep the agent fenced in and the freeze armed.

    References are checked by exact shape ({"Ref": id}, {"Fn::GetAtt": [id, "Arn"]}, or a
    Fn::Join spelled out to an exact string), never by searching the text.
    """
    if not isinstance(template, dict) or not isinstance(template.get("Resources"), dict):
        return [f"{stack}: the change set's template can't be read"]
    resources = template["Resources"]
    if template.get("Transform") or any(not isinstance(r, dict) or not isinstance(r.get("Type"), str)
                                        for r in resources.values()):
        return [f"{stack}: the change set template contains a transform or unreadable resource"]
    if not account or not re.fullmatch(r"\d{12}", account):
        return [f"{stack}: the account to deploy to isn't known, so the template can't be checked"]
    if expected is None:
        return [f"{stack}: the deploy didn't say which bot function, tables, schedules and roles the agent is for"]
    found: list[str] = []
    if "Conditions" in template:
        found.append(f"{stack}: the template has conditions, so a resource such as the freeze could be left out")
    of: dict[str, list[str]] = {}
    for logical, r in resources.items():
        rtype = r["Type"]
        if "Condition" in r:
            found.append(f"{stack}: {logical} is created only on a condition; every agent resource is unconditional")
        of.setdefault(rtype, []).append(logical)
        if rtype not in AGENT_TYPES:
            found.append(f"{stack}: has a kind of resource the agent stack never has: {rtype} {logical}")
            continue
        props = r.get("Properties") or {}
        extra = set(props) - AGENT_PROPERTIES[rtype]
        if not isinstance(props, dict) or extra:
            found.append(f"{stack}: {rtype} {logical} sets properties the agent stack never sets: {sorted(extra)}")
        if r.get("DeletionPolicy") not in (None, "Delete", "Retain") or "UpdateReplacePolicy" in r and \
                r["UpdateReplacePolicy"] not in ("Delete", "Retain"):
            found.append(f"{stack}: {logical} has an unexpected deletion policy")
    if found:
        return found

    def one(rtype: str) -> str | None:
        ids = of.get(rtype, [])
        if len(ids) != 1:
            found.append(f"{stack}: expected exactly one {rtype}, found {len(ids)}")
            return None
        return ids[0]

    P = lambda logical: resources[logical].get("Properties") or {}  # noqa: E731
    user, fn, budget, action, freeze = (one("AWS::IAM::User"), one("AWS::Lambda::Function"),
                                        one("AWS::Budgets::Budget"), one("AWS::Budgets::BudgetsAction"),
                                        one("AWS::IAM::ManagedPolicy"))
    roles = of.get("AWS::IAM::Role", [])
    if found:
        return found
    if P(user).get("UserName") != AGENT_USER_NAME:
        found.append(f"{stack}: the agent user isn't {AGENT_USER_NAME}")
    agent_roles = [r for r in roles if P(r).get("RoleName") == AGENT_ROLE_NAME]
    operator_role = _arn_of(P(fn).get("Role"), set(roles))
    budget_role = _arn_of(P(action).get("ExecutionRoleArn"), set(roles))
    if len(agent_roles) != 1 or operator_role is None or budget_role is None \
            or len({agent_roles[0], operator_role, budget_role}) != 3 or len(roles) != 3:
        return found + [f"{stack}: expected exactly three roles: the agent's, the operator's and the budget action's"]
    agent_role = agent_roles[0]

    names = {("Ref", agent_role): AGENT_ROLE_NAME, ("GetAtt", agent_role, "Arn"): f"arn:aws:iam::{account}:role/{AGENT_ROLE_NAME}",
             ("Ref", user): AGENT_USER_NAME, ("GetAtt", user, "Arn"): f"arn:aws:iam::{account}:user/{AGENT_USER_NAME}",
             ("Ref", freeze): "<freeze policy>", ("Ref", fn): OPERATOR_FUNCTION_NAME,
             ("GetAtt", fn, "Arn"): f"arn:aws:lambda:{REGION}:{account}:function:{OPERATOR_FUNCTION_NAME}"}
    for lg in of.get("AWS::Logs::LogGroup", []):
        names[("GetAtt", lg, "Arn")] = f"<log group {lg}>"
        names[("Ref", lg)] = f"<log group {lg}>"

    # Trust: each role trusts exactly what it should.
    for role, want in ((agent_role, [("AWS", json.dumps({"Fn::GetAtt": [user, "Arn"]}, sort_keys=True), None)]),
                       (operator_role, [("Service", json.dumps("lambda.amazonaws.com"), None)])):
        if _trust(resources[role]["Properties"]) != want:
            found.append(f"{stack}: role {role} is trusted by something other than its one principal")
    bt = _trust(resources[budget_role]["Properties"])
    cond = bt[0][2] if len(bt) == 1 else None
    if len(bt) != 1 or bt[0][:2] != ("Service", json.dumps("budgets.amazonaws.com")) \
            or not isinstance(cond, dict) or list(cond) != ["StringEquals"] \
            or not isinstance(cond["StringEquals"], dict) or list(cond["StringEquals"]) != ["aws:SourceAccount"] \
            or _render(cond["StringEquals"]["aws:SourceAccount"], account) != account:
        found.append(f"{stack}: the budget action's role is trusted by something other than AWS Budgets in this account")
    if not isinstance(P(agent_role).get("MaxSessionDuration", 3600), int) or P(agent_role).get("MaxSessionDuration", 3600) > 3600:
        found.append(f"{stack}: the agent's sessions may last longer than an hour")

    # Every policy: whose it is, and its statements.
    docs: dict[str, list] = {agent_role: [], operator_role: [], budget_role: [], user: []}
    for role in (agent_role, operator_role, budget_role):
        for p in P(role).get("Policies") or []:
            st = _statements(p.get("PolicyDocument") if isinstance(p, dict) else None)
            if st is None:
                found.append(f"{stack}: an inline policy on {role} can't be read")
            else:
                docs[role].extend(st)
    for logical in of.get("AWS::IAM::Policy", []):
        p = P(logical)
        owners = [_ref(x) for x in _as_list(p.get("Roles") or [])] + [_ref(x) for x in _as_list(p.get("Users") or [])]
        st = _statements(p.get("PolicyDocument"))
        if len(owners) != 1 or owners[0] not in docs or st is None:
            found.append(f"{stack}: policy {logical} isn't attached to exactly one of the stack's own principals")
        else:
            docs[owners[0]].extend(st)

    def allows(statements: list, allowed: set, who: str) -> list[dict]:
        out = []
        for s in statements:
            if s.get("Effect") == "Deny":
                continue  # a deny only takes rights away; the required denies are checked separately
            acts = _actions(s)
            if acts is None:
                found.append(f"{stack}: {who} has an allow with NotAction, NotResource or an unreadable action")
                continue
            if s.get("Effect") == "Allow":
                bad = [a for a in acts if a not in allowed or "*" in a]
                if bad:
                    found.append(f"{stack}: {who} may not allow {', '.join(sorted(bad))}")
                out.append(s)
            elif s.get("Effect") != "Deny":
                found.append(f"{stack}: {who} has a statement that's neither Allow nor Deny")
        return out

    def spelled(values) -> list:
        return [_render(v, account, names) for v in _as_list(values)]

    # The agent: its one write is invoking the operator, and the required denies stay.
    operator_arn = names[("GetAtt", fn, "Arn")]
    pre = f"arn:aws:{{}}:{REGION}:{account}:"
    fns = [f"{pre.format('lambda')}function:{n}" for n in
           (expected["daily_function"], INTRADAY_FUNCTION_NAME, OPERATOR_FUNCTION_NAME)]
    readable = {
        "cloudformation": {f"{pre.format('cloudformation')}stack/PaperPilot*/*"},
        "lambda": set(fns) | {f"{f}:*" for f in fns},
        "scheduler": {f"{pre.format('scheduler')}{x}" for x in (
            "schedule/default/*", f"schedule/{INTRADAY_SCHEDULE_GROUP}/*",
            "schedule-group/default", f"schedule-group/{INTRADAY_SCHEDULE_GROUP}")},
        "dynamodb": {f"{pre.format('dynamodb')}table/{t}{x}" for t in expected["tables"] for x in ("", "/index/*")},
        "ssm": {f"arn:aws:ssm:{REGION}:{account}{x}" for x in KILL_SWITCH_SUFFIXES},
        "logs": {f"{pre.format('logs')}log-group:PaperPilot*", f"{pre.format('logs')}log-group:PaperPilot*:*"},
    }
    for s in allows(docs[agent_role], AGENT_ALLOWED, "the agent role"):
        acts, res = _actions(s), spelled(s.get("Resource"))
        if "lambda:InvokeFunction" in acts:
            if acts != ["lambda:InvokeFunction"] or res != [operator_arn]:
                found.append(f"{stack}: the agent may invoke something other than the operator")
        elif not res or any(r is None for r in res):
            found.append(f"{stack}: an agent allow statement names resources that can't be spelled out")
        else:
            for a in acts:
                ok = {"*"} if a in AGENT_ANY_RESOURCE else readable.get(a.split(":")[0], set())
                wide = sorted(r for r in res if r not in ok)
                if wide:
                    found.append(f"{stack}: the agent role may use {a} on {', '.join(wide)}, "
                                 f"beyond the bots' own resources")
        if s.get("Condition") or set(s) - {"Sid", "Effect", "Action", "Resource"}:
            found.append(f"{stack}: an agent allow statement has conditions or other keys, which it never needs")
    deny_all = [s for s in docs[agent_role] if s.get("Effect") == "Deny" and s.get("Resource") == "*"
                and _actions(s) is not None and not s.get("Condition")]
    denied = {a for s in deny_all for a in _actions(s)}
    missing = AGENT_REQUIRED_DENIES - denied
    if missing:
        found.append(f"{stack}: the agent role no longer denies {', '.join(sorted(missing))}")
    if not any(s.get("Effect") == "Deny" and s.get("Action") == "lambda:InvokeFunction"
               and set(s) <= {"Sid", "Effect", "Action", "NotResource"}
               and spelled(s.get("NotResource")) == [operator_arn] for s in docs[agent_role]):
        found.append(f"{stack}: the agent role no longer denies invoking anything but the operator")
    kill_switches = sorted(f"arn:aws:ssm:{REGION}:{account}{x}" for x in KILL_SWITCH_SUFFIXES)
    if not any(s.get("Effect") == "Deny" and _actions(s) is not None and not s.get("Condition")
               and {"ssm:PutParameter", "ssm:DeleteParameter", "ssm:LabelParameterVersion"} <= set(_actions(s))
               and sorted(r or "" for r in spelled(s.get("Resource"))) == kill_switches for s in docs[agent_role]):
        found.append(f"{stack}: the agent role no longer denies writes to both kill switches")
    if docs[user] and [(_actions(s), spelled(s.get("Resource")), s.get("Effect")) for s in docs[user]] != [
            (["sts:AssumeRole"], [names[("GetAtt", agent_role, "Arn")]], "Allow")]:
        found.append(f"{stack}: the agent user may do more than start an agent-role session")
    if not docs[user]:
        found.append(f"{stack}: the agent user's assume-role policy is missing")

    # The operator: only the bots' exact schedules, the two exact scheduler roles, its own logs.
    want_schedules = sorted(
        [f"arn:aws:scheduler:{REGION}:{account}:schedule/default/{n}" for n in expected["daily_schedules"]]
        + [f"arn:aws:scheduler:{REGION}:{account}:schedule/{INTRADAY_SCHEDULE_GROUP}/paperpilot-intraday-{n}"
           for n in INTRADAY_SCHEDULE_NAMES])
    want_roles = sorted(f"arn:aws:iam::{account}:role/{n}" for n in (expected["daily_role"], expected["intraday_role"]))
    log_arns = {f"<log group {lg}>" for lg in of.get("AWS::Logs::LogGroup", [])}
    for s in allows(docs[operator_role], OPERATOR_ALLOWED, "the operator role"):
        acts, res = set(_actions(s)), spelled(s.get("Resource"))
        if acts <= {"scheduler:GetSchedule", "scheduler:UpdateSchedule"}:
            if sorted(r or "" for r in res) != want_schedules:
                found.append(f"{stack}: the operator may change schedules other than the bots' twelve")
        elif acts == {"iam:PassRole"}:
            if sorted(r or "" for r in res) != want_roles or s.get("Condition") != {
                    "StringEquals": {"iam:PassedToService": "scheduler.amazonaws.com"}}:
                found.append(f"{stack}: the operator may pass roles other than the two scheduler roles to Scheduler")
        elif acts <= {"logs:CreateLogStream", "logs:PutLogEvents"}:
            if not res or not all(r is not None and any(r == a or r == f"{a}:*" for a in log_arns) for r in res):
                found.append(f"{stack}: the operator may write logs outside its own log group")
        else:
            found.append(f"{stack}: the operator has an unexpected permission: {sorted(acts)}")
    op_denied = {a for s in docs[operator_role] if s.get("Effect") == "Deny" and s.get("Resource") == "*"
                 and _actions(s) is not None and not s.get("Condition") for a in _actions(s)}
    for a in ("lambda:InvokeFunction", "lambda:UpdateFunctionCode", "iam:Attach*", "secretsmanager:*",
              "scheduler:DeleteSchedule", "scheduler:CreateSchedule"):
        if a not in op_denied:
            found.append(f"{stack}: the operator role no longer denies {a}")
    fp = P(fn)
    if fp.get("FunctionName") != OPERATOR_FUNCTION_NAME:
        found.append(f"{stack}: the operator function isn't {OPERATOR_FUNCTION_NAME}")
    if fp.get("ReservedConcurrentExecutions") not in (None, 1):
        found.append(f"{stack}: the operator may run more than one request at a time")
    if fp.get("Handler") != "handler.handler" or fp.get("Runtime") != "python3.13" \
            or not isinstance(fp.get("Timeout"), int) or not 0 < fp["Timeout"] <= 60:
        found.append(f"{stack}: the operator's handler, runtime or timeout isn't the reviewed one")
    code = fp.get("Code") or {}
    if set(code) != {"S3Bucket", "S3Key"} or not cdk_asset_bucket_ok(code.get("S3Bucket"), account, in_template=True) \
            or not isinstance(code.get("S3Key"), str) or not code["S3Key"].endswith(".zip"):
        found.append(f"{stack}: the operator's code doesn't come from this repository's CDK asset bucket")
    else:
        staged = (expected.get("operator_assets") or {}).get(code["S3Key"])
        if staged is None:
            found.append(f"{stack}: the operator's code isn't an asset this run built, so it can't be "
                         f"confirmed as the reviewed code")
        elif _source_files(staged) != _source_files(OPERATOR_SOURCE):
            found.append(f"{stack}: the operator's code differs from paperpilot/agent_operator in this commit")
    logs = (fp.get("LoggingConfig") or {})
    if set(logs) != {"LogGroup"} or _ref(logs.get("LogGroup")) not in of.get("AWS::Logs::LogGroup", []):
        found.append(f"{stack}: the operator doesn't log to its own log group")
    env_vars = ((fp.get("Environment") or {}).get("Variables") or {})
    if set(env_vars) != {"SCHEDULES", "MIN_INTERVAL_SECONDS", "SERIALIZED"}:
        found.append(f"{stack}: the operator has unexpected or missing settings")
    if env_vars.get("MIN_INTERVAL_SECONDS") != str(AGENT_PINNED["min_interval_seconds"]):
        found.append(f"{stack}: the operator's wait between changes isn't "
                     f"{AGENT_PINNED['min_interval_seconds']} seconds")
    want_groups = json.loads(json.dumps(AGENT_PINNED["groups"]))
    daily_group, intraday_group = want_groups
    daily_group.update(role_arn=f"arn:aws:iam::{account}:role/{expected['daily_role']}",
                       target_arn=f"{pre.format('lambda')}function:{expected['daily_function']}")
    if len(expected["daily_schedules"]) == len(daily_group["schedules"]):
        daily_group["schedules"] = [[n, m, e] for n, (_, m, e) in zip(expected["daily_schedules"], daily_group["schedules"])]
    intraday_group.update(role_arn=f"arn:aws:iam::{account}:role/{expected['intraday_role']}",
                          target_function_arn=f"{pre.format('lambda')}function:{INTRADAY_FUNCTION_NAME}")
    pinned = _render(env_vars.get("SCHEDULES"), account, names)
    try:
        pinned_groups = json.loads(pinned) if isinstance(pinned, str) else None
    except json.JSONDecodeError:
        pinned_groups = None
    if pinned_groups != want_groups:
        found.append(f"{stack}: the operator's schedule definitions (times, targets, roles, retries) "
                     f"aren't the reviewed ones in infra/agent-operator-schedules.json")
    serialized = env_vars.get("SERIALIZED")
    if serialized not in ("true", "false") or (serialized == "true") != (fp.get("ReservedConcurrentExecutions") == 1):
        found.append(f"{stack}: the operator says it runs one request at a time but isn't set up to")
    invoke_configs = of.get("AWS::Lambda::EventInvokeConfig", [])
    if len(invoke_configs) != 1:
        found.append(f"{stack}: expected exactly one operator no-retry setting, found {len(invoke_configs)}")
    for logical in invoke_configs:
        c = P(logical)
        if _ref(c.get("FunctionName")) != fn or c.get("MaximumRetryAttempts") != 0 or c.get("Qualifier") != "$LATEST":
            found.append(f"{stack}: an invoke setting isn't the operator's no-retry setting")

    # The budget budgets real money and the freeze stays armed.
    b = P(budget).get("Budget") or {}
    limit = (b.get("BudgetLimit") or {})
    if b.get("BudgetType") != "COST" or b.get("TimeUnit") != "MONTHLY" or limit.get("Unit") != "USD" \
            or not isinstance(limit.get("Amount"), (int, float)) or not 0 < limit["Amount"] <= 1000:
        found.append(f"{stack}: the budget isn't a monthly cost budget in US dollars of at most $1,000")
    elif limit["Amount"] != expected["monthly_limit"]:
        want = expected["monthly_limit"]
        want = f"{want:g}" if isinstance(want, float) else repr(want)
        found.append(f"{stack}: the budget is ${limit['Amount']:g}, not the ${want} "
                     f"the deploy asked for (AGENT_MONTHLY_LIMIT, $50 when unset)")
    if set(b) != {"BudgetLimit", "BudgetName", "BudgetType", "TimeUnit"} or set(limit) != {"Amount", "Unit"} \
            or b.get("BudgetName") != AGENT_BUDGET_NAME:
        found.append(f"{stack}: the budget has filters or settings that could leave spending out of it")
    notes = P(budget).get("NotificationsWithSubscribers") or []
    if not any(isinstance(n, dict) and (n.get("Notification") or {}) == {
            "ComparisonOperator": "GREATER_THAN", "NotificationType": "ACTUAL", "Threshold": 100,
            "ThresholdType": "PERCENTAGE"} for n in notes) or not all(
            isinstance(n, dict) and n.get("Subscribers") and all(
                isinstance(x, dict) and x.get("SubscriptionType") == "EMAIL" and x.get("Address") for x in n["Subscribers"])
            for n in notes):
        found.append(f"{stack}: the budget no longer emails when spending passes the limit")
    a = P(action)
    d = ((a.get("Definition") or {}).get("IamActionDefinition") or {})
    th = a.get("ActionThreshold") or {}
    if (a.get("ActionType") != "APPLY_IAM_POLICY" or a.get("ApprovalModel") != "AUTOMATIC"
            or a.get("NotificationType") != "ACTUAL" or th.get("Type") != "PERCENTAGE"
            or th.get("Value") != 100 or set(th) != {"Type", "Value"}
            or a.get("BudgetName") != b.get("BudgetName") or _ref(d.get("PolicyArn")) != freeze
            or [_ref(x) for x in _as_list(d.get("Roles") or [])] != [agent_role]
            or [_ref(x) for x in _as_list(d.get("Users") or [])] != [user] or set(d) - {"PolicyArn", "Roles", "Users"}
            or set(a.get("Definition") or {}) != {"IamActionDefinition"}
            or not a.get("Subscribers") or not all(isinstance(x, dict) and x.get("Type") == "EMAIL" and x.get("Address")
                                                    for x in a["Subscribers"])):
        found.append(f"{stack}: the budget action no longer freezes the agent role and user automatically")
    fpd = P(freeze)
    if fpd.get("ManagedPolicyName") != FREEZE_POLICY_NAME or fpd.get("Path", "/") != "/" or [
            (_actions(s), s.get("Effect"), s.get("Resource"), set(s) - {"Sid"})
            for s in _statements(fpd.get("PolicyDocument")) or []] != [(["*"], "Deny", "*", {"Effect", "Action", "Resource"})]:
        found.append(f"{stack}: the freeze policy isn't a single deny-everything statement")
    # The budget action's role must hold exactly its two attach statements and nothing else, no
    # deny included: anything less, or a deny, leaves the freeze configured but unable to attach.
    def canon(s: dict):
        cond = s.get("Condition") or {}
        return (s.get("Effect"), tuple(sorted(_actions(s) or [])), tuple(spelled(s.get("Resource"))),
                tuple(sorted(cond)), _ref((cond.get("ArnEquals") or {}).get("iam:PolicyARN")),
                tuple(sorted((cond.get("ArnEquals") or {}))), tuple(sorted(set(s) - {"Sid"})))
    keys = ("Action", "Condition", "Effect", "Resource")
    want_budget = sorted([
        ("Allow", ("iam:AttachRolePolicy", "iam:DetachRolePolicy"), (names[("GetAtt", agent_role, "Arn")],),
         ("ArnEquals",), freeze, ("iam:PolicyARN",), keys),
        ("Allow", ("iam:AttachUserPolicy", "iam:DetachUserPolicy"), (names[("GetAtt", user, "Arn")],),
         ("ArnEquals",), freeze, ("iam:PolicyARN",), keys)], key=repr)
    if sorted((canon(s) for s in docs[budget_role]), key=repr) != want_budget:
        found.append(f"{stack}: the budget action's role isn't exactly allowed to attach the freeze to the agent "
                     f"role and user (missing, extra or denied permissions)")
    for s in allows(docs[budget_role], {"iam:AttachRolePolicy", "iam:DetachRolePolicy", "iam:AttachUserPolicy",
                                        "iam:DetachUserPolicy"}, "the budget action's role"):
        target = {"iam:AttachRolePolicy": ("GetAtt", agent_role, "Arn"), "iam:DetachRolePolicy": ("GetAtt", agent_role, "Arn"),
                  "iam:AttachUserPolicy": ("GetAtt", user, "Arn"), "iam:DetachUserPolicy": ("GetAtt", user, "Arn")}
        want = {names[target[x]] for x in _actions(s)}
        cond = s.get("Condition") or {}
        if len(want) != 1 or spelled(s.get("Resource")) != list(want) \
                or _ref((cond.get("ArnEquals") or {}).get("iam:PolicyARN")) != freeze or set(cond) != {"ArnEquals"}:
            found.append(f"{stack}: the budget action's role may attach more than the freeze policy to the agent")
    return found


def main(argv: list[str]) -> int:
    args = argv[1:]
    if args and args[0] == "--change-set":
        rest = args[1:]
        previous_template_path = previous_stack_path = None
        if "--previous" in rest:
            i = rest.index("--previous")
            if i + 2 >= len(rest):
                return 2
            previous_template_path, previous_stack_path = rest[i + 1:i + 3]
            rest = rest[:i] + rest[i + 3:]
        agent_assets = None
        if "--assets" in rest:
            i = rest.index("--assets")
            if i + 1 >= len(rest):
                return 2
            agent_assets = rest[i + 1]
            rest = rest[:i] + rest[i + 2:]
        account = None
        if "--account" in rest:
            i = rest.index("--account")
            account = rest[i + 1] if i + 1 < len(rest) else ""
            rest = rest[:i] + rest[i + 2:]
        if len(rest) != 3 or not account or not re.fullmatch(r"\d{12}", account):
            print("usage: ci_deploy_guard.py --change-set STACK CHANGE_SET_JSON TEMPLATE_JSON "
                  "--account ACCOUNT_ID [--assets ASSETS_MANIFEST]", file=sys.stderr)
            return 2
        stack, cs_path, tpl_path = rest
        try:
            change_set = json.loads(Path(cs_path).read_text(encoding="utf-8"))
            template = json.loads(Path(tpl_path).read_text(encoding="utf-8"))
            # GetTemplate TemplateBody is a string; AWS CLI --output json may
            # serialize that string before we read it. Unwrap JSON at most once.
            if isinstance(template, str):
                template = json.loads(template)
            previous_template = previous_stack = None
            if previous_template_path is not None:
                previous_template = json.loads(Path(previous_template_path).read_text(encoding="utf-8"))
                if isinstance(previous_template, str):
                    previous_template = json.loads(previous_template)
                previous_stack = json.loads(Path(previous_stack_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"Automatic deploy stopped: can't read the change set or its template ({exc}).")
            return 1
        tables = (os.environ.get("DASHBOARD_DAILY_TABLE", ""), os.environ.get("DASHBOARD_INTRADAY_TABLE", ""))
        expected = agent_expected_from_env(os.environ)
        if expected is not None and agent_assets is not None:
            try:
                expected["operator_assets"] = agent_assets_from_manifest(agent_assets, account)
            except (OSError, ValueError, AttributeError, json.JSONDecodeError) as exc:
                print(f"Automatic deploy stopped: can't read the assets manifest ({exc}).")
                return 1
        found = change_set_problems(stack, change_set, template, account, previous_template, previous_stack,
                                    tables if all(tables) else None, expected)
        if found:
            _safe_change_details(change_set)
        what = "change set"
    else:
        account = None
        if len(args) == 4 and args[2] == "--account" and re.fullmatch(r"\d{12}", args[3]):
            account = args[3]
            args = args[:2]
        if len(args) != 2:
            print("usage: ci_deploy_guard.py STACK DIFF_FILE [--account ACCOUNT_ID]", file=sys.stderr)
            return 2
        stack, path = args
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(f"Automatic deploy stopped: can't read the diff ({exc}).")
            return 1
        found = problems(stack, text, account)
        what = "diff"
    if found:
        print("Automatic deploy stopped. These changes need a reviewed deploy by hand:")
        for p in found:
            print(f"  - {p}")
        return 1
    print(f"{stack}: the {what} has only allowlisted changes; safe to deploy automatically")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
