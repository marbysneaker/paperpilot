import { test } from "node:test";
import * as assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";
import * as cdk from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { INTRADAY_KILL_SWITCH_PARAM, IntradayWorkerStack, WORKER_NAME } from "../lib/intraday-worker-stack";
import { PAPER_BASE_URL, SECRET_NAME } from "../lib/paperpilot-stack";

function synth(props: Record<string, unknown> = {}) {
  const app = new cdk.App({ context: { "aws:cdk:bundling-stacks": [] } });
  return Template.fromStack(new IntradayWorkerStack(app, "Test", props as any));
}

test("worker is the paper-only function PP-6 expects, with $500 / $25 limits", () => {
  const t = synth();
  t.hasResourceProperties("AWS::Lambda::Function", {
    FunctionName: WORKER_NAME,
    Handler: "paperpilot.intraday.aws_worker.handler",
    Timeout: 55,
    ReservedConcurrentExecutions: 1,
    Environment: { Variables: Match.objectLike({
      APCA_API_BASE_URL: PAPER_BASE_URL, BUDGET: "500", LOSS_LIMIT: "25",
      KILL_SWITCH_PARAM: INTRADAY_KILL_SWITCH_PARAM, SECRET_ID: SECRET_NAME,
    }) },
  });
  const vars = (Object.values(t.findResources("AWS::Lambda::Function"))[0] as any).Properties.Environment.Variables;
  assert.ok(!("EXPECTED_ACCOUNT" in vars));
  assert.match(WORKER_NAME, /^paperpilot-intraday-paper(?:-[a-zA-Z0-9_-]{1,35})?$/);
  const json = JSON.stringify(t.toJSON());
  assert.ok(!json.includes("://api.alpaca.markets"));
});

test("leftover expectedAccount context is ignored and does not enter the Lambda environment", () => {
  const t = synth({ expectedAccount: "PA0TEST000" });
  const vars = (Object.values(t.findResources("AWS::Lambda::Function"))[0] as any).Properties.Environment.Variables;
  assert.ok(!("EXPECTED_ACCOUNT" in vars));
});

test("fallback pick: no variable unless fallbackPick is set, on/off when set, bad values refused", () => {
  const vars = (t: Template) => (Object.values(t.findResources("AWS::Lambda::Function"))[0] as any)
    .Properties.Environment.Variables;
  assert.ok(!("FALLBACK_PICK" in vars(synth())));
  assert.equal(vars(synth({ fallbackPick: false })).FALLBACK_PICK, "off");
  assert.equal(vars(synth({ fallbackPick: true })).FALLBACK_PICK, "on");
  for (const bad of ["on", "yes", 1, null]) {
    assert.throws(() => synth({ fallbackPick: bad }), /fallbackPick must be true or false/);
  }
});

test("kill switch starts on and nothing schedules the worker", () => {
  const t = synth();
  t.hasResourceProperties("AWS::SSM::Parameter", { Name: INTRADAY_KILL_SWITCH_PARAM, Value: "on" });
  t.resourceCountIs("AWS::Scheduler::Schedule", 0);
  t.resourceCountIs("AWS::Events::Rule", 0);
  t.resourceCountIs("AWS::SecretsManager::Secret", 0);
});

test("published version, no async retries, 60 s event age, failures to encrypted SQS", () => {
  const t = synth();
  t.resourceCountIs("AWS::Lambda::Version", 1);
  const configs = Object.values(t.findResources("AWS::Lambda::EventInvokeConfig")).map((r: any) => r.Properties);
  assert.ok(configs.length >= 1);
  for (const c of configs) {
    assert.equal(c.MaximumRetryAttempts, 0);
    assert.equal(c.MaximumEventAgeInSeconds, 60);
    const queues = Object.keys(t.findResources("AWS::SQS::Queue"));
    assert.equal(queues.length, 1);
    assert.deepEqual(c.DestinationConfig.OnFailure.Destination, { "Fn::GetAtt": [queues[0], "Arn"] });
  }
  assert.ok(configs.some((c) => c.Qualifier && c.Qualifier["Fn::GetAtt"]));
});

test("execution failure queue is private, retained, and has an independent alarm", () => {
  const t = synth();
  t.hasResourceProperties("AWS::SQS::Queue", {
    SqsManagedSseEnabled: true, MessageRetentionPeriod: 1209600,
  });
  t.hasResourceProperties("AWS::CloudWatch::Alarm", {
    Namespace: "AWS/SQS", MetricName: "ApproximateNumberOfMessagesVisible", AlarmActions: Match.anyValue(),
  });
  t.resourceCountIs("AWS::Lambda::EventSourceMapping", 0);
  t.hasResourceProperties("AWS::IAM::Policy", { PolicyDocument: { Statement: Match.arrayWith([
    Match.objectLike({ Action: ["dynamodb:GetItem", "dynamodb:PutItem"], Effect: "Allow",
      Resource: Match.anyValue() }),
  ]) } });
  assert.ok(JSON.stringify(t.toJSON()).includes("paperpilot-failure-alert-budget"));
});

test("failure alarms notify", () => {
  const t = synth();
  for (const name of ["WorkerProblem", "ScanMissing", "FlatCheckExposure", "EventRejected"]) {
    t.hasResourceProperties("AWS::CloudWatch::Alarm", {
      MetricName: name, Namespace: "PaperPilotIntraday", AlarmActions: Match.anyValue(),
    });
  }
  t.hasResourceProperties("AWS::CloudWatch::Alarm", { MetricName: "Errors", AlarmActions: Match.anyValue() });
});

test("limits are validated", () => {
  assert.throws(() => synth({ lossLimit: 0 }));
  assert.throws(() => synth({ budget: 20, lossLimit: 25 }));
  const t = synth({ skipReservedConcurrency: true });
  const fn: any = Object.values(t.findResources("AWS::Lambda::Function"))[0];
  assert.equal(fn.Properties.ReservedConcurrentExecutions, undefined);
});

test("scanner heartbeat alarm is exactly the one the deploy guard allows", () => {
  // Named like the real stack, so the logical ID and path metadata match what deploys.
  const app = new cdk.App({ context: { "aws:cdk:bundling-stacks": [] } });
  const stack = new IntradayWorkerStack(app, "PaperPilotIntradayWorker", {});
  const resources = Template.fromStack(stack).toJSON().Resources;
  // infra/test compiles to infra/dist/test, so the repo root is three levels up.
  const fixture = JSON.parse(fs.readFileSync(
    path.join(__dirname, "..", "..", "..", "tests", "fixtures", "heartbeat_alarm.json"), "utf8"));
  // Template.fromStack leaves out CDK's path metadata; `cdk synth` adds exactly fixture.Metadata.
  const { Metadata, ...shape } = fixture;
  assert.deepEqual(resources.ScheduleHeartbeatAlarm8852FF3C, shape);
  assert.deepEqual(Metadata, { "aws:cdk:path": "PaperPilotIntradayWorker/ScheduleHeartbeatAlarm/Resource" });
  const topic = Object.entries(resources).find(([, r]: any) => r.Type === "AWS::SNS::Topic")![0];
  assert.deepEqual(fixture.Properties.AlarmActions, [{ Ref: topic }]);
});
