"""The auto-deploy guard's rules for PaperPilotAgentAccess (the local agent's fenced access).

The fixture is the stack synthesized by infra/lib/agent-access-stack.ts with the test names
below; infra/test/agent-access-guard.test.ts checks that the live synth still passes too.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import ci_deploy_guard as g  # noqa: E402

ACCOUNT = "123456789012"
STACK = "PaperPilotAgentAccess"
TEMPLATE = json.loads((ROOT / "tests" / "fixtures" / "agent_access" / "template.json").read_text())
ENV = {"AGENT_DAILY_FUNCTION": "PaperPilot-WeeklyPaperTrade-TEST",
       "AGENT_DAILY_SCHEDULES": "PaperPilot-AfterClose-TEST,PaperPilot-PreOpenRetry-TEST,PaperPilot-PreOpenCheck-TEST",
       "AGENT_DAILY_SCHEDULER_ROLE": "PaperPilot-SchedulerRole-TEST",
       "AGENT_INTRADAY_SCHEDULER_ROLE": "PaperPilotIntradaySchedules-SchedulerRole-TEST",
       "DASHBOARD_DAILY_TABLE": "PaperPilot-AuditTable-TEST",
       "DASHBOARD_INTRADAY_TABLE": "PaperPilotIntradayWorker-StateTable-TEST"}
EXPECTED = g.agent_expected_from_env(ENV)


def change_set(tpl, action="Add", replacement="False"):
    return {"StackName": STACK,
            "ChangeSetId": f"arn:aws:cloudformation:us-west-2:{ACCOUNT}:changeSet/paperpilot-ci-1-1/"
                           "11111111-2222-3333-4444-555555555555",
            "StackId": f"arn:aws:cloudformation:us-west-2:{ACCOUNT}:stack/{STACK}/66666666-7777-8888-9999-000000000000",
            "Status": "CREATE_COMPLETE", "ExecutionStatus": "AVAILABLE",
            "Changes": [{"Type": "Resource", "ResourceChange": {
                "Action": action, "LogicalResourceId": k, "ResourceType": r["Type"], "Replacement": replacement,
                "Scope": [], "Details": []}} for k, r in tpl["Resources"].items()]}


def check(tpl=None, expected=EXPECTED, **cs):
    tpl = TEMPLATE if tpl is None else tpl
    return g.change_set_problems(STACK, change_set(tpl, **cs), tpl, ACCOUNT, agent_expected=expected)


def of(tpl, rtype):
    return [(k, r) for k, r in tpl["Resources"].items() if r["Type"] == rtype]


def agent_role(tpl):
    return next(r for _, r in of(tpl, "AWS::IAM::Role") if r["Properties"].get("RoleName") == "PaperPilotLocalAgent")


def operator_role(tpl):
    fn = of(tpl, "AWS::Lambda::Function")[0][1]
    return tpl["Resources"][fn["Properties"]["Role"]["Fn::GetAtt"][0]]


def budget_role(tpl):
    action = of(tpl, "AWS::Budgets::BudgetsAction")[0][1]
    return tpl["Resources"][action["Properties"]["ExecutionRoleArn"]["Fn::GetAtt"][0]]


def statements(role):
    return [s for p in role["Properties"]["Policies"] for s in p["PolicyDocument"]["Statement"]]


def by_sid(role, sid):
    return next(s for s in statements(role) if s.get("Sid") == sid)


def blocked(change, why):
    tpl = copy.deepcopy(TEMPLATE)
    change(tpl)
    found = check(tpl)
    assert any(why in f for f in found), found


def test_the_synthesized_stack_is_safe_to_create():
    assert check() == []


def test_in_place_updates_are_allowed():
    assert check(action="Modify") == []


@pytest.mark.parametrize("action,replacement", [("Remove", "False"), ("Modify", "True"), ("Modify", "Conditional")])
def test_removing_or_replacing_anything_is_blocked(action, replacement):
    assert any("reviewed deploy" in f or "may replace" in f for f in check(action=action, replacement=replacement))


def test_the_deploy_must_say_what_the_agent_is_for():
    assert any("didn't say which bot function" in f for f in check(expected=None))
    other = g.agent_expected_from_env({**ENV, "AGENT_DAILY_SCHEDULES": "Other-A,Other-B,Other-C"})
    assert any("schedules other than the bots' twelve" in f for f in check(expected=other))
    role = g.agent_expected_from_env({**ENV, "AGENT_INTRADAY_SCHEDULER_ROLE": "SomeOtherRole"})
    assert any("pass roles other than the two scheduler roles" in f for f in check(expected=role))
    assert g.agent_expected_from_env({**ENV, "AGENT_DAILY_FUNCTION": ""}) is None


def test_an_access_key_or_login_is_blocked():
    blocked(lambda t: t["Resources"].__setitem__("Key", {"Type": "AWS::IAM::AccessKey",
                                                         "Properties": {"UserName": "paperpilot-local-agent"}}),
            "never has: AWS::IAM::AccessKey")
    blocked(lambda t: of(t, "AWS::IAM::User")[0][1]["Properties"].__setitem__("LoginProfile", {"Password": "x"}),
            "LoginProfile")


def test_widening_the_agent_is_blocked():
    blocked(lambda t: statements(agent_role(t)) and agent_role(t)["Properties"]["Policies"][0]["PolicyDocument"]
            ["Statement"].append({"Effect": "Allow", "Action": "iam:CreateAccessKey", "Resource": "*"}),
            "may not allow iam:CreateAccessKey")
    blocked(lambda t: agent_role(t)["Properties"]["Policies"][0]["PolicyDocument"]["Statement"].append(
        {"Effect": "Allow", "Action": "*", "Resource": "*"}), "may not allow *")
    blocked(lambda t: agent_role(t)["Properties"]["Policies"][0]["PolicyDocument"]["Statement"].append(
        {"Effect": "Allow", "NotAction": "iam:*", "Resource": "*"}), "NotAction")

    def drop_detach(t):
        deny = by_sid(agent_role(t), "DenyOutright")
        deny["Action"] = [a for a in deny["Action"] if a != "iam:Detach*"]
    blocked(drop_detach, "no longer denies iam:Detach*")
    blocked(lambda t: by_sid(agent_role(t), "InvokeOperator").__setitem__("Resource", "*"),
            "invoke something other than the operator")

    def drop_invoke_deny(t):
        for p in agent_role(t)["Properties"]["Policies"]:
            p["PolicyDocument"]["Statement"] = [s for s in p["PolicyDocument"]["Statement"]
                                                if s.get("Sid") != "DenyInvokeExceptOperator"]
    blocked(drop_invoke_deny, "invoking anything but the operator")

    def drop_kill_switch_deny(t):
        for p in agent_role(t)["Properties"]["Policies"]:
            p["PolicyDocument"]["Statement"] = [s for s in p["PolicyDocument"]["Statement"]
                                                if s.get("Sid") != "DenyKillSwitchWrites"]
    blocked(drop_kill_switch_deny, "writes to both kill switches")
    blocked(lambda t: agent_role(t)["Properties"].__setitem__("ManagedPolicyArns",
                                                              ["arn:aws:iam::aws:policy/AdministratorAccess"]),
            "ManagedPolicyArns")
    blocked(lambda t: agent_role(t)["Properties"].__setitem__("MaxSessionDuration", 43200), "longer than an hour")


def test_extra_policy_or_principal_is_blocked():
    def extra_policy(t):
        role_id = next(k for k, r in of(t, "AWS::IAM::Role") if r["Properties"].get("RoleName") == "PaperPilotLocalAgent")
        t["Resources"]["Extra"] = {"Type": "AWS::IAM::Policy", "Properties": {
            "PolicyName": "x", "Roles": [{"Ref": role_id}],
            "PolicyDocument": {"Statement": [{"Effect": "Allow", "Action": "secretsmanager:GetSecretValue", "Resource": "*"}]}}}
    blocked(extra_policy, "may not allow secretsmanager:GetSecretValue")
    blocked(lambda t: agent_role(t)["Properties"]["AssumeRolePolicyDocument"]["Statement"].append(
        {"Action": "sts:AssumeRole", "Effect": "Allow", "Principal": {"AWS": "arn:aws:iam::999999999999:root"}}),
        "trusted by something other than its one principal")
    blocked(lambda t: operator_role(t)["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]
            .__setitem__("Principal", {"Service": "ec2.amazonaws.com"}), "trusted by something other")
    blocked(lambda t: budget_role(t)["Properties"]["AssumeRolePolicyDocument"]["Statement"][0].pop("Condition"),
            "AWS Budgets in this account")


def test_widening_the_operator_is_blocked():
    blocked(lambda t: by_sid(operator_role(t), "BotSchedules").__setitem__("Resource", "*"),
            "schedules other than the bots' twelve")
    blocked(lambda t: by_sid(operator_role(t), "PassSchedulerRoles").pop("Condition"), "pass roles other than")
    blocked(lambda t: operator_role(t)["Properties"]["Policies"][0]["PolicyDocument"]["Statement"].append(
        {"Effect": "Allow", "Action": "lambda:InvokeFunction", "Resource": "*"}),
        "operator role may not allow lambda:InvokeFunction")

    def drop_operator_deny(t):
        deny = by_sid(operator_role(t), "DenyOutright")
        deny["Action"] = [a for a in deny["Action"] if a != "lambda:InvokeFunction"]
    blocked(drop_operator_deny, "operator role no longer denies lambda:InvokeFunction")
    blocked(lambda t: of(t, "AWS::Lambda::Function")[0][1]["Properties"].__setitem__("ReservedConcurrentExecutions", 5),
            "more than one request at a time")
    blocked(lambda t: of(t, "AWS::Lambda::Function")[0][1]["Properties"]["Environment"]["Variables"]
            .__setitem__("SERIALIZED", "false"), "isn't set up to")
    blocked(lambda t: of(t, "AWS::Lambda::Function")[0][1]["Properties"]["Environment"]["Variables"]
            .__setitem__("EXTRA", "1"), "unexpected settings")
    blocked(lambda t: of(t, "AWS::Lambda::Function")[0][1]["Properties"].__setitem__("FunctionName", "other"),
            "isn't paperpilot-agent-operator")


def test_disarming_the_freeze_is_blocked():
    def action(t):
        return of(t, "AWS::Budgets::BudgetsAction")[0][1]["Properties"]
    blocked(lambda t: action(t).__setitem__("ApprovalModel", "MANUAL"), "no longer freezes")
    blocked(lambda t: action(t)["Definition"]["IamActionDefinition"].__setitem__("Roles", []), "no longer freezes")
    blocked(lambda t: action(t)["Definition"]["IamActionDefinition"].pop("Users"), "no longer freezes")
    blocked(lambda t: action(t)["ActionThreshold"].__setitem__("Value", 500), "no longer freezes")
    blocked(lambda t: of(t, "AWS::IAM::ManagedPolicy")[0][1]["Properties"]["PolicyDocument"]["Statement"][0]
            .__setitem__("Effect", "Allow"), "single deny-everything statement")
    blocked(lambda t: of(t, "AWS::Budgets::Budget")[0][1]["Properties"]["Budget"]["BudgetLimit"]
            .__setitem__("Amount", 5000), "at most $1,000")
    blocked(lambda t: t["Resources"].pop(of(t, "AWS::Budgets::BudgetsAction")[0][0]),
            "exactly one AWS::Budgets::BudgetsAction")


def test_the_budget_role_can_attach_only_the_freeze():
    def no_condition(t):
        for s in statements(budget_role(t)):
            s.pop("Condition", None)
    blocked(no_condition, "may attach more than the freeze policy")

    def other_target(t):
        statements(budget_role(t))[0]["Resource"] = "*"
    blocked(other_target, "may attach more than the freeze policy")


def test_diff_text_rules():
    sections = {"Resources": ["[+] AWS::IAM::Role PaperPilotAgentAccess/AgentRole AgentRoleF4A42D6B",
                              "[+] AWS::Budgets::BudgetsAction PaperPilotAgentAccess/FreezeAgentAction FreezeAgentAction"],
                "Outputs": ['[+] Output AgentRoleArn AgentRoleArn: {"Value":{"Fn::GetAtt":["AgentRoleF4A42D6B","Arn"]}}']}
    assert g._agent_diff_problems(STACK, sections) == []
    assert g._agent_diff_problems(STACK, {"Resources": [
        "[-] AWS::Budgets::BudgetsAction PaperPilotAgentAccess/FreezeAgentAction FreezeAgentAction destroy"]})
    assert g._agent_diff_problems(STACK, {"Resources": ["[+] AWS::IAM::AccessKey PaperPilotAgentAccess/Key Key1234"]})
    assert g._agent_diff_problems(STACK, {"Resources": [
        "[+] AWS::SSM::Parameter PaperPilotAgentAccess/KillSwitch KillSwitch1"]})
    assert g._agent_diff_problems(STACK, {"Outputs": ["[+] Output SecretKey SecretKey: {\"Value\":\"x\"}"]})
