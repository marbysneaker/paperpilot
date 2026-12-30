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
ASSETS = {"asset.zip": g.OPERATOR_SOURCE}  # the fixture's S3Key, staged from this commit's operator


def expected_for(env):
    return {**g.agent_expected_from_env(env), "operator_assets": ASSETS}


EXPECTED = expected_for(ENV)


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
            .__setitem__("EXTRA", "1"), "unexpected or missing settings")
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


# The cases from Dot's review of PR 35: each loosens the fence or the freeze while the rest stays valid.
def fn_props(t):
    return of(t, "AWS::Lambda::Function")[0][1]["Properties"]


def budget_props(t):
    return of(t, "AWS::Budgets::Budget")[0][1]["Properties"]


@pytest.mark.parametrize("sid", ["ReadBotTables", "ReadKillSwitches", "ReadBots", "ReadStacks", "ReadSchedules", "ReadLogs"])
def test_agent_reads_on_any_resource_are_blocked(sid):
    blocked(lambda t: by_sid(agent_role(t), sid).__setitem__("Resource", "*"), "beyond the bots' own resources")


def test_agent_reads_on_another_table_or_parameter_are_blocked():
    other = "arn:aws:dynamodb:us-west-2:123456789012:table/SomeoneElsesTable"
    blocked(lambda t: by_sid(agent_role(t), "ReadBotTables").__setitem__("Resource", [other]),
            "beyond the bots' own resources")
    blocked(lambda t: by_sid(agent_role(t), "ListOnly")["Action"].append("dynamodb:Scan"),
            "dynamodb:Scan on *")


def test_a_conditional_freeze_is_blocked():
    def condition_on_deny(t):
        of(t, "AWS::IAM::ManagedPolicy")[0][1]["Properties"]["PolicyDocument"]["Statement"][0]["Condition"] = {
            "Bool": {"aws:ViaAWSService": "true"}}
    blocked(condition_on_deny, "isn't a single deny-everything statement")


def test_a_freeze_left_out_by_a_condition_is_blocked():
    def skip_action(t):
        t["Conditions"] = {"Never": {"Fn::Equals": ["a", "b"]}}
        of(t, "AWS::Budgets::BudgetsAction")[0][1]["Condition"] = "Never"
    tpl = copy.deepcopy(TEMPLATE)
    skip_action(tpl)
    cs = change_set(tpl)
    cs["Changes"] = [c for c in cs["Changes"] if c["ResourceChange"]["ResourceType"] != "AWS::Budgets::BudgetsAction"]
    found = g.change_set_problems(STACK, cs, tpl, ACCOUNT, agent_expected=EXPECTED)
    assert any("template has conditions" in f for f in found), found
    assert any("created only on a condition" in f for f in found), found
    assert any("leaves out FreezeAgentAction" in f for f in found), found


def test_a_create_that_leaves_out_a_resource_is_blocked():
    cs = change_set(TEMPLATE)
    cs["Changes"] = [c for c in cs["Changes"] if c["ResourceChange"]["ResourceType"] != "AWS::Budgets::Budget"]
    found = g.change_set_problems(STACK, cs, TEMPLATE, ACCOUNT, agent_expected=EXPECTED)
    assert any("creating the stack leaves out MonthlyBudget" in f for f in found), found


def test_the_budget_must_be_the_one_asked_for():
    blocked(lambda t: budget_props(t)["Budget"]["BudgetLimit"].__setitem__("Amount", 1000), "not the $50 ")
    raised = copy.deepcopy(TEMPLATE)
    budget_props(raised)["Budget"]["BudgetLimit"]["Amount"] = 75
    assert check(raised, expected=expected_for({**ENV, "AGENT_MONTHLY_LIMIT": "75"})) == []
    assert any("not the $50 " in f for f in check(raised))


def test_a_budget_that_leaves_spending_out_is_blocked():
    blocked(lambda t: budget_props(t)["Budget"].__setitem__(
        "CostFilters", {"Service": ["Amazon Simple Storage Service"]}), "could leave spending out")
    blocked(lambda t: budget_props(t)["Budget"].__setitem__("CostTypes", {"IncludeTax": False}), "could leave spending out")
    blocked(lambda t: budget_props(t).__setitem__("NotificationsWithSubscribers", []), "no longer emails")


