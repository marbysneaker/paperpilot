import * as cdk from "aws-cdk-lib";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as cwActions from "aws-cdk-lib/aws-cloudwatch-actions";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as destinations from "aws-cdk-lib/aws-lambda-destinations";
import * as logs from "aws-cdk-lib/aws-logs";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import * as sns from "aws-cdk-lib/aws-sns";
import * as subs from "aws-cdk-lib/aws-sns-subscriptions";
import * as ssm from "aws-cdk-lib/aws-ssm";
import * as sqs from "aws-cdk-lib/aws-sqs";
import { Construct } from "constructs";
import { lambdaCode, PAPER_BASE_URL, SECRET_NAME, FAILURE_ALERT_TABLE_NAME } from "./paperpilot-stack";

/** Matches PP-6's PaperWorkerName pattern (paperpilot-intraday-paper, optional suffix). */
export const WORKER_NAME = "paperpilot-intraday-paper";
export const INTRADAY_KILL_SWITCH_PARAM = "/paperpilot/intraday/kill-switch";
export const METRIC_NAMESPACE = "PaperPilotIntraday";
/** UTC: Monday is DAY 1; hours 15-19 UTC are 10:00-14:59 New York in winter, 11:00-15:59 in summer. */
export const SCHEDULE_HEARTBEAT_EXPRESSION =
  "IF(DAY(FILL(invocations, 0)) < 6 AND HOUR(FILL(invocations, 0)) >= 15 AND HOUR(FILL(invocations, 0)) <= 19, " +
  "FILL(invocations, 0), 1)";

export interface IntradayWorkerStackProps extends cdk.StackProps {
  readonly notifyEmail?: string;
  /** Dollars the strategy may use. Default 500. */
  readonly budget?: number;
  /** Planned loss per day (stop-out after costs). Default 25. */
  readonly lossLimit?: number;
  /** Secrets Manager secret with the paper keys and EXPECTED_ACCOUNT. Default: the daily stack's paperpilot/alpaca-paper. */
  readonly secretName?: string;
  /** Low-limit new accounts only: no reserved concurrency (the DynamoDB session lock still serialises runs). */
  readonly skipReservedConcurrency?: boolean;
  /**
   * On days the strict scan finds nothing, take the top-ranked symbol by the looser fallback scan
   * (tagged "fallback"). Left unset, no variable is added and the worker uses its code default
   * (PAPER_FALLBACK_DEFAULT, on since Dec 29, 2026), so a code-only deploy leaves the configuration as before.
   * true adds FALLBACK_PICK=on and false adds FALLBACK_PICK=off (strict only); either is a configuration change.
   */
  readonly fallbackPick?: boolean;
}

export class IntradayWorkerStack extends cdk.Stack {
  public readonly fn: lambda.Function;

