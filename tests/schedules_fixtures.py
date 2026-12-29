"""Hand-built inputs for the schedules guard, in the shape CDK and the AWS CLI return.

The templates follow infra/lib/intraday-schedules-stack.ts: `previous_template()` is the
stack as it was first deployed by hand (every State fixed at DISABLED, the invoke
permission on the one pinned version); `template()` is the stack from this change (each
State a parameter, the invoke permission on the worker's published versions).
"""
from __future__ import annotations

import copy
import json

ACCOUNT = "123456789012"
REGION = "us-west-2"
STACK = "PaperPilotIntradaySchedules"
STACK_ID = f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:stack/{STACK}/11111111-2222-3333-4444-555555555555"
CS_ID = (f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:changeSet/paperpilot-ci-schedules-1-1/"
         "66666666-7777-8888-9999-000000000000")
WORKER = "paperpilot-intraday-paper"
GROUP = "paperpilot-intraday-paper"
IDS = ["Scan", "MonitorOpen", "MonitorMidday", "MonitorLate", "EarlyExit", "RegularExit",
       "EarlyFlatCheck", "RegularFlatCheck", "MissedScanCheck"]
TIMES = ["45 9", "46-59 9", "* 10-14", "0-54 15", "55 12", "55 15", "10 13", "10 16", "0 10"]
MODES = ["scan", "monitor", "monitor", "monitor", "exit", "exit", "flat_check", "flat_check", "missed_scan"]
NAMES = ["paperpilot-intraday-scan", "paperpilot-intraday-monitor-open", "paperpilot-intraday-monitor-midday",
         "paperpilot-intraday-monitor-late", "paperpilot-intraday-early-exit", "paperpilot-intraday-regular-exit",
         "paperpilot-intraday-early-flat-check", "paperpilot-intraday-regular-flat-check",
         "paperpilot-intraday-missed-scan-check"]
POLICY = "ScheduleDelivery5E2D3C55"
ROLE = "SchedulerRoleF2E0A2D4"
QUEUE = "DeliveryFailures0F5A3D71"
ARN_HEAD = ["arn:", {"Ref": "AWS::Partition"}, ":lambda:", {"Ref": "AWS::Region"}, ":",
            {"Ref": "AWS::AccountId"}, ":function:", {"Ref": "PaperWorkerName"}]
PINNED = {"Fn::Join": ["", [*ARN_HEAD, ":", {"Ref": "PaperWorkerVersion"}]]}
VERSIONS = {"Fn::Join": ["", [*ARN_HEAD, ":*"]]}


def _base_parameters() -> dict:
    return {
        "PaperWorkerName": {"Type": "String", "AllowedPattern": "paperpilot-intraday-paper(?:-[a-zA-Z0-9_-]{1,35})?",
                            "Description": "Dedicated PP-5 Alpaca Paper Lambda function name."},
        "PaperWorkerVersion": {"Type": "String", "AllowedPattern": "[1-9][0-9]*",
                               "Description": "Explicit published version of the reviewed PP-5 worker."},
        "AlertEmail": {"Type": "String", "AllowedPattern": "[^@\\s]+@[^@\\s]+\\.[^@\\s]+",
                       "Description": "Address to confirm for schedule delivery alerts."},
        "BootstrapVersion": {"Type": "AWS::SSM::Parameter::Value<String>",
                             "Default": "/cdk-bootstrap/hnb659fds/version"},
    }


def _schedule(i: int, state: object) -> dict:
    return {
        "Type": "AWS::Scheduler::Schedule",
        "Properties": {
            "FlexibleTimeWindow": {"Mode": "OFF"},
            "GroupName": {"Ref": "ScheduleGroup"},
            "Description": f"PaperPilot Alpaca Paper {MODES[i]}; the worker guards session and timing",
            "Name": NAMES[i],
            "ScheduleExpression": f"cron({TIMES[i]} ? * MON-FRI *)",
            "ScheduleExpressionTimezone": "America/New_York",
            "State": state,
            "Target": {
                "Arn": PINNED,
                "DeadLetterConfig": {"Arn": {"Fn::GetAtt": [QUEUE, "Arn"]}},
                "Input": json.dumps({"workflow": "paperpilot-intraday-paper-v1", "mode": MODES[i],
                                     "scheduled_at": "<aws.scheduler.scheduled-time>"}, separators=(",", ":")),
                "RetryPolicy": {"MaximumEventAgeInSeconds": 60, "MaximumRetryAttempts": 0},
                "RoleArn": {"Fn::GetAtt": [ROLE, "Arn"]},
            },
        },
        "DependsOn": [POLICY],
        "Metadata": {"aws:cdk:path": f"{STACK}/{IDS[i]}"},
    }