def test_the_freeze_fires_at_the_limit():
    blocked(lambda t: of(t, "AWS::Budgets::BudgetsAction")[0][1]["Properties"]["ActionThreshold"].__setitem__("Value", 99),
            "no longer freezes")
    blocked(lambda t: of(t, "AWS::Budgets::BudgetsAction")[0][1]["Properties"].__setitem__("Subscribers", []),
            "no longer freezes")


def test_the_operator_settings_are_pinned():
    env = lambda t: fn_props(t)["Environment"]["Variables"]  # noqa: E731
    blocked(lambda t: env(t).__setitem__("MIN_INTERVAL_SECONDS", "0"), "wait between changes isn't 600 seconds")
    blocked(lambda t: env(t).pop("MIN_INTERVAL_SECONDS"), "wait between changes isn't 600 seconds")

    def edit_schedules(t, old, new):
        parts = env(t)["SCHEDULES"]["Fn::Join"][1]
        hits = [i for i, p in enumerate(parts) if isinstance(p, str) and old in p]
        assert hits, old
        parts[hits[0]] = parts[hits[0]].replace(old, new, 1)
    for old, new in [("cron(15 17 ? * MON-FRI *)", "cron(* * ? * * *)"), ('"MaximumRetryAttempts":0', '"MaximumRetryAttempts":9'),
                     ('"Mode":"OFF"', '"Mode":"FLEXIBLE"'), ('"trade"', '"scan"'),
                     ("paperpilot-intraday-paper-v1", "x"), ('"dead_letter":true', '"dead_letter":false')]:
        tpl = copy.deepcopy(TEMPLATE)
        edit_schedules(tpl, old, new)
        assert any("aren't the reviewed ones" in f for f in check(tpl)), old
    blocked(lambda t: fn_props(t).__setitem__("Handler", "evil.handler"), "handler, runtime or timeout")
    blocked(lambda t: fn_props(t)["Code"].__setitem__("S3Bucket", "someone-elses-bucket"), "CDK asset bucket")
    blocked(lambda t: fn_props(t)["Code"].__setitem__("ZipFile", "print(1)"), "CDK asset bucket")
    blocked(lambda t: of(t, "AWS::Lambda::EventInvokeConfig")[0][1]["Properties"].__setitem__("Qualifier", "1"),
            "no-retry setting")

    def drop_invoke_config(t):
        del t["Resources"][of(t, "AWS::Lambda::EventInvokeConfig")[0][0]]
    blocked(drop_invoke_config, "exactly one operator no-retry setting")


def test_pinned_schedules_need_the_daily_names_from_the_deploy():
    other = expected_for({**ENV, "AGENT_DAILY_SCHEDULES": "A,B,C"})
    assert any("aren't the reviewed ones" in f for f in check(expected=other))