  constructor(scope: Construct, id: string, props: IntradayWorkerStackProps) {
    super(scope, id, props);
    const budget = props.budget ?? 500;
    const lossLimit = props.lossLimit ?? 25;
    for (const [name, v] of [["budget", budget], ["lossLimit", lossLimit]] as const) {
      if (!Number.isFinite(v) || v <= 0) throw new Error(`${name} must be a positive finite number, got ${v}`);
    }
    if (lossLimit > budget) throw new Error("lossLimit cannot exceed budget");
    if (props.fallbackPick !== undefined && typeof props.fallbackPick !== "boolean") {
      throw new Error(`fallbackPick must be true or false, got ${JSON.stringify(props.fallbackPick)}`);
    }

    const secret = secretsmanager.Secret.fromSecretNameV2(this, "AlpacaPaperKeys", props.secretName ?? SECRET_NAME);
    // Blocks new entries unless exactly "off". Starts "on": nothing is bought until you switch it off.
    const killSwitch = new ssm.StringParameter(this, "KillSwitch", {
      parameterName: INTRADAY_KILL_SWITCH_PARAM,
      stringValue: "on",
      description: "PaperPilot intraday: 'off' allows new paper entries; any other value blocks them (exits still run)",
    });
    const table = new dynamodb.Table(this, "StateTable", {
      partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });
    const topic = new sns.Topic(this, "Notifications", { displayName: "PaperPilot intraday" });
    if (props.notifyEmail) topic.addSubscription(new subs.EmailSubscription(props.notifyEmail));

    const failureBudget = dynamodb.Table.fromTableName(this, "FailureAlertBudget", FAILURE_ALERT_TABLE_NAME);
    // An async failure destination to email SNS bypasses the application cap.
    // Retain raw failure evidence in a private encrypted queue instead; no replay
    // consumer and no per-message notification. Existing independent alarms stay.
    const failures = new sqs.Queue(this, "WorkerExecutionFailures", {
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      retentionPeriod: cdk.Duration.days(14),
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });
    const asyncOptions = {
      retryAttempts: 0,                        // never replay a trading minute
      maxEventAge: cdk.Duration.seconds(60),
      onFailure: new destinations.SqsDestination(failures),
    };
    this.fn = new lambda.Function(this, "Worker", {
      functionName: WORKER_NAME,
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: "paperpilot.intraday.aws_worker.handler",
      code: lambdaCode(),
      timeout: cdk.Duration.seconds(55),
      memorySize: 512,
      reservedConcurrentExecutions: props.skipReservedConcurrency ? undefined : 1,
      ...asyncOptions,
      currentVersionOptions: { ...asyncOptions, removalPolicy: cdk.RemovalPolicy.RETAIN },
      description: "PaperPilot intraday opening-range breakout: Alpaca PAPER only, one trade a day, flat by the close",
      environment: {
        APCA_API_BASE_URL: PAPER_BASE_URL,
        SECRET_ID: secret.secretName,
        KILL_SWITCH_PARAM: INTRADAY_KILL_SWITCH_PARAM,
        TABLE_NAME: table.tableName,
        TOPIC_ARN: topic.topicArn,
        BUDGET: String(budget),
        LOSS_LIMIT: String(lossLimit),
        DATA_FEED: "iex",
        ...(props.fallbackPick === undefined ? {} : { FALLBACK_PICK: props.fallbackPick ? "on" : "off" }),
      },
      logGroup: new logs.LogGroup(this, "WorkerLogs", {
        retention: logs.RetentionDays.THREE_MONTHS,
        removalPolicy: cdk.RemovalPolicy.DESTROY,
      }),
    });
    if (props.skipReservedConcurrency) {
      cdk.Annotations.of(this.fn).addWarningV2("paperpilot:no-reserved-concurrency",
        "Reserved concurrency is OFF; the DynamoDB session lock serialises overlapping minutes.");
    }
    // Checkov CKV_AWS_45 (secrets in a Lambda's environment) flags this function on
    // GitHub's runner only. Its environment holds names and limits, never keys or the
    // paper account number: those stay in Secrets Manager. Skipped for this one
    // resource; the check still blocks every other function. Template metadata only.
    (this.fn.node.defaultChild as lambda.CfnFunction).addMetadata("checkov", {
      skip: [{ id: "CKV_AWS_45", comment: "Environment holds no keys; keys and the expected paper account are read from Secrets Manager at runtime" }],
    });

    // Published version for PP-6's PaperWorkerVersion parameter.
    const version = this.fn.currentVersion;

    secret.grantRead(this.fn);
    killSwitch.grantRead(this.fn);
    table.grantReadWriteData(this.fn);
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ["dynamodb:GetItem", "dynamodb:PutItem"],
      resources: [failureBudget.tableArn],
    }));
    topic.grantPublish(this.fn);
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ["cloudwatch:PutMetricData"],
      resources: ["*"],
      conditions: { StringEquals: { "cloudwatch:namespace": METRIC_NAMESPACE } },
    }));

    this.node.addValidation({
      validate: () => {
        const cfn = this.fn.node.defaultChild as lambda.CfnFunction;
        const env = this.resolve(cfn.environment) ?? {};
        const vars = env.variables ?? env.Variables ?? {};
        return vars.APCA_API_BASE_URL === PAPER_BASE_URL
          ? [] : [`APCA_API_BASE_URL must be ${PAPER_BASE_URL} (paper trading only)`];
      },
    });

    const notify = new cwActions.SnsAction(topic);
    const alarm = (id: string, description: string, metric: cloudwatch.IMetric) => {
      new cloudwatch.Alarm(this, id, {
        alarmDescription: description, metric, threshold: 1, evaluationPeriods: 1,
        comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      }).addAlarmAction(notify);
    };
    const minute = cdk.Duration.minutes(1);
    const m = (name: string) => new cloudwatch.Metric({
      namespace: METRIC_NAMESPACE, metricName: name, statistic: "Sum", period: minute,
    });
    alarm("WorkerErrorsAlarm", "PaperPilot intraday worker raised an error", this.fn.metricErrors({ period: minute, statistic: "Sum" }));
    alarm("WorkerThrottlesAlarm", "PaperPilot intraday worker was throttled (a minute may have been skipped)", this.fn.metricThrottles({ period: minute, statistic: "Sum" }));
    alarm("WorkerProblemAlarm", "PaperPilot intraday run needs attention", m("WorkerProblem"));
    alarm("ScanMissingAlarm", "PaperPilot intraday: no 09:45 scan recorded", m("ScanMissing"));
    alarm("FlatCheckExposureAlarm", "PaperPilot intraday: strategy exposure left after the close", m("FlatCheckExposure"));
    alarm("EventRejectedAlarm", "PaperPilot intraday: an event was rejected (stale, wrong time or wrong schema)", m("EventRejected"));
    // One transition alarm, not one email per failed invocation.
    alarm("WorkerExecutionFailureQueueAlarm", "PaperPilot worker execution failures are retained; inspect, never replay",
      failures.metricApproximateNumberOfMessagesVisible({ period: minute, statistic: "Maximum" }));

    // Heartbeat: the PP-6 schedules invoke the worker every minute from 09:45 to 15:55 New York on
    // every weekday, holidays included (the worker itself skips non-sessions), so 15:00 to 19:59 UTC
    // on any weekday always has invocations, in winter and summer time. If two of those hours in a
    // row have none, the schedules have stopped (disabled, deleted, or delivery broken) and nothing
    // else would say so: ScanMissing is raised by a scheduled run itself. Weekends and the other
    // hours count as fine (1). FILL makes an hour with no invocations a 0 rather than no data.
    // An alarm can't trade; the deploy guard allows exactly this alarm (scripts/ci_deploy_guard.py).
    new cloudwatch.Alarm(this, "ScheduleHeartbeatAlarm", {
      alarmDescription: "PaperPilot intraday: the scanner schedules stopped invoking the worker " +
        "(no runs in two market hours in a row on a weekday)",
      metric: new cloudwatch.MathExpression({
        expression: SCHEDULE_HEARTBEAT_EXPRESSION,
        usingMetrics: { invocations: this.fn.metricInvocations({ period: cdk.Duration.hours(1), statistic: "Sum" }) },
        period: cdk.Duration.hours(1),
        label: "Worker invocations in market hours (1 outside them)",
      }),
      threshold: 1,
      evaluationPeriods: 2,
      datapointsToAlarm: 2,
      comparisonOperator: cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.BREACHING,
    }).addAlarmAction(notify);

    new cdk.CfnOutput(this, "PaperWorkerName", { value: this.fn.functionName });
    new cdk.CfnOutput(this, "PaperWorkerVersion", { value: version.version });
    new cdk.CfnOutput(this, "KillSwitchParameter", { value: killSwitch.parameterName });
    new cdk.CfnOutput(this, "TopicArn", { value: topic.topicArn });
    new cdk.CfnOutput(this, "TableName", { value: table.tableName });
  }
}
