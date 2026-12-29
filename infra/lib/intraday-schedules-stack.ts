import * as cdk from "aws-cdk-lib";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as cwActions from "aws-cdk-lib/aws-cloudwatch-actions";
import * as iam from "aws-cdk-lib/aws-iam";
import * as scheduler from "aws-cdk-lib/aws-scheduler";
import * as sns from "aws-cdk-lib/aws-sns";
import * as subs from "aws-cdk-lib/aws-sns-subscriptions";
import * as sqs from "aws-cdk-lib/aws-sqs";
import { Construct } from "constructs";

const TZ = "America/New_York";
export const INTRADAY_SCHEDULE_GROUP = "paperpilot-intraday-paper";
const GROUP = INTRADAY_SCHEDULE_GROUP;
const SCHEDULES = [
  ["Scan", "45 9", "scan"],
  ["MonitorOpen", "46-59 9", "monitor"],
  ["MonitorMidday", "* 10-14", "monitor"],
  ["MonitorLate", "0-54 15", "monitor"],
  ["EarlyExit", "55 12", "exit"],
  ["RegularExit", "55 15", "exit"],
  ["EarlyFlatCheck", "10 13", "flat_check"],
  ["RegularFlatCheck", "10 16", "flat_check"],
  ["MissedScanCheck", "0 10", "missed_scan"],
] as const;
/** The fixed names of the intraday schedules, in their own group. */
export const INTRADAY_SCHEDULE_NAMES = SCHEDULES.map(([id]) => scheduleName(id));
/** Each intraday schedule's name, expression and worker mode, exactly as this stack defines them. */
export const INTRADAY_SCHEDULE_DEFS = SCHEDULES.map(([id, time, mode]) => ({
  name: scheduleName(id), expression: scheduleExpression(time), mode,
}));
export const INTRADAY_SCHEDULE_TZ = TZ;
/** The parameter that holds each schedule's ENABLED/DISABLED state, e.g. ScanState. */
export const INTRADAY_STATE_PARAMETERS = SCHEDULES.map(([id]) => ({ name: scheduleName(id), parameter: `${id}State` }));
/** The fixed part of every intraday schedule's event; mode is added per schedule. */
export const INTRADAY_EVENT_BASE = { workflow: "paperpilot-intraday-paper-v1", scheduled_at: "<aws.scheduler.scheduled-time>" };
/** No retries: a late trading event must not be replayed. */
export const INTRADAY_RETRY_POLICY = { maximumRetryAttempts: 0, maximumEventAgeInSeconds: 60 };
function scheduleName(id: string): string {
  return `paperpilot-intraday-${id.replace(/([a-z])([A-Z])/g, "$1-$2").toLowerCase()}`;
}
function scheduleExpression(time: string): string {
  return `cron(${time} ? * MON-FRI *)`;
}

export class IntradaySchedulesStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: cdk.StackProps = {}) {
    super(scope, id, props);