def test_the_budget_role_must_be_able_to_attach_the_freeze():
    blocked(lambda t: budget_role(t)["Properties"].__setitem__("Policies", []), "isn't exactly allowed to attach")
    blocked(lambda t: budget_role(t)["Properties"]["Policies"][0]["PolicyDocument"]["Statement"].pop(),
            "isn't exactly allowed to attach")
    blocked(lambda t: budget_role(t)["Properties"]["Policies"][0]["PolicyDocument"]["Statement"].append(
        {"Effect": "Deny", "Action": "iam:Attach*", "Resource": "*"}), "isn't exactly allowed to attach")

    def impossible_trust(t):
        st = budget_role(t)["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]
        st["Condition"]["StringEquals"]["aws:SourceArn"] = "arn:aws:budgets::000000000000:budget/none"
    blocked(impossible_trust, "trusted by something other than AWS Budgets")

    def other_condition(t):
        st = budget_role(t)["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]
        st["Condition"]["Bool"] = {"aws:SecureTransport": "false"}
    blocked(other_condition, "trusted by something other than AWS Budgets")


def test_the_operator_code_must_be_this_commits(tmp_path):
    assert any("isn't an asset this run built" in f
               for f in check(expected={**EXPECTED, "operator_assets": {}}))
    staged = tmp_path / "asset.x"
    staged.mkdir()
    for f in g.OPERATOR_SOURCE.iterdir():
        if f.is_file() and f.suffix != ".pyc":
            (staged / f.name).write_bytes(f.read_bytes())
    assert check(expected={**EXPECTED, "operator_assets": {"asset.zip": staged}}) == []
    (staged / "handler.py").write_text("def handler(event, context):\n    return 'not the reviewed code'\n")
    assert any("differs from paperpilot/agent_operator" in f
               for f in check(expected={**EXPECTED, "operator_assets": {"asset.zip": staged}}))
    (staged / "handler.py").write_bytes((g.OPERATOR_SOURCE / "handler.py").read_bytes())
    (staged / "extra.py").write_text("import os\n")
    assert any("differs from paperpilot/agent_operator" in f
               for f in check(expected={**EXPECTED, "operator_assets": {"asset.zip": staged}}))


def test_assets_manifest_is_read(tmp_path):
    (tmp_path / "asset.abc").mkdir()
    manifest = {"version": "39.0.0", "dockerImages": {}, "files": {"abc": {
        "source": {"path": "asset.abc", "packaging": "zip"},
        "destinations": {"current_account-current_region": {
            "bucketName": "cdk-hnb659fds-assets-${AWS::AccountId}-${AWS::Region}", "objectKey": "abc.zip"}}}}}
    (tmp_path / "PaperPilotAgentAccess.assets.json").write_text(json.dumps(manifest))
    assert g.agent_assets_from_manifest(str(tmp_path / "PaperPilotAgentAccess.assets.json")) == {
        "abc.zip": (tmp_path / "asset.abc").resolve()}


CONCRETE_BUCKET = f"cdk-hnb659fds-assets-{ACCOUNT}-us-west-2"


def test_an_environment_bound_synth_names_the_asset_bucket_exactly():
    # bin/paperpilot-agent-access.ts binds the stack to CDK_DEFAULT_ACCOUNT/REGION, so the
    # default synthesizer writes the concrete bucket name instead of the Fn::Sub form.
    tpl = copy.deepcopy(TEMPLATE)
    fn_props(tpl)["Code"]["S3Bucket"] = CONCRETE_BUCKET
    assert check(tpl) == []
    for wrong in ("cdk-hnb659fds-assets-000000000000-us-west-2",   # another account
                  f"cdk-hnb659fds-assets-{ACCOUNT}-us-east-1",     # another region
                  f"cdk-other-assets-{ACCOUNT}-us-west-2",         # another qualifier
                  f"{CONCRETE_BUCKET}-x",
                  g.CDK_ASSET_BUCKET_SUB,                          # the placeholder, unsubstituted
                  {"Fn::Sub": f"cdk-hnb659fds-assets-{ACCOUNT}-${{AWS::Region}}"}):
        tpl = copy.deepcopy(TEMPLATE)
        fn_props(tpl)["Code"]["S3Bucket"] = wrong
        assert any("CDK asset bucket" in f for f in check(tpl)), wrong


def test_the_asset_bucket_check_needs_a_real_account():
    assert g.cdk_asset_bucket_ok(CONCRETE_BUCKET, ACCOUNT, in_template=True)
    assert not g.cdk_asset_bucket_ok(CONCRETE_BUCKET, None, in_template=True)
    assert not g.cdk_asset_bucket_ok("cdk-hnb659fds-assets--us-west-2", "", in_template=True)
    assert not g.cdk_asset_bucket_ok(g.CDK_ASSET_BUCKET_SUB, ACCOUNT, in_template=True)
    assert not g.cdk_asset_bucket_ok({"Fn::Sub": g.CDK_ASSET_BUCKET_SUB}, ACCOUNT, in_template=False)


def _manifest(tmp_path, bucket):
    (tmp_path / "asset.abc").mkdir(exist_ok=True)
    manifest = {"version": "39.0.0", "dockerImages": {}, "files": {"abc": {
        "source": {"path": "asset.abc", "packaging": "zip"},
        "destinations": {f"{ACCOUNT}-us-west-2": {"bucketName": bucket, "objectKey": "abc.zip"}}}}}
    path = tmp_path / "PaperPilotAgentAccess.assets.json"
    path.write_text(json.dumps(manifest))
    return str(path)


def test_an_environment_bound_assets_manifest_is_read(tmp_path):
    assert g.agent_assets_from_manifest(_manifest(tmp_path, CONCRETE_BUCKET), ACCOUNT) == {
        "abc.zip": (tmp_path / "asset.abc").resolve()}
    # Without the account, or for another account or region, the destination doesn't count.
    assert g.agent_assets_from_manifest(_manifest(tmp_path, CONCRETE_BUCKET)) == {}
    assert g.agent_assets_from_manifest(
        _manifest(tmp_path, "cdk-hnb659fds-assets-000000000000-us-west-2"), ACCOUNT) == {}
    assert g.agent_assets_from_manifest(
        _manifest(tmp_path, f"cdk-hnb659fds-assets-{ACCOUNT}-us-east-1"), ACCOUNT) == {}
