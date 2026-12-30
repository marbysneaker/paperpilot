// The auto-deploy guard (scripts/ci_deploy_guard.py) against the real synthesized agent access
// template: what CI would deploy passes, and each way of loosening the fence is stopped.
import { test } from "node:test";
import * as assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import * as cdk from "aws-cdk-lib";
import { AgentAccessStack } from "../lib/agent-access-stack";

const ACCOUNT = "123456789012";
const PROPS = { notifyEmail: "alerts@example.com", dailyFunctionName: "PaperPilot-WeeklyPaperTrade-TEST",
  dailyTableName: "PaperPilot-AuditTable-TEST", intradayTableName: "PaperPilotIntradayWorker-StateTable-TEST",
  dailyScheduleNames: ["PaperPilot-AfterClose-TEST", "PaperPilot-PreOpenRetry-TEST", "PaperPilot-PreOpenCheck-TEST"],
  dailySchedulerRoleName: "PaperPilot-SchedulerRole-TEST",
  intradaySchedulerRoleName: "PaperPilotIntradaySchedules-SchedulerRole-TEST" };
const ENV = {
  AGENT_DAILY_FUNCTION: PROPS.dailyFunctionName, AGENT_DAILY_SCHEDULES: PROPS.dailyScheduleNames.join(","),
  AGENT_DAILY_SCHEDULER_ROLE: PROPS.dailySchedulerRoleName, AGENT_INTRADAY_SCHEDULER_ROLE: PROPS.intradaySchedulerRoleName,
  DASHBOARD_DAILY_TABLE: PROPS.dailyTableName, DASHBOARD_INTRADAY_TABLE: PROPS.intradayTableName,
};
const GUARD = [path.resolve(__dirname, "..", "..", "scripts", "ci_deploy_guard.py"),
  path.resolve(__dirname, "..", "..", "..", "scripts", "ci_deploy_guard.py")].find((f) => fs.existsSync(f))!;

// The assets manifest that each synthesized template came with, as CI passes it to the guard.
const ASSETS = new WeakMap<object, string>();

function template(props: Record<string, unknown> = {}): any {
  const outdir = fs.mkdtempSync(path.join(os.tmpdir(), "agent-synth-"));
  const app = new cdk.App({ outdir, context: { "aws:cdk:bundling-stacks": [] } });
  new AgentAccessStack(app, "PaperPilotAgentAccess", { ...PROPS, ...props } as any);
  app.synth();
  const tpl = JSON.parse(fs.readFileSync(path.join(outdir, "PaperPilotAgentAccess.template.json"), "utf8"));
  ASSETS.set(tpl, path.join(outdir, "PaperPilotAgentAccess.assets.json"));
  return tpl;
}

/** Runs the guard's change-set check on a new-stack change set for this template. */
function guard(tpl: any, env: Record<string, string> = ENV): { ok: boolean; out: string } {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "agent-guard-"));
  const cs = {
    StackName: "PaperPilotAgentAccess",
    ChangeSetId: `arn:aws:cloudformation:us-west-2:${ACCOUNT}:changeSet/paperpilot-ci-1-1/11111111-2222-3333-4444-555555555555`,
    StackId: `arn:aws:cloudformation:us-west-2:${ACCOUNT}:stack/PaperPilotAgentAccess/66666666-7777-8888-9999-000000000000`,
    Status: "CREATE_COMPLETE", ExecutionStatus: "AVAILABLE",
    Changes: Object.entries(tpl.Resources).map(([id, r]: [string, any]) => ({ Type: "Resource",
      ResourceChange: { Action: "Add", LogicalResourceId: id, ResourceType: r.Type, Replacement: "False",
        Scope: [], Details: [] } })),
  };
  fs.writeFileSync(path.join(dir, "cs.json"), JSON.stringify(cs));
  fs.writeFileSync(path.join(dir, "tpl.json"), JSON.stringify(tpl));
  try {
    const out = execFileSync("python3", [GUARD, "--change-set", "PaperPilotAgentAccess", path.join(dir, "cs.json"),
      path.join(dir, "tpl.json"), "--account", ACCOUNT, ...(ASSETS.has(tpl) ? ["--assets", ASSETS.get(tpl)!] : [])],
      { env: { ...process.env, ...env }, encoding: "utf8" });
    return { ok: true, out };
  } catch (e: any) {
    return { ok: false, out: `${e.stdout ?? ""}${e.stderr ?? ""}` };
  }
}

