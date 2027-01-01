import { test } from "node:test";
import * as assert from "node:assert/strict";
import * as cdk from "aws-cdk-lib";
import { Annotations, Match, Template } from "aws-cdk-lib/assertions";
import * as lambda from "aws-cdk-lib/aws-lambda";
import {
  CADENCES, CHECK_SCHEDULE, DEFAULT_CADENCE, findPython, KILL_SWITCH_PARAM, PAPER_BASE_URL, PaperPilotStack, RETRY_SCHEDULE, SCHEDULE, SCHEDULE_TZ,
  PYTHON_CANDIDATES, SECRET_NAME,
} from "../lib/paperpilot-stack";

function synth(props = {}) {
  // Skip asset bundling in unit tests (no pip / Docker needed).
  const app = new cdk.App({ context: { "aws:cdk:bundling-stacks": [] } });
  const stack = new PaperPilotStack(app, "Test", props);
  return { stack, template: Template.fromStack(stack) };
}

test("lambda is paper-only with the expected wiring", () => {
  const { template } = synth();
  template.hasResourceProperties("AWS::Lambda::Function", {
    Runtime: "python3.13",
    Handler: "paperpilot.aws_lambda.handler",
    ReservedConcurrentExecutions: 1,
    Environment: {
      Variables: Match.objectLike({
        APCA_API_BASE_URL: PAPER_BASE_URL,
        BUDGET: "500",
        CADENCE: "daily",
        KILL_SWITCH_PARAM: KILL_SWITCH_PARAM,
        SECRET_ID: SECRET_NAME,
      }),
    },
  });
});

test("no live Alpaca endpoint anywhere in the template", () => {
  const { template } = synth();
  const json = JSON.stringify(template.toJSON());
  assert.ok(!json.includes("://api.alpaca.markets"));
  assert.ok(json.includes(PAPER_BASE_URL));
});

test("synth refuses a non-paper base URL", () => {
  const app = new cdk.App({ context: { "aws:cdk:bundling-stacks": [] } });
  const stack = new PaperPilotStack(app, "Bad");
  stack.fn.addEnvironment("APCA_API_BASE_URL", "https://api.alpaca.markets");
  assert.throws(() => app.synth(), /paper trading only/);
});

test("after-close trade, pre-open retry and pre-open check schedules in New York time", () => {
  const { template } = synth();
  template.resourceCountIs("AWS::Scheduler::Schedule", 3);
  for (const [expr, mode] of [[SCHEDULE, "trade"], [RETRY_SCHEDULE, "trade"], [CHECK_SCHEDULE, "check"]]) {
    template.hasResourceProperties("AWS::Scheduler::Schedule", {
      ScheduleExpression: expr,
      ScheduleExpressionTimezone: SCHEDULE_TZ,
      State: "ENABLED",
      FlexibleTimeWindow: { Mode: "OFF" },
      Target: Match.objectLike({ Input: JSON.stringify({ mode }) }),
    });
  }
  assert.equal(SCHEDULE, "cron(15 17 ? * MON-FRI *)"); // after every close, early closes included
  assert.equal(RETRY_SCHEDULE, "cron(15 7 ? * * *)"); // every day, before the 09:30 open
  assert.equal(CHECK_SCHEDULE, "cron(0 8 ? * MON-FRI *)"); // every trading day, after the retry
});

test("cadence defaults to daily; weekly is an option; anything else is refused", () => {
  assert.equal(DEFAULT_CADENCE, "daily");
  assert.deepEqual(CADENCES, ["daily", "weekly"]);
  const { template } = synth({ cadence: "weekly" });
  template.hasResourceProperties("AWS::Lambda::Function", {
    Environment: { Variables: Match.objectLike({ CADENCE: "weekly", APCA_API_BASE_URL: PAPER_BASE_URL }) },
  });
  const app = new cdk.App({ context: { "aws:cdk:bundling-stacks": [] } });
  assert.throws(() => new PaperPilotStack(app, "BadCadence", { cadence: "hourly" }), /cadence/);
});

test("keys in Secrets Manager start as placeholders; kill switch starts on", () => {
  const { template } = synth();
  template.hasResourceProperties("AWS::SecretsManager::Secret", {
    Name: SECRET_NAME,
    SecretString: Match.serializedJson({ APCA_API_KEY_ID: "REPLACE_ME", APCA_API_SECRET_KEY: "REPLACE_ME" }),
  });
  template.hasResourceProperties("AWS::SSM::Parameter", { Name: KILL_SWITCH_PARAM, Value: "on" });
});

