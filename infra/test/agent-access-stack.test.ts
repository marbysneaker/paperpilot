import { test } from "node:test";
import * as assert from "node:assert/strict";
import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import { Match, Template } from "aws-cdk-lib/assertions";
import { INTRADAY_SCHEDULE_NAMES } from "../lib/intraday-schedules-stack";
import {
  AGENT_ALLOWED_ACTIONS, AGENT_ROLE_NAME, AGENT_USER_NAME, AgentAccessStack, BUDGET_NAME, FREEZE_POLICY_NAME,
} from "../lib/agent-access-stack";

const PROPS = { notifyEmail: "alerts@example.com", dailyFunctionName: "PaperPilot-WeeklyPaperTrade-TEST",
  dailyTableName: "PaperPilot-AuditTable-TEST", intradayTableName: "PaperPilotIntradayWorker-StateTable-TEST",
  dailyScheduleNames: ["PaperPilot-AfterClose-TEST", "PaperPilot-PreOpenRetry-TEST", "PaperPilot-PreOpenCheck-TEST"],
  dailySchedulerRoleName: "PaperPilot-SchedulerRole-TEST",
  intradaySchedulerRoleName: "PaperPilotIntradaySchedules-SchedulerRole-TEST" };
/** Renders a token-joined ARN, e.g. {"Fn::Join": ["", ["arn:", {Ref: "AWS::Partition"}, ...]]}, as text. */
const flat = (v: any): string => typeof v === "string" ? v
  : v?.["Fn::Join"] ? v["Fn::Join"][1].map(flat).join(v["Fn::Join"][0])
  : v?.Ref ? `{${v.Ref}}` : JSON.stringify(v);
const resources = (s: any): string[] => ([] as any[]).concat(s.Resource ?? []).map(flat);
const WRITE = /^(lambda:(Update|Publish|Put|Delete|Create|Add|Remove)|scheduler:(Update|Create|Delete)|iam:PassRole|dynamodb:(Put|Update|Delete|BatchWrite|Transact)|ssm:(Put|Delete|Label))/;

function stack(props: Record<string, unknown> = {}) {
  const app = new cdk.App({ context: { "aws:cdk:bundling-stacks": [] } });
  return new AgentAccessStack(app, "Test", { ...PROPS, ...props } as any);
}
const synth = (props: Record<string, unknown> = {}) => Template.fromStack(stack(props));

function agentStatements(t: Template): any[] {
  const roles = t.findResources("AWS::IAM::Role", { Properties: { RoleName: AGENT_ROLE_NAME } });
  assert.equal(Object.keys(roles).length, 1);
  const [id, role] = Object.entries(roles)[0] as [string, any];
  assert.equal(role.Properties.ManagedPolicyArns, undefined);
  const out = (role.Properties.Policies ?? []).flatMap((p: any) => p.PolicyDocument.Statement);
  for (const p of Object.values(t.findResources("AWS::IAM::Policy")) as any[]) {
    if (JSON.stringify(p.Properties.Roles ?? []).includes(id)) out.push(...p.Properties.PolicyDocument.Statement);
  }
  return out;
}
const actions = (s: any) => ([] as string[]).concat(s.Action ?? []);
const bySid = (statements: any[], sid: string) => {
  const s = statements.find((x) => x.Sid === sid);
  assert.ok(s, sid);
  return s;
};

test("agent role allows only the listed actions, never a wildcard action", () => {
  const statements = agentStatements(synth());
  for (const s of statements.filter((x) => x.Effect === "Allow")) {
    assert.equal(s.NotAction, undefined);
    assert.equal(s.NotResource, undefined);
    for (const a of actions(s)) {
      assert.ok(AGENT_ALLOWED_ACTIONS.includes(a), a);
      assert.ok(!a.includes("*"), a);
    }
  }
});

test("agent role denies IAM, STS, secrets, billing, stack and table deletes, invokes and config changes", () => {
  const deny = bySid(agentStatements(synth()), "DenyOutright");
  assert.equal(deny.Effect, "Deny");
  assert.equal(deny.Resource, "*");
  for (const a of ["iam:Attach*", "iam:Detach*", "iam:Create*", "iam:Put*", "sts:*", "secretsmanager:*",
    "organizations:*", "account:*", "budgets:*", "aws-portal:*", "billing:*", "cloudformation:Delete*",
    "cloudformation:Execute*", "cloudformation:Update*", "dynamodb:DeleteTable", "lambda:DeleteFunction",
    "lambda:InvokeFunction", "lambda:UpdateFunctionConfiguration", "lambda:PutFunctionConcurrency",
    "lambda:AddPermission", "scheduler:DeleteSchedule", "scheduler:CreateSchedule", "cloudtrail:StopLogging"]) {
    assert.ok(actions(deny).includes(a), a);
  }
});