const byType = (tpl: any, type: string) => Object.entries(tpl.Resources).filter(([, r]: [string, any]) => r.Type === type)
  .map(([id, r]) => [id, r]) as Array<[string, any]>;
const agentRole = (tpl: any) => byType(tpl, "AWS::IAM::Role").find(([, r]) => r.Properties.RoleName === "PaperPilotLocalAgent")![1];
const operatorRole = (tpl: any) => {
  const [, fn] = byType(tpl, "AWS::Lambda::Function")[0];
  return tpl.Resources[fn.Properties.Role["Fn::GetAtt"][0]];
};
const statements = (role: any) => role.Properties.Policies.flatMap((p: any) => p.PolicyDocument.Statement);
/** Adds a statement to the role's first inline policy (statements() is a copy, so a push there changes nothing). */
const addStatement = (role: any, s: any) => role.Properties.Policies[0].PolicyDocument.Statement.push(s);

function blocked(change: (tpl: any) => void, why: RegExp) {
  const tpl = template();
  change(tpl);
  const r = guard(tpl);
  assert.equal(r.ok, false, r.out);
  assert.match(r.out, why);
}

test("the synthesized agent access stack passes the auto-deploy guard", () => {
  const r = guard(template());
  assert.equal(r.ok, true, r.out);
  assert.match(r.out, /safe to deploy automatically/);
});

// CI synthesizes bin/paperpilot-agent-access.ts with CDK_DEFAULT_ACCOUNT/REGION set, so the
// stack is bound to a concrete environment and the default synthesizer writes the exact asset
// bucket name (in the template and in the assets manifest) instead of the Fn::Sub form.
const BOUND = { env: { account: ACCOUNT, region: "us-west-2" } };
const operatorCode = (tpl: any) => byType(tpl, "AWS::Lambda::Function")[0][1].Properties.Code;

test("an environment-bound synth, as CI deploys it, passes the auto-deploy guard", () => {
  const tpl = template(BOUND);
  assert.equal(operatorCode(tpl).S3Bucket, `cdk-hnb659fds-assets-${ACCOUNT}-us-west-2`);
  const r = guard(tpl);
  assert.equal(r.ok, true, r.out);
  assert.match(r.out, /safe to deploy automatically/);
});

test("an environment-bound synth for another account or region is blocked", () => {
  for (const env of [{ account: "000000000000", region: "us-west-2" }, { account: ACCOUNT, region: "us-east-1" }]) {
    const r = guard(template({ env }));
    assert.equal(r.ok, false, r.out);
    assert.match(r.out, /CDK asset bucket/);
  }
});

test("an environment-bound synth with the operator's code in another bucket is blocked", () => {
  for (const bucket of ["someone-elses-bucket", `cdk-hnb659fds-assets-000000000000-us-west-2`,
    "cdk-hnb659fds-assets-${AWS::AccountId}-${AWS::Region}"]) {
    const tpl = template(BOUND);
    operatorCode(tpl).S3Bucket = bucket;
    const r = guard(tpl);
    assert.equal(r.ok, false, r.out);
    assert.match(r.out, /CDK asset bucket/);
  }
});