def previous_template() -> dict:
    resources = {
        "ScheduleGroup": {"Type": "AWS::Scheduler::ScheduleGroup", "Properties": {"Name": GROUP}},
        ROLE: {"Type": "AWS::IAM::Role", "Properties": {"AssumeRolePolicyDocument": {"Statement": [{
            "Action": "sts:AssumeRole", "Effect": "Allow", "Principal": {"Service": "scheduler.amazonaws.com"},
            "Condition": {"StringEquals": {"aws:SourceAccount": {"Ref": "AWS::AccountId"}},
                          "ArnEquals": {"aws:SourceArn": {"Fn::GetAtt": ["ScheduleGroup", "Arn"]}}}}],
            "Version": "2012-10-17"}}},
        QUEUE: {"Type": "AWS::SQS::Queue", "Properties": {"MessageRetentionPeriod": 1209600,
                                                          "SqsManagedSseEnabled": True},
                "UpdateReplacePolicy": "Retain", "DeletionPolicy": "Retain"},
        POLICY: {"Type": "AWS::IAM::Policy", "Properties": {
            "PolicyDocument": {"Statement": [
                {"Action": "lambda:InvokeFunction", "Effect": "Allow", "Resource": PINNED},
                {"Action": "sqs:SendMessage", "Effect": "Allow", "Resource": {"Fn::GetAtt": [QUEUE, "Arn"]}},
            ], "Version": "2012-10-17"},
            "PolicyName": "ScheduleDelivery5E2D3C55", "Roles": [{"Ref": ROLE}]}},
        "CDKMetadata": {"Type": "AWS::CDK::Metadata", "Properties": {"Analytics": "v2:deflate64:OLD"}},
    }
    for i in range(9):
        resources[IDS[i]] = _schedule(i, "DISABLED")
    return {
        "Parameters": _base_parameters(),
        "Resources": resources,
        "Outputs": {"IntradayScheduleGroup": {"Value": {"Ref": "ScheduleGroup"}}},
        "Rules": {"CheckBootstrapVersion": {"Assertions": [{"Assert": {"Fn::Not": [{"Fn::Contains": [
            ["1", "2", "3", "4", "5"], {"Ref": "BootstrapVersion"}]}]}, "AssertDescription": "old"}]}},
    }


def template() -> dict:
    t = previous_template()
    for i, sid in enumerate(IDS):
        t["Parameters"][f"{sid}State"] = {
            "Type": "String", "Default": "DISABLED", "AllowedValues": ["ENABLED", "DISABLED"],
            "Description": f"State of {NAMES[i]}. Automatic deploys pass its current state back unchanged."}
        t["Resources"][sid]["Properties"]["State"] = {"Ref": f"{sid}State"}
    t["Resources"][POLICY]["Properties"]["PolicyDocument"]["Statement"][0]["Resource"] = copy.deepcopy(VERSIONS)
    t["Resources"]["CDKMetadata"]["Properties"]["Analytics"] = "v2:deflate64:NEW"
    return t


def states(enabled=("paperpilot-intraday-scan",)) -> dict:
    return {n: ("ENABLED" if n in enabled else "DISABLED") for n in NAMES}


def stack_parameters(version="3", name=WORKER, email="alerts@example.com", with_states=None) -> list[dict]:
    items = [{"ParameterKey": "PaperWorkerName", "ParameterValue": name},
             {"ParameterKey": "PaperWorkerVersion", "ParameterValue": version},
             {"ParameterKey": "AlertEmail", "ParameterValue": email},
             {"ParameterKey": "BootstrapVersion", "ParameterValue": "/cdk-bootstrap/hnb659fds/version",
              "ResolvedValue": "30"}]
    for i, sid in enumerate(IDS):
        if with_states is not None:
            items.append({"ParameterKey": f"{sid}State", "ParameterValue": with_states[NAMES[i]]})
    return items


def schedules_stack(version="3", status="UPDATE_COMPLETE", **kw) -> dict:
    return {"StackName": STACK, "StackId": STACK_ID, "StackStatus": status,
            "Parameters": stack_parameters(version, **kw)}


def worker_stack(version="5", name=WORKER, status="UPDATE_COMPLETE") -> dict:
    return {"StackName": "PaperPilotIntradayWorker", "StackStatus": status,
            "StackId": f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:stack/PaperPilotIntradayWorker/"
                       "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "Outputs": [{"OutputKey": "PaperWorkerName", "OutputValue": name},
                        {"OutputKey": "PaperWorkerVersion", "OutputValue": version},
                        {"OutputKey": "KillSwitchParameter", "OutputValue": "/paperpilot/intraday/kill-switch"}]}