test("audit table, topic, email and alarms", () => {
  const { template } = synth({ notifyEmail: "owner@example.com" });
  template.hasResourceProperties("AWS::DynamoDB::Table", {
    KeySchema: [{ AttributeName: "pk", KeyType: "HASH" }, { AttributeName: "sk", KeyType: "RANGE" }],
    PointInTimeRecoverySpecification: { PointInTimeRecoveryEnabled: true },
  });
  template.hasResourceProperties("AWS::DynamoDB::Table", {
    TableName: "paperpilot-failure-alert-budget",
    KeySchema: [{ AttributeName: "pk", KeyType: "HASH" }],
    TimeToLiveSpecification: { AttributeName: "expires_at", Enabled: true },
    BillingMode: "PAY_PER_REQUEST",
    PointInTimeRecoverySpecification: { PointInTimeRecoveryEnabled: true },
  });
  template.hasResourceProperties("AWS::IAM::Policy", { PolicyDocument: { Statement: Match.arrayWith([
    Match.objectLike({ Action: ["dynamodb:GetItem", "dynamodb:PutItem"], Effect: "Allow",
      Resource: Match.anyValue() }),
  ]) } });
  template.hasResourceProperties("AWS::SNS::Subscription", { Protocol: "email", Endpoint: "owner@example.com" });
  template.resourceCountIs("AWS::CloudWatch::Alarm", 4);
  template.hasResourceProperties("AWS::CloudWatch::Alarm", {
    MetricName: "SignalRunMissing", Threshold: 1, AlarmActions: Match.anyValue(),
  });
  template.hasResourceProperties("AWS::CloudWatch::Alarm", {
    MetricName: "RunCompleted", EvaluationPeriods: 2, TreatMissingData: "breaching",
  });
});

test("budget must be positive and finite", () => {
  for (const bad of [0, -1, Infinity, NaN]) {
    const app = new cdk.App({ context: { "aws:cdk:bundling-stacks": [] } });
    assert.throws(() => new PaperPilotStack(app, `B${String(bad).replace(/\W/g, "")}`, { budget: bad }));
  }
  const { template } = synth({ budget: 250 });
  template.hasResourceProperties("AWS::Lambda::Function", {
    Environment: { Variables: Match.objectLike({ BUDGET: "250" }) },
  });
});

test("function uses ARM and a single concurrent run", () => {
  const { stack } = synth();
  const cfn = stack.fn.node.defaultChild as lambda.CfnFunction;
  assert.deepEqual(cfn.architectures, ["arm64"]);
});

test("reserved concurrency can be skipped for low-limit new accounts, with a warning", () => {
  const { template } = synth({ skipReservedConcurrency: true });
  const fns = Object.values(template.findResources("AWS::Lambda::Function"));
  assert.equal(fns.length, 1);
  assert.equal(fns[0].Properties.ReservedConcurrentExecutions, undefined);
  const { stack } = synth({ skipReservedConcurrency: true });
  const warnings = Annotations.fromStack(stack).findWarning("*", Match.stringLikeRegexp("Reserved concurrency is OFF"));
  assert.equal(warnings.length, 1);
  // Default keeps the guard and warns about nothing.
  const def = synth();
  def.template.hasResourceProperties("AWS::Lambda::Function", { ReservedConcurrentExecutions: 1 });
  assert.equal(Annotations.fromStack(def.stack).findWarning("*", Match.anyValue()).length, 0);
});

test("lambda can read the table (to skip weeks already done)", () => {
  const { template } = synth();
  const json = JSON.stringify(template.findResources("AWS::IAM::Policy"));
  assert.ok(json.includes("dynamodb:GetItem") && json.includes("dynamodb:PutItem"));
});

test("local bundling falls back from python3 to python / py (Windows)", () => {
  assert.deepEqual(PYTHON_CANDIDATES, ["python3", "python", "py -3"]);
  const tried: string[] = [];
  const only = (ok: string) => (cmd: string) => { tried.push(cmd); return cmd === ok; };
  assert.equal(findPython(PYTHON_CANDIDATES, only("python3")), "python3");
  tried.length = 0;
  assert.equal(findPython(PYTHON_CANDIDATES, only("python")), "python");
  assert.deepEqual(tried, ["python3", "python"]);
  assert.equal(findPython(PYTHON_CANDIDATES, only("py -3")), "py -3");
  assert.equal(findPython(PYTHON_CANDIDATES, () => false), undefined); // -> Docker bundling
});
