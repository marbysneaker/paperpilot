import { test } from "node:test";
import * as assert from "node:assert/strict";
import * as cdk from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import * as lambda from "aws-cdk-lib/aws-lambda";
import {
  KILL_SWITCH_PARAM, PAPER_BASE_URL, PaperPilotStack, SCHEDULE, SCHEDULE_TZ, SECRET_NAME,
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

test("weekday schedule in New York time invokes the lambda", () => {
  const { template } = synth();
  template.hasResourceProperties("AWS::Scheduler::Schedule", {
    ScheduleExpression: SCHEDULE,
    ScheduleExpressionTimezone: SCHEDULE_TZ,
    State: "ENABLED",
    FlexibleTimeWindow: { Mode: "OFF" },
  });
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
  template.hasResourceProperties("AWS::SNS::Subscription", { Protocol: "email", Endpoint: "owner@example.com" });
  template.resourceCountIs("AWS::CloudWatch::Alarm", 3);
  template.hasResourceProperties("AWS::CloudWatch::Alarm", {
    MetricName: "RunCompleted", EvaluationPeriods: 4, TreatMissingData: "breaching",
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