test("kill-switch parameters can be read but never written", () => {
  const statements = agentStatements(synth());
  const read = bySid(statements, "ReadKillSwitches");
  const deny = bySid(statements, "DenyKillSwitchWrites");
  assert.equal(deny.Effect, "Deny");
  assert.deepEqual(actions(read).sort(), ["ssm:GetParameter", "ssm:GetParameterHistory"]);
  for (const a of ["ssm:PutParameter", "ssm:DeleteParameter", "ssm:DeleteParameters", "ssm:LabelParameterVersion"]) {
    assert.ok(actions(deny).includes(a), a);
  }
  const text = JSON.stringify(deny.Resource);
  assert.match(text, /parameter\/paperpilot\/kill-switch/);
  assert.match(text, /parameter\/paperpilot\/intraday\/kill-switch/);
  assert.deepEqual(read.Resource, deny.Resource);
});

test("writes reach only the daily bot's code and the bots' existing schedules, by exact ARN", () => {
  const statements = agentStatements(synth());
  const writes = statements.filter((x) => x.Effect === "Allow" && actions(x).some((a) => WRITE.test(a)));
  assert.deepEqual(writes.map((x) => x.Sid).sort(), ["PassSchedulerRoles", "UpdateBotSchedules", "UpdateDailyBotCode"]);
  for (const w of writes) {
    for (const r of resources(w)) assert.ok(!r.includes("*"), `${w.Sid} has a wildcard: ${r}`);
  }
  const code = bySid(statements, "UpdateDailyBotCode");
  assert.deepEqual(actions(code), ["lambda:UpdateFunctionCode"]);
  assert.deepEqual(resources(code).map((r) => r.split(":").pop()), ["PaperPilot-WeeklyPaperTrade-TEST"]);
  const sched = bySid(statements, "UpdateBotSchedules");
  assert.deepEqual(actions(sched), ["scheduler:UpdateSchedule"]);
  assert.deepEqual(resources(sched).map((r) => r.split(":schedule/").pop()).sort(), [
    ...PROPS.dailyScheduleNames.map((n) => `default/${n}`),
    ...INTRADAY_SCHEDULE_NAMES.map((n) => `paperpilot-intraday-paper/${n}`),
  ].sort());
  assert.equal(INTRADAY_SCHEDULE_NAMES.length, 9);
  const tables = bySid(statements, "ReadBotTables");
  assert.ok(actions(tables).every((a) => !WRITE.test(a)));
  assert.match(JSON.stringify(tables.Resource), /PaperPilot-AuditTable-TEST/);
});

test("no new Lambda versions and no worker code changes: worker rollout stays on the reviewed path", () => {
  const statements = agentStatements(synth());
  const allowed = statements.filter((x) => x.Effect === "Allow").flatMap(actions);
  for (const a of ["lambda:PublishVersion", "lambda:PutFunctionEventInvokeConfig", "lambda:UpdateFunctionEventInvokeConfig"]) {
    assert.ok(!allowed.includes(a), a);
    assert.ok(!AGENT_ALLOWED_ACTIONS.includes(a), a);
    assert.ok(actions(bySid(statements, "DenyOutright")).includes(a), a);
  }
  const deny = bySid(statements, "DenyWorkerCode");
  assert.equal(deny.Effect, "Deny");
  assert.deepEqual(actions(deny), ["lambda:UpdateFunctionCode"]);
  assert.ok(resources(deny).some((r) => r.endsWith("function:paperpilot-intraday-paper")));
  assert.ok(resources(deny).some((r) => r.endsWith("function:paperpilot-intraday-paper:*")));
  const code = JSON.stringify(bySid(statements, "UpdateDailyBotCode").Resource);
  assert.ok(!code.includes("paperpilot-intraday-paper"));
});