def worker_version(version="5", name=WORKER) -> dict:
    return {"FunctionName": name, "Version": version,
            "FunctionArn": f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:{name}:{version}"}


LIVE_ROLE = f"arn:aws:iam::{ACCOUNT}:role/{STACK}-SchedulerRoleF2E0A2D4-AbCdEf123456"
LIVE_QUEUE = f"arn:aws:sqs:{REGION}:{ACCOUNT}:{STACK}-DeliveryFailures0F5A3D71-XyZ987654321"


def live(state_map: dict, version="3", name=WORKER) -> dict:
    """`aws scheduler get-schedule --output json` for each schedule, as the stack defines it."""
    out = {}
    for i, n in enumerate(NAMES):
        out[n] = {
            "ActionAfterCompletion": "NONE",
            "Arn": f"arn:aws:scheduler:{REGION}:{ACCOUNT}:schedule/{GROUP}/{n}",
            "CreationDate": "2026-12-20T10:00:00-08:00",
            "Description": f"PaperPilot Alpaca Paper {MODES[i]}; the worker guards session and timing",
            "FlexibleTimeWindow": {"Mode": "OFF"},
            "GroupName": GROUP,
            "LastModificationDate": "2026-12-28T10:00:00-08:00",
            "Name": n,
            "ScheduleExpression": f"cron({TIMES[i]} ? * MON-FRI *)",
            "ScheduleExpressionTimezone": "America/New_York",
            "State": state_map[n],
            "Target": {
                "Arn": f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:{name}:{version}",
                "DeadLetterConfig": {"Arn": LIVE_QUEUE},
                "Input": json.dumps({"workflow": "paperpilot-intraday-paper-v1", "mode": MODES[i],
                                     "scheduled_at": "<aws.scheduler.scheduled-time>"}, separators=(",", ":")),
                "RetryPolicy": {"MaximumEventAgeInSeconds": 60, "MaximumRetryAttempts": 0},
                "RoleArn": LIVE_ROLE,
            },
        }
    return out


def settings(state_map: dict) -> dict:
    """The plan's snapshot of every schedule's settings (no state, no target version)."""
    snap = {}
    for n, s in live(state_map).items():
        s = {k: v for k, v in s.items() if k not in ("Arn", "CreationDate", "LastModificationDate", "State")}
        s["Target"] = {k: v for k, v in s["Target"].items() if k != "Arn"}
        snap[n] = s
    return snap


def change_set(state_map: dict, version="5", first=True, **kw) -> dict:
    changes = []
    for sid in IDS:
        changes.append({"Type": "Resource", "ResourceChange": {
            "Action": "Modify", "LogicalResourceId": sid, "ResourceType": "AWS::Scheduler::Schedule",
            "Replacement": "False", "Scope": ["Properties"], "Details": [
                {"Target": {"Attribute": "Properties", "Name": "Target", "RequiresRecreation": "Never"},
                 "Evaluation": "Static", "ChangeSource": "ParameterReference", "CausingEntity": "PaperWorkerVersion"},
                {"Target": {"Attribute": "Properties", "Name": "State", "RequiresRecreation": "Never"},
                 "Evaluation": "Static", "ChangeSource": "DirectModification"},
            ]}})
    if first:
        changes.append({"Type": "Resource", "ResourceChange": {
            "Action": "Modify", "LogicalResourceId": POLICY, "ResourceType": "AWS::IAM::Policy",
            "Replacement": "False", "Scope": ["Properties"], "Details": [
                {"Target": {"Attribute": "Properties", "Name": "PolicyDocument", "RequiresRecreation": "Never"},
                 "Evaluation": "Static", "ChangeSource": "DirectModification"}]}})
        changes.append({"Type": "Resource", "ResourceChange": {
            "Action": "Modify", "LogicalResourceId": "CDKMetadata", "ResourceType": "AWS::CDK::Metadata",
            "Replacement": "Conditional", "Scope": ["Properties"], "Details": [
                {"Target": {"Attribute": "Properties", "Name": "Analytics", "RequiresRecreation": "Conditionally"},
                 "Evaluation": "Static", "ChangeSource": "DirectModification"}]}})
    return {"StackName": STACK, "StackId": STACK_ID, "ChangeSetId": CS_ID, "Status": "CREATE_COMPLETE",
            "ExecutionStatus": "AVAILABLE", "IncludeNestedStacks": True, "Changes": changes,
            "Parameters": stack_parameters(version, with_states=state_map, **kw)}


def expected(state_map: dict, version="5", previous="3") -> dict:
    return {"account": ACCOUNT, "worker_name": WORKER, "worker_version": version,
            "previous_version": previous, "states": dict(state_map), "settings": settings(state_map)}
