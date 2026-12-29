import { test } from "node:test";
import * as assert from "node:assert/strict";
import * as cdk from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { INTRADAY_STATE_PARAMETERS, IntradaySchedulesStack } from "../lib/intraday-schedules-stack";

function synth(): Template {
  return Template.fromStack(new IntradaySchedulesStack(new cdk.App(), "Test"));
}

test("every intraday schedule starts disabled with 60s delivery age and no retry", () => {
  const template = synth();
  template.resourceCountIs("AWS::Scheduler::Schedule", 9);
  const { Parameters } = template.toJSON();
  const stateOf = new Map(INTRADAY_STATE_PARAMETERS.map(({ name, parameter }) => [name, parameter]));
  const props = Object.values(template.findResources("AWS::Scheduler::Schedule"))
    .map(({ Properties }) => Properties);
  for (const p of props) {
    // The state is the schedule's own parameter, which defaults to DISABLED.
    const parameter = stateOf.get(p.Name)!;
    assert.deepEqual(p.State, { Ref: parameter });
    assert.equal(Parameters[parameter].Default, "DISABLED");
    assert.equal(p.ScheduleExpressionTimezone, "America/New_York");
    assert.deepEqual(p.FlexibleTimeWindow, { Mode: "OFF" });
    assert.deepEqual(p.Target.RetryPolicy, { MaximumEventAgeInSeconds: 60, MaximumRetryAttempts: 0 });
    assert.ok(p.Target.DeadLetterConfig.Arn);
    assert.deepEqual(p.Target.Arn, props[0].Target.Arn);
    const event = JSON.parse(p.Target.Input);
    assert.equal(event.workflow, "paperpilot-intraday-paper-v1");
    assert.equal(event.scheduled_at, "<aws.scheduler.scheduled-time>");
  }
});

test("schedule covers the scan, monitor and both clock times for exits and checks", () => {
  const template = synth();
  for (const [time, mode] of [
    ["45 9", "scan"], ["46-59 9", "monitor"], ["* 10-14", "monitor"], ["0-54 15", "monitor"],
    ["55 12", "exit"], ["55 15", "exit"], ["10 13", "flat_check"], ["10 16", "flat_check"],
    ["0 10", "missed_scan"],
  ]) {
    template.hasResourceProperties("AWS::Scheduler::Schedule", {
      ScheduleExpression: `cron(${time} ? * MON-FRI *)`,
      Target: Match.objectLike({ Input: JSON.stringify({
        workflow: "paperpilot-intraday-paper-v1", mode, scheduled_at: "<aws.scheduler.scheduled-time>",
      }) }),
    });
  }
});

test("stack cannot default to the daily worker or to a mutable Lambda alias", () => {
  const template = synth();
  const { Parameters } = template.toJSON();
  for (const name of ["PaperWorkerName", "PaperWorkerVersion", "AlertEmail"]) {
    assert.equal(Parameters[name].Default, undefined);
  }
  const name = new RegExp(`^${Parameters.PaperWorkerName.AllowedPattern}$`);
  const version = new RegExp(`^${Parameters.PaperWorkerVersion.AllowedPattern}$`);
  assert.ok(name.test("paperpilot-intraday-paper-v1"));
  for (const value of ["PaperPilot-WeeklyPaperTrade", "paperpilot-intraday-paper:*", "arn:aws:lambda:us-west-2:123456789012:function:paperpilot-intraday-paper"]) {
    assert.ok(!name.test(value));
  }
  assert.ok(version.test("42"));
  for (const value of ["0", "*", "$LATEST", "prod", "1:2"]) assert.ok(!version.test(value));
  template.resourceCountIs("AWS::Lambda::Function", 0);
  template.resourceCountIs("AWS::SSM::Parameter", 0);
  template.resourceCountIs("AWS::SecretsManager::Secret", 0);
});

test("scheduler role is confined to its group, worker version and delivery queue", () => {
  const template = synth();
  const [{ Properties: { Target } }] = Object.values(template.findResources("AWS::Scheduler::Schedule"));
  // The target pins one version: ...:function:<PaperWorkerName>:<PaperWorkerVersion>.
  const parts = Target.Arn["Fn::Join"][1];
  assert.deepEqual(parts.slice(-3), [{ Ref: "PaperWorkerName" }, ":", { Ref: "PaperWorkerVersion" }]);
  // The role may invoke that one function's published versions, and no other function.
  const workerVersions = { "Fn::Join": ["", [...parts.slice(0, -2), ":*"]] };
  const [{ Properties: { AssumeRolePolicyDocument } }] = Object.values(template.findResources("AWS::IAM::Role"));
  const [trust] = AssumeRolePolicyDocument.Statement;
  assert.deepEqual(trust.Principal, { Service: "scheduler.amazonaws.com" });
  assert.deepEqual(trust.Condition.StringEquals["aws:SourceAccount"], { Ref: "AWS::AccountId" });
  const [group] = Object.keys(template.findResources("AWS::Scheduler::ScheduleGroup"));
  assert.deepEqual(trust.Condition.ArnEquals["aws:SourceArn"], { "Fn::GetAtt": [group, "Arn"] });
  template.hasResourceProperties("AWS::IAM::Policy", {
    PolicyDocument: { Statement: Match.arrayWith([
      { Action: "lambda:InvokeFunction", Effect: "Allow", Resource: workerVersions },
      { Action: "sqs:SendMessage", Effect: "Allow", Resource: Target.DeadLetterConfig.Arn },
    ]) },
  });
  template.hasResourceProperties("AWS::SQS::Queue", { SqsManagedSseEnabled: true, MessageRetentionPeriod: 1209600 });
  template.hasResourceProperties("AWS::CloudWatch::Alarm", {
    MetricName: "ApproximateNumberOfMessagesVisible",
    AlarmActions: Match.anyValue(),
  });
});

test("each schedule has its own state parameter, ENABLED or DISABLED only", () => {
  const template = synth();
  const { Parameters } = template.toJSON();
  assert.equal(INTRADAY_STATE_PARAMETERS.length, 9);
  assert.equal(new Set(INTRADAY_STATE_PARAMETERS.map(({ parameter }) => parameter)).size, 9);
  for (const { name, parameter } of INTRADAY_STATE_PARAMETERS) {
    assert.deepEqual(Parameters[parameter].AllowedValues, ["ENABLED", "DISABLED"]);
    assert.equal(Parameters[parameter].Default, "DISABLED");
    template.hasResourceProperties("AWS::Scheduler::Schedule", { Name: name, State: { Ref: parameter } });
  }
  assert.equal(INTRADAY_STATE_PARAMETERS[0].parameter, "ScanState");
  assert.equal(INTRADAY_STATE_PARAMETERS[0].name, "paperpilot-intraday-scan");
});