test("PassRole is fenced to the two exact scheduler roles and the Scheduler service", () => {
  const statements = agentStatements(synth());
  const pass = bySid(statements, "PassSchedulerRoles");
  assert.deepEqual(pass.Condition, { StringEquals: { "iam:PassedToService": "scheduler.amazonaws.com" } });
  assert.deepEqual(resources(pass).map((r) => r.split(":role/").pop()).sort(),
    ["PaperPilot-SchedulerRole-TEST", "PaperPilotIntradaySchedules-SchedulerRole-TEST"]);
  const other = bySid(statements, "DenyOtherPassRole");
  assert.equal(other.Effect, "Deny");
  assert.deepEqual(other.NotResource, pass.Resource);
  const elsewhere = bySid(statements, "DenyPassRoleElsewhere");
  assert.deepEqual(elsewhere.Condition, { StringNotEquals: { "iam:PassedToService": "scheduler.amazonaws.com" } });
});

test("the agent user can only assume the agent role, and the role trusts only that user", () => {
  const t = synth();
  t.hasResourceProperties("AWS::IAM::User", { UserName: AGENT_USER_NAME });
  t.resourceCountIs("AWS::IAM::AccessKey", 0);
  const users = Object.values(t.findResources("AWS::IAM::User")) as any[];
  assert.equal(users.length, 1);
  assert.equal(users[0].Properties.LoginProfile, undefined);
  const userId = Object.keys(t.findResources("AWS::IAM::User"))[0];
  const userPolicies = (Object.values(t.findResources("AWS::IAM::Policy")) as any[])
    .filter((p) => JSON.stringify(p.Properties.Users ?? []).includes(userId));
  assert.equal(userPolicies.length, 1);
  assert.deepEqual(userPolicies[0].Properties.PolicyDocument.Statement.map((s: any) => s.Action), ["sts:AssumeRole"]);
  t.hasResourceProperties("AWS::IAM::Role", {
    RoleName: AGENT_ROLE_NAME,
    MaxSessionDuration: 3600,
    AssumeRolePolicyDocument: { Statement: [Match.objectLike({
      Action: "sts:AssumeRole", Principal: { AWS: { "Fn::GetAtt": [userId, "Arn"] } } })] },
  });
});

test("$50 monthly cost budget emails at 80% and 100% of actual spend", () => {
  const t = synth();
  t.hasResourceProperties("AWS::Budgets::Budget", {
    Budget: { BudgetName: BUDGET_NAME, BudgetType: "COST", TimeUnit: "MONTHLY",
      BudgetLimit: { Amount: 50, Unit: "USD" } },
  });
  const budget = Object.values(t.findResources("AWS::Budgets::Budget"))[0] as any;
  const notes = budget.Properties.NotificationsWithSubscribers;
  assert.deepEqual(notes.map((n: any) => [n.Notification.NotificationType, n.Notification.Threshold,
    n.Notification.ThresholdType]), [["ACTUAL", 80, "PERCENTAGE"], ["ACTUAL", 100, "PERCENTAGE"]]);
  for (const n of notes) {
    assert.deepEqual(n.Subscribers, [{ SubscriptionType: "EMAIL", Address: "alerts@example.com" }]);
  }
  synth({ monthlyLimitUsd: 75 }).hasResourceProperties("AWS::Budgets::Budget", {
    Budget: Match.objectLike({ BudgetLimit: { Amount: 75, Unit: "USD" } }),
  });
});

test("at 100% actual spend, a budget action attaches the deny-all policy to the agent role and user", () => {
  const t = synth();
  const policies = t.findResources("AWS::IAM::ManagedPolicy", { Properties: { ManagedPolicyName: FREEZE_POLICY_NAME } });
  assert.equal(Object.keys(policies).length, 1);
  const [policyId, policy] = Object.entries(policies)[0] as [string, any];
  assert.deepEqual(policy.Properties.PolicyDocument.Statement,
    [{ Sid: "FreezeEverything", Effect: "Deny", Action: "*", Resource: "*" }]);
  const roleId = Object.keys(t.findResources("AWS::IAM::Role", { Properties: { RoleName: AGENT_ROLE_NAME } }))[0];
  const userId = Object.keys(t.findResources("AWS::IAM::User"))[0];
  t.hasResourceProperties("AWS::Budgets::BudgetsAction", {
    BudgetName: BUDGET_NAME,
    ActionType: "APPLY_IAM_POLICY",
    NotificationType: "ACTUAL",
    ApprovalModel: "AUTOMATIC",
    ActionThreshold: { Type: "PERCENTAGE", Value: 100 },
    Definition: { IamActionDefinition: {
      PolicyArn: { Ref: policyId }, Roles: [{ Ref: roleId }], Users: [{ Ref: userId }] } },
    Subscribers: [{ Type: "EMAIL", Address: "alerts@example.com" }],
  });
  const action = Object.values(t.findResources("AWS::Budgets::BudgetsAction"))[0] as any;
  assert.ok(([] as string[]).concat(action.DependsOn ?? []).some((d) => d.startsWith("MonthlyBudget")));
});

