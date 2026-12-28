import { test } from "node:test";
import * as assert from "node:assert/strict";
import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import { Match, Template } from "aws-cdk-lib/assertions";
import { INTRADAY_SCHEDULE_DEFS, INTRADAY_SCHEDULE_NAMES, IntradaySchedulesStack } from "../lib/intraday-schedules-stack";
import { CHECK_SCHEDULE, PaperPilotStack, RETRY_SCHEDULE, SCHEDULE } from "../lib/paperpilot-stack";
import {
  AGENT_ALLOWED_ACTIONS, AGENT_ROLE_NAME, AGENT_USER_NAME, AgentAccessStack, BUDGET_NAME, FREEZE_POLICY_NAME,
  DAILY_SCHEDULE_DEFS, OPERATOR_ALLOWED_ACTIONS, OPERATOR_FUNCTION_NAME,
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
const WRITE = /^(lambda:(Update|Publish|Put|Delete|Create|Add|Remove|Invoke)|scheduler:(Update|Create|Delete)|iam:PassRole|dynamodb:(Put|Update|Delete|BatchWrite|Transact)|ssm:(Put|Delete|Label))/;

function stack(props: Record<string, unknown> = {}) {
  const app = new cdk.App({ context: { "aws:cdk:bundling-stacks": [] } });
  return new AgentAccessStack(app, "Test", { ...PROPS, ...props } as any);
}
const synth = (props: Record<string, unknown> = {}) => Template.fromStack(stack(props));

function roleStatements(t: Template, match: Record<string, unknown>): any[] {
  const roles = t.findResources("AWS::IAM::Role", { Properties: match });
  assert.equal(Object.keys(roles).length, 1);
  const [id, role] = Object.entries(roles)[0] as [string, any];
  assert.equal(role.Properties.ManagedPolicyArns, undefined);
  const out = (role.Properties.Policies ?? []).flatMap((p: any) => p.PolicyDocument.Statement);
  for (const p of Object.values(t.findResources("AWS::IAM::Policy")) as any[]) {
    if (JSON.stringify(p.Properties.Roles ?? []).includes(id)) out.push(...p.Properties.PolicyDocument.Statement);
  }
  return out;
}
const agentStatements = (t: Template) => roleStatements(t, { RoleName: AGENT_ROLE_NAME });
const operatorStatements = (t: Template) => roleStatements(t,
  { Description: "PaperPilot agent operator: turn the bots' existing schedules on or off only" });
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

test("agent role denies IAM, STS, secrets, billing, stack and table deletes, raw writes and config changes", () => {
  const deny = bySid(agentStatements(synth()), "DenyOutright");
  assert.equal(deny.Effect, "Deny");
  assert.equal(deny.Resource, "*");
  for (const a of ["iam:Attach*", "iam:Detach*", "iam:Create*", "iam:Put*", "iam:PassRole", "sts:*", "secretsmanager:*",
    "organizations:*", "account:*", "budgets:*", "aws-portal:*", "billing:*", "cloudformation:Delete*",
    "cloudformation:Execute*", "cloudformation:Update*", "dynamodb:DeleteTable", "lambda:DeleteFunction",
    "lambda:UpdateFunctionCode", "lambda:UpdateFunctionConfiguration", "lambda:PutFunctionConcurrency",
    "lambda:PublishVersion", "lambda:AddPermission", "scheduler:UpdateSchedule", "scheduler:DeleteSchedule",
    "scheduler:CreateSchedule", "cloudtrail:StopLogging"]) {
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
  assert.deepEqual(bySid(operatorStatements(synth()), "DenyKillSwitchWrites").Resource, deny.Resource);
});

test("the agent's only write is invoking the operator, and it can invoke nothing else", () => {
  const statements = agentStatements(synth());
  const writes = statements.filter((x) => x.Effect === "Allow" && actions(x).some((a) => WRITE.test(a)));
  assert.deepEqual(writes.map((x) => x.Sid), ["InvokeOperator"]);
  const invoke = bySid(statements, "InvokeOperator");
  assert.deepEqual(actions(invoke), ["lambda:InvokeFunction"]);
  assert.deepEqual(resources(invoke).map((r) => r.split(":function:").pop()), [OPERATOR_FUNCTION_NAME]);
  const other = bySid(statements, "DenyInvokeExceptOperator");
  assert.equal(other.Effect, "Deny");
  assert.deepEqual(actions(other), ["lambda:InvokeFunction"]);
  assert.deepEqual(other.NotResource, invoke.Resource);
  const tables = bySid(statements, "ReadBotTables");
  assert.ok(actions(tables).every((a) => !WRITE.test(a)));
  assert.match(JSON.stringify(tables.Resource), /PaperPilot-AuditTable-TEST/);
});

test("operator role writes only the bots' twelve schedules, by exact ARN, and changes no code", () => {
  const statements = operatorStatements(synth());
  for (const s of statements.filter((x) => x.Effect === "Allow")) {
    for (const a of actions(s)) assert.ok(OPERATOR_ALLOWED_ACTIONS.includes(a), a);
  }
  const sched = bySid(statements, "BotSchedules");
  assert.deepEqual(actions(sched).sort(), ["scheduler:GetSchedule", "scheduler:UpdateSchedule"]);
  const arns = resources(sched);
  for (const r of arns) assert.ok(!r.includes("*"), r);
  assert.deepEqual(arns.map((r) => r.split(":schedule/").pop()).sort(), [
    ...PROPS.dailyScheduleNames.map((n) => `default/${n}`),
    ...INTRADAY_SCHEDULE_NAMES.map((n) => `paperpilot-intraday-paper/${n}`),
  ].sort());
  assert.equal(INTRADAY_SCHEDULE_NAMES.length, 9);
  const deny = bySid(statements, "DenyOutright");
  for (const a of ["lambda:InvokeFunction", "lambda:UpdateFunctionCode", "lambda:PublishVersion", "iam:Attach*",
    "secretsmanager:*", "scheduler:DeleteSchedule", "scheduler:CreateSchedule", "dynamodb:PutItem"]) {
    assert.ok(actions(deny).includes(a), a);
  }
});

test("operator PassRole is fenced to the two exact scheduler roles and the Scheduler service", () => {
  const statements = operatorStatements(synth());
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

const operatorEnv = (t: Template) => (Object.values(t.findResources("AWS::Lambda::Function",
  { Properties: { FunctionName: OPERATOR_FUNCTION_NAME } }))[0] as any).Properties.Environment.Variables;

test("the operator is pinned to each schedule's reviewed event, delivery settings, target and role", () => {
  const t = synth();
  const fns = t.findResources("AWS::Lambda::Function", { Properties: { FunctionName: OPERATOR_FUNCTION_NAME } });
  assert.equal(Object.keys(fns).length, 1);
  const fn = Object.values(fns)[0] as any;
  assert.equal(fn.Properties.Handler, "handler.handler");
  assert.equal(fn.Properties.ReservedConcurrentExecutions, 1);
  const env = operatorEnv(t);
  assert.equal(env.MIN_INTERVAL_SECONDS, "600");
  assert.equal(env.SERIALIZED, "true");
  const [daily, intraday] = JSON.parse(flat(env.SCHEDULES));
  assert.equal(daily.group, "default");
  assert.deepEqual(daily.schedules, [
    ["PaperPilot-AfterClose-TEST", "trade", SCHEDULE],
    ["PaperPilot-PreOpenRetry-TEST", "trade", RETRY_SCHEDULE],
    ["PaperPilot-PreOpenCheck-TEST", "check", CHECK_SCHEDULE],
  ]);
  assert.match(daily.target_arn, /:function:PaperPilot-WeeklyPaperTrade-TEST$/);
  assert.match(daily.role_arn, /:role\/PaperPilot-SchedulerRole-TEST$/);
  assert.deepEqual([daily.timezone, daily.event, daily.flexible, daily.retry, daily.dead_letter],
    ["America/New_York", {}, { Mode: "OFF" }, { MaximumRetryAttempts: 2, MaximumEventAgeInSeconds: 3600 }, false]);
  assert.equal(intraday.group, "paperpilot-intraday-paper");
  assert.deepEqual(intraday.schedules, INTRADAY_SCHEDULE_DEFS.map((d) => [d.name, d.mode, d.expression]));
  assert.match(intraday.target_function_arn, /:function:paperpilot-intraday-paper$/);
  assert.match(intraday.role_arn, /:role\/PaperPilotIntradaySchedules-SchedulerRole-TEST$/);
  assert.deepEqual([intraday.timezone, intraday.event, intraday.flexible, intraday.retry, intraday.dead_letter],
    ["America/New_York", { workflow: "paperpilot-intraday-paper-v1", scheduled_at: "<aws.scheduler.scheduled-time>" },
      { Mode: "OFF" }, { MaximumRetryAttempts: 0, MaximumEventAgeInSeconds: 60 }, true]);
  assert.deepEqual([...new Set([...daily.schedules, ...intraday.schedules].map((x: any) => x[1]))].sort(),
    ["check", "exit", "flat_check", "missed_scan", "monitor", "scan", "trade"]);
});

test("the operator's environment fits Lambda's 4 KB limit with the longest valid names", () => {
  const long = (prefix: string, n: number) => (prefix + "x".repeat(n)).slice(0, n);
  const t = synth({
    dailyFunctionName: long("PaperPilot-WeeklyPaperTrade", 64),
    dailySchedulerRoleName: long("PaperPilot-SchedulerRole", 64),
    intradaySchedulerRoleName: long("PaperPilotIntradaySchedules-SchedulerRole", 64),
    dailyScheduleNames: ["a", "b", "c"].map((c) => long(`PaperPilot-${c}`, 64)),
  });
  const env = operatorEnv(t);
  // Resolve the tokens with the longest real values: a 12-digit account, the longest partition and region.
  const resolve = (v: any) => flat(v).replace(/\{AWS::AccountId\}/g, "123456789012")
    .replace(/\{AWS::Partition\}/g, "aws-us-gov").replace(/\{AWS::Region\}/g, "ap-southeast-5");
  const bytes = Object.entries(env).reduce((n, [k, v]) => n + Buffer.byteLength(k) + Buffer.byteLength(resolve(v)), 0);
  assert.ok(!/AWS::|Fn::/.test(resolve(env.SCHEDULES)), "every token resolved");
  assert.equal(JSON.parse(resolve(env.SCHEDULES)).length, 2);
  assert.ok(bytes < 3500, `operator environment is ${bytes} bytes; Lambda allows 4096`);
});

test("the pinned definitions match the schedules the bot stacks actually create", () => {
  const app = new cdk.App({ context: { "aws:cdk:bundling-stacks": [] } });
  const daily = Template.fromStack(new PaperPilotStack(app, "Daily", {}));
  const schedules = daily.findResources("AWS::Scheduler::Schedule");
  for (const d of DAILY_SCHEDULE_DEFS) {
    const found = Object.entries(schedules).filter(([id]) => id.startsWith(d.label)) as Array<[string, any]>;
    assert.equal(found.length, 1, d.label);
    const p = found[0][1].Properties;
    assert.equal(p.ScheduleExpression, d.expression);
    assert.equal(p.ScheduleExpressionTimezone, "America/New_York");
    assert.deepEqual(JSON.parse(p.Target.Input), { mode: d.mode });
    assert.deepEqual(p.FlexibleTimeWindow, { Mode: "OFF" });
    assert.deepEqual(p.Target.RetryPolicy, { MaximumRetryAttempts: 2, MaximumEventAgeInSeconds: 3600 });
    assert.equal(p.StartDate, undefined);
    assert.equal(p.EndDate, undefined);
  }
  const intraday = Template.fromStack(new IntradaySchedulesStack(new cdk.App(), "Intraday"));
  const live = Object.values(intraday.findResources("AWS::Scheduler::Schedule")).map((r: any) => r.Properties);
  assert.deepEqual(live.map((p) => [p.Name, JSON.parse(p.Target.Input).mode, p.ScheduleExpression]),
    INTRADAY_SCHEDULE_DEFS.map((d) => [d.name, d.mode, d.expression]));
  for (const p of live) {
    assert.deepEqual(JSON.parse(p.Target.Input), { workflow: "paperpilot-intraday-paper-v1",
      mode: JSON.parse(p.Target.Input).mode, scheduled_at: "<aws.scheduler.scheduled-time>" });
    assert.deepEqual(Object.keys(JSON.parse(p.Target.Input)).sort(), ["mode", "scheduled_at", "workflow"]);
    assert.deepEqual(p.FlexibleTimeWindow, { Mode: "OFF" });
    assert.deepEqual(p.Target.RetryPolicy, { MaximumRetryAttempts: 0, MaximumEventAgeInSeconds: 60 });
    assert.ok(p.Target.DeadLetterConfig.Arn);
    assert.equal(p.StartDate, undefined);
    assert.equal(p.EndDate, undefined);
  }
});

test("without reserved concurrency the operator is deployed but refuses changes", () => {
  const t = synth({ skipOperatorReservedConcurrency: true });
  const fn = Object.values(t.findResources("AWS::Lambda::Function",
    { Properties: { FunctionName: OPERATOR_FUNCTION_NAME } }))[0] as any;
  assert.equal(fn.Properties.ReservedConcurrentExecutions, undefined);
  assert.equal(operatorEnv(t).SERIALIZED, "false");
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
  const s3 = stack();
  s3.operatorRole.addToPolicy(new iam.PolicyStatement({ actions: ["lambda:UpdateFunctionCode"], resources: ["*"] }));
  assert.throws(() => cdk.App.of(s3)!.synth(), /operator role may not allow lambda:UpdateFunctionCode/);
});

test("the stack has termination protection and creates no bot resources or access keys", () => {
  const s = stack();
  assert.equal(s.terminationProtection, true);
  const t = Template.fromStack(s);
  t.resourceCountIs("AWS::Lambda::Function", 1); // the operator, and nothing else
  for (const type of ["AWS::Scheduler::Schedule", "AWS::SSM::Parameter",
    "AWS::DynamoDB::Table", "AWS::SecretsManager::Secret", "AWS::IAM::AccessKey"]) {
    t.resourceCountIs(type, 0);
  }
  assert.ok(!JSON.stringify(t.toJSON()).includes("paperpilot/alpaca-paper"));
});

test("bad inputs are refused", () => {
  assert.throws(() => stack({ notifyEmail: undefined }), /notifyEmail is required/);
  assert.throws(() => stack({ dailyFunctionName: undefined }), /dailyFunctionName is required/);
  assert.throws(() => stack({ dailyTableName: "a b" }), /dailyTableName is required/);
  assert.throws(() => stack({ dailyFunctionName: "f".repeat(65) }), /dailyFunctionName is required/);
  assert.throws(() => stack({ dailySchedulerRoleName: "r".repeat(65) }), /dailySchedulerRoleName is required/);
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