    // Explicitly require a published version of a dedicated same-account,
    // same-region paper worker. No ARN, alias, $LATEST, or daily worker allowed.
    const worker = new cdk.CfnParameter(this, "PaperWorkerName", {
      type: "String",
      allowedPattern: "paperpilot-intraday-paper(?:-[a-zA-Z0-9_-]{1,35})?",
      description: "Dedicated PP-5 Alpaca Paper Lambda function name.",
    });
    const version = new cdk.CfnParameter(this, "PaperWorkerVersion", {
      type: "String",
      allowedPattern: "[1-9][0-9]*",
      description: "Explicit published version of the reviewed PP-5 worker.",
    });
    const email = new cdk.CfnParameter(this, "AlertEmail", {
      type: "String",
      allowedPattern: "[^@\\s]+@[^@\\s]+\\.[^@\\s]+",
      description: "Address to confirm for schedule delivery alerts.",
    });
    // Each schedule's on/off state is a parameter, never a fixed value in the template.
    // The merge pipeline (scripts/ci_deploy.sh) reads every schedule's live state and
    // passes it back unchanged, so an update can move the worker version without
    // switching a schedule on or off. A deploy that leaves them out gets DISABLED,
    // as before. Turning a schedule on or off stays a person's step.
    const states = new Map<string, cdk.CfnParameter>();
    for (const [id] of SCHEDULES) {
      states.set(id, new cdk.CfnParameter(this, `${id}State`, {
        type: "String",
        allowedValues: ["ENABLED", "DISABLED"],
        default: "DISABLED",
        description: `State of ${scheduleName(id)}. Automatic deploys pass its current state back unchanged.`,
      }));
    }
    const workerArn = this.formatArn({
      service: "lambda",
      resource: "function",
      resourceName: `${worker.valueAsString}:${version.valueAsString}`,
      arnFormat: cdk.ArnFormat.COLON_RESOURCE_NAME,
    });
    // The role may invoke qualified ARNs of this one worker function. In IAM that also
    // matches aliases and $LATEST (the worker has no aliases); the schedules themselves
    // pin one numeric version (workerArn), and the pipeline checks every target is one.
    // Allowing the worker's versions here means the policy doesn't change when the pin
    // moves, so no run is refused between the policy update and the schedule update.
    const workerVersionsArn = this.formatArn({
      service: "lambda",
      resource: "function",
      resourceName: `${worker.valueAsString}:*`,
      arnFormat: cdk.ArnFormat.COLON_RESOURCE_NAME,
    });

    const group = new scheduler.CfnScheduleGroup(this, "ScheduleGroup", { name: GROUP });
    const role = new iam.Role(this, "SchedulerRole", {
      assumedBy: new iam.ServicePrincipal("scheduler.amazonaws.com", {
        conditions: {
          StringEquals: { "aws:SourceAccount": this.account },
          ArnEquals: { "aws:SourceArn": group.attrArn },
        },
      }),
    });
    const failures = new sqs.Queue(this, "DeliveryFailures", {
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      retentionPeriod: cdk.Duration.days(14),
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });
    const delivery = new iam.Policy(this, "ScheduleDelivery", {
      roles: [role],
      statements: [
        new iam.PolicyStatement({ actions: ["lambda:InvokeFunction"], resources: [workerVersionsArn] }),
        new iam.PolicyStatement({ actions: ["sqs:SendMessage"], resources: [failures.queueArn] }),
      ],
    });

    for (const [id, time, mode] of SCHEDULES) {
      const schedule = new scheduler.CfnSchedule(this, id, {
        groupName: group.ref,
        name: scheduleName(id),
        description: `PaperPilot Alpaca Paper ${mode}; the worker guards session and timing`,
        scheduleExpression: scheduleExpression(time),
        scheduleExpressionTimezone: TZ,
        flexibleTimeWindow: { mode: "OFF" },
        state: states.get(id)!.valueAsString,
        target: {
          arn: workerArn,
          roleArn: role.roleArn,
          input: JSON.stringify({
            workflow: INTRADAY_EVENT_BASE.workflow,
            mode,
            scheduled_at: INTRADAY_EVENT_BASE.scheduled_at,
          }),
          retryPolicy: INTRADAY_RETRY_POLICY,
          deadLetterConfig: { arn: failures.queueArn },
        },
      });
      schedule.node.addDependency(delivery);
    }

    const alerts = new sns.Topic(this, "DeliveryAlerts");
    alerts.addSubscription(new subs.EmailSubscription(email.valueAsString));
    const alarm = failures.metricApproximateNumberOfMessagesVisible({
      period: cdk.Duration.minutes(1),
      statistic: "Maximum",
    }).createAlarm(this, "SchedulerDeliveryFailed", {
      alarmDescription: "Intraday scheduler delivery failed. Investigate, do not replay an old trading event.",
      threshold: 1,
      evaluationPeriods: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    alarm.addAlarmAction(new cwActions.SnsAction(alerts));
    new cdk.CfnOutput(this, "IntradayScheduleGroup", { value: group.ref });
    new cdk.CfnOutput(this, "IntradayDeliveryQueue", { value: failures.queueUrl });
  }
}