test("the budget action's own role can only attach or detach the freeze policy on the agent", () => {
  const t = synth();
  const roles = t.findResources("AWS::IAM::Role", {
    Properties: { AssumeRolePolicyDocument: { Statement: [Match.objectLike({ Principal: { Service: "budgets.amazonaws.com" } })] } },
  });
  assert.equal(Object.keys(roles).length, 1);
  const role = Object.values(roles)[0] as any;
  const statements = role.Properties.Policies.flatMap((p: any) => p.PolicyDocument.Statement);
  assert.deepEqual(statements.flatMap((s: any) => s.Action).sort(),
    ["iam:AttachRolePolicy", "iam:AttachUserPolicy", "iam:DetachRolePolicy", "iam:DetachUserPolicy"]);
  for (const s of statements) {
    assert.ok(s.Condition.ArnEquals["iam:PolicyARN"], "every statement is limited to the freeze policy");
    assert.notEqual(s.Resource, "*");
  }
});

test("synth refuses a permission added to the agent role that isn't on the list", () => {
  const s = stack();
  s.agentRole.addToPolicy(new iam.PolicyStatement({ actions: ["ssm:PutParameter"], resources: ["*"] }));
  assert.throws(() => cdk.App.of(s)!.synth(), /may not allow ssm:PutParameter/);
  const s2 = stack();
  s2.agentRole.addManagedPolicy(iam.ManagedPolicy.fromAwsManagedPolicyName("AdministratorAccess"));
  assert.throws(() => cdk.App.of(s2)!.synth(), /takes no managed policies/);
});

test("the stack has termination protection and creates no bot resources or access keys", () => {
  const s = stack();
  assert.equal(s.terminationProtection, true);
  const t = Template.fromStack(s);
  for (const type of ["AWS::Lambda::Function", "AWS::Scheduler::Schedule", "AWS::SSM::Parameter",
    "AWS::DynamoDB::Table", "AWS::SecretsManager::Secret", "AWS::IAM::AccessKey"]) {
    t.resourceCountIs(type, 0);
  }
  assert.ok(!JSON.stringify(t.toJSON()).includes("paperpilot/alpaca-paper"));
});

test("bad inputs are refused", () => {
  assert.throws(() => stack({ notifyEmail: undefined }), /notifyEmail is required/);
  assert.throws(() => stack({ dailyFunctionName: undefined }), /dailyFunctionName is required/);
  assert.throws(() => stack({ dailyTableName: "a b" }), /dailyTableName is required/);
  assert.throws(() => stack({ intradayTableName: undefined }), /intradayTableName is required/);
  assert.throws(() => stack({ dailySchedulerRoleName: undefined }), /dailySchedulerRoleName is required/);
  assert.throws(() => stack({ intradaySchedulerRoleName: "Role*" }), /intradaySchedulerRoleName is required/);
  assert.throws(() => stack({ dailyScheduleNames: undefined }), /dailyScheduleNames is required/);
  assert.throws(() => stack({ dailyScheduleNames: ["a", "b"] }), /dailyScheduleNames is required/);
  assert.throws(() => stack({ dailyScheduleNames: ["a", "a", "b"] }), /dailyScheduleNames is required/);
  assert.throws(() => stack({ dailyScheduleNames: ["a", "b", "PaperPilot-*"] }), /dailyScheduleNames is required/);
  assert.throws(() => stack({ monthlyLimitUsd: 0 }), /monthlyLimitUsd/);
  assert.throws(() => stack({ monthlyLimitUsd: Number.NaN }), /monthlyLimitUsd/);
});