test("the guard needs the deploy variables to know what the agent is for", () => {
  assert.match(guard(template(), {}).out, /didn't say which bot function/);
  const other = { ...ENV, AGENT_DAILY_SCHEDULES: "Other-A,Other-B,Other-C" };
  assert.match(guard(template(), other).out, /schedules other than the bots' twelve/);
  const role = { ...ENV, AGENT_INTRADAY_SCHEDULER_ROLE: "SomeOtherRole" };
  assert.match(guard(template(), role).out, /pass roles other than the two scheduler roles/);
});

test("an access key or login for the agent is blocked", () => {
  blocked((t) => { t.Resources.Key = { Type: "AWS::IAM::AccessKey", Properties: { UserName: "paperpilot-local-agent" } }; },
    /never has: AWS::IAM::AccessKey/);
  blocked((t) => { byType(t, "AWS::IAM::User")[0][1].Properties.LoginProfile = { Password: "x" }; }, /LoginProfile/);
});

test("widening the agent's permissions is blocked", () => {
  blocked((t) => { addStatement(agentRole(t), { Effect: "Allow", Action: "iam:CreateAccessKey", Resource: "*" }); },
    /may not allow iam:CreateAccessKey/);
  blocked((t) => { addStatement(agentRole(t), { Effect: "Allow", Action: "*", Resource: "*" }); }, /may not allow \*/);
  blocked((t) => {
    const deny = statements(agentRole(t)).find((s: any) => s.Sid === "DenyOutright");
    deny.Action = deny.Action.filter((a: string) => a !== "iam:Detach*");
  }, /no longer denies iam:Detach\*/);
  blocked((t) => { statements(agentRole(t)).find((s: any) => s.Sid === "InvokeOperator").Resource = "*"; },
    /invoke something other than the operator/);
  blocked((t) => {
    const r = agentRole(t);
    r.Properties.Policies = r.Properties.Policies.map((p: any) => ({ ...p, PolicyDocument: { ...p.PolicyDocument,
      Statement: p.PolicyDocument.Statement.filter((s: any) => s.Sid !== "DenyInvokeExceptOperator") } }));
  }, /invoking anything but the operator/);
  blocked((t) => { agentRole(t).Properties.ManagedPolicyArns = ["arn:aws:iam::aws:policy/AdministratorAccess"]; },
    /ManagedPolicyArns/);
});

test("trusting the agent role to anyone else is blocked", () => {
  blocked((t) => {
    agentRole(t).Properties.AssumeRolePolicyDocument.Statement.push(
      { Action: "sts:AssumeRole", Effect: "Allow", Principal: { AWS: "arn:aws:iam::999999999999:root" } });
  }, /trusted by something other than its one principal/);
});

test("widening the operator is blocked", () => {
  blocked((t) => { statements(operatorRole(t)).find((s: any) => s.Sid === "BotSchedules").Resource = "*"; },
    /schedules other than the bots' twelve/);
  blocked((t) => { delete statements(operatorRole(t)).find((s: any) => s.Sid === "PassSchedulerRoles").Condition; },
    /pass roles other than/);
  blocked((t) => { addStatement(operatorRole(t), { Effect: "Allow", Action: "lambda:InvokeFunction", Resource: "*" }); },
    /operator role may not allow lambda:InvokeFunction/);
  blocked((t) => { byType(t, "AWS::Lambda::Function")[0][1].Properties.ReservedConcurrentExecutions = 5; },
    /more than one request at a time/);
});

test("disarming the freeze is blocked", () => {
  blocked((t) => { byType(t, "AWS::Budgets::BudgetsAction")[0][1].Properties.ApprovalModel = "MANUAL"; },
    /no longer freezes/);
  blocked((t) => { byType(t, "AWS::Budgets::BudgetsAction")[0][1].Properties.Definition.IamActionDefinition.Roles = []; },
    /no longer freezes/);
  blocked((t) => { byType(t, "AWS::IAM::ManagedPolicy")[0][1].Properties.PolicyDocument.Statement[0].Effect = "Allow"; },
    /isn't a single deny-everything statement/);
  blocked((t) => { byType(t, "AWS::Budgets::Budget")[0][1].Properties.Budget.BudgetLimit.Amount = 5000; },
    /at most \$1,000/);
  blocked((t) => {
    const [id] = byType(t, "AWS::Budgets::BudgetsAction")[0];
    delete t.Resources[id];
  }, /exactly one AWS::Budgets::BudgetsAction/);
});

test("the budget action's role can't attach other policies", () => {
  blocked((t) => {
    const [, action] = byType(t, "AWS::Budgets::BudgetsAction")[0];
    const role = t.Resources[action.Properties.ExecutionRoleArn["Fn::GetAtt"][0]];
    for (const s of statements(role)) delete s.Condition;
  }, /may attach more than the freeze policy/);
});

test("without reserved concurrency (list only) the stack still passes", () => {
  const r = guard(template({ skipOperatorReservedConcurrency: true }));
  assert.equal(r.ok, true, r.out);
});

// The cases from Dot's review of PR 35, on the real synthesized template.
const fnProps = (t: any) => byType(t, "AWS::Lambda::Function")[0][1].Properties;
const bySid = (role: any, sid: string) => statements(role).find((s: any) => s.Sid === sid);

test("agent reads on any resource are blocked", () => {
  for (const sid of ["ReadBotTables", "ReadKillSwitches", "ReadBots", "ReadStacks", "ReadSchedules", "ReadLogs"]) {
    blocked((t) => { bySid(agentRole(t), sid).Resource = "*"; }, /beyond the bots' own resources/);
  }
});

test("a conditional or skipped freeze is blocked", () => {
  blocked((t) => {
    byType(t, "AWS::IAM::ManagedPolicy")[0][1].Properties.PolicyDocument.Statement[0].Condition =
      { Bool: { "aws:ViaAWSService": "true" } };
  }, /isn't a single deny-everything statement/);
  blocked((t) => {
    t.Conditions = { Never: { "Fn::Equals": ["a", "b"] } };
    byType(t, "AWS::Budgets::BudgetsAction")[0][1].Condition = "Never";
  }, /created only on a condition/);
});

test("the budget must be the one the deploy asked for, over all spending", () => {
  blocked((t) => { byType(t, "AWS::Budgets::Budget")[0][1].Properties.Budget.BudgetLimit.Amount = 1000; }, /not the \$50/);
  blocked((t) => {
    byType(t, "AWS::Budgets::Budget")[0][1].Properties.Budget.CostFilters = { Service: ["Amazon Simple Storage Service"] };
  }, /could leave spending out/);
  const r = guard(template({ monthlyLimitUsd: 75 }), { ...ENV, AGENT_MONTHLY_LIMIT: "75" });
  assert.equal(r.ok, true, r.out);
});

test("the operator's settings are pinned", () => {
  blocked((t) => { fnProps(t).Environment.Variables.MIN_INTERVAL_SECONDS = "0"; }, /wait between changes isn't 600 seconds/);
  blocked((t) => {
    const parts = fnProps(t).Environment.Variables.SCHEDULES["Fn::Join"][1];
    const i = parts.findIndex((p: any) => typeof p === "string" && p.includes("cron(15 17 ? * MON-FRI *)"));
    parts[i] = parts[i].replace("cron(15 17 ? * MON-FRI *)", "cron(* * ? * * *)");
  }, /aren't the reviewed ones/);
  blocked((t) => { fnProps(t).Handler = "evil.handler"; }, /handler, runtime or timeout/);
});

test("the budget action's role must be able to attach the freeze", () => {
  const budgetRole = (t: any) => {
    const [, action] = byType(t, "AWS::Budgets::BudgetsAction")[0];
    return t.Resources[action.Properties.ExecutionRoleArn["Fn::GetAtt"][0]];
  };
  blocked((t) => { budgetRole(t).Properties.Policies = []; }, /isn't exactly allowed to attach/);
  blocked((t) => { addStatement(budgetRole(t), { Effect: "Deny", Action: "iam:Attach*", Resource: "*" }); },
    /isn't exactly allowed to attach/);
  blocked((t) => {
    budgetRole(t).Properties.AssumeRolePolicyDocument.Statement[0].Condition.StringEquals["aws:SourceArn"] = "none";
  }, /trusted by something other than AWS Budgets/);
});

test("the operator's code must be the code in this commit", () => {
  const tpl = template();
  const manifest = JSON.parse(fs.readFileSync(ASSETS.get(tpl)!, "utf8"));
  const staged = Object.values(manifest.files).filter((f: any) => f.source.packaging === "zip")
    .map((f: any) => path.join(path.dirname(ASSETS.get(tpl)!), f.source.path));
  assert.equal(staged.length, 1);
  fs.writeFileSync(path.join(staged[0], "handler.py"), "def handler(event, context):\n    return 'other code'\n");
  const r = guard(tpl);
  assert.equal(r.ok, false, r.out);
  assert.match(r.out, /differs from paperpilot\/agent_operator/);
  const unknown = template();
  ASSETS.delete(unknown);
  assert.match(guard(unknown).out, /isn't an asset this run built/);
});
