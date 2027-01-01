import * as cdk from "aws-cdk-lib";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as cwActions from "aws-cdk-lib/aws-cloudwatch-actions";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import * as scheduler from "aws-cdk-lib/aws-scheduler";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import * as sns from "aws-cdk-lib/aws-sns";
import * as subs from "aws-cdk-lib/aws-sns-subscriptions";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { execSync } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";
import { Construct } from "constructs";

/** The ONLY Alpaca endpoint this project may use. There is no live endpoint anywhere. */
export const PAPER_BASE_URL = "https://paper-api.alpaca.markets";
export const SECRET_NAME = "paperpilot/alpaca-paper";
export const FAILURE_ALERT_TABLE_NAME = "paperpilot-failure-alert-budget";
export const KILL_SWITCH_PARAM = "/paperpilot/kill-switch";
/** Signal cadences the Lambda understands (CADENCE env var). */
export const CADENCES = ["daily", "weekly"];
export const DEFAULT_CADENCE = "daily";
/**
 * After every session's close: weekdays 17:15 New York (after the 16:00 close and
 * any 13:00 early close). On an exchange holiday the Lambda finds the previous
 * session's run already done and does nothing. With the weekly cadence it acts
 * only after the week's last session.
 */
export const SCHEDULE = "cron(15 17 ? * MON-FRI *)";
/** Retry before the next open, every day 07:15 New York: skipped if the latest signal's run is done. */
export const RETRY_SCHEDULE = "cron(15 7 ? * * *)";
/** Pre-open check every trading day: alert if the latest signal's run hasn't finished before the open. */
export const CHECK_SCHEDULE = "cron(0 8 ? * MON-FRI *)";
export const SCHEDULE_TZ = "America/New_York";
/** Delivery retries for the daily schedules. */
export const DAILY_RETRY_POLICY = { maximumRetryAttempts: 2, maximumEventAgeInSeconds: 3600 };

// Repo root holding the Python package: infra/lib (ts-node) or infra/dist/lib (compiled).
const SOURCE_ROOT = [path.resolve(__dirname, "..", ".."), path.resolve(__dirname, "..", "..", "..")].find(
  (dir) => fs.existsSync(path.join(dir, "paperpilot", "aws_lambda.py"))
    && fs.existsSync(path.join(dir, "scripts", "download_spy.py")),
) ?? (() => { throw new Error("cannot find the paperpilot Python package next to infra/"); })();

export interface PaperPilotStackProps extends cdk.StackProps {
  /** Email address to subscribe to run results and alarms (confirm the email AWS sends). */
  readonly notifyEmail?: string;
  /** Maximum dollars any buy may spend. Default 500. */
  readonly budget?: number;
  /**
   * Leave out the reserved concurrency of 1 (the "never two runs at once" guard).
   * Only for new AWS accounts whose Lambda concurrency limit is 10, where AWS
   * refuses any reservation. Redeploy without it once the limit is raised.
   */
  readonly skipReservedConcurrency?: boolean;
  /** "daily" (default): signal on every session's close. "weekly": only on the week's last session. */
  readonly cadence?: string;
}

/**
 * Python commands tried, in order, for local bundling. Windows usually has
 * `python` or the `py` launcher but no `python3` (or only the Microsoft Store
 * stub, which exits with an error).
 */
export const PYTHON_CANDIDATES = ["python3", "python", "py -3"];

/** Default probe: does `cmd` run a Python 3 that has pip? Quiet, so stub errors don't clutter output. */
function pythonWorks(cmd: string): boolean {
  try {
    execSync(`${cmd} -c "import sys, pip; sys.exit(sys.version_info[0] != 3)"`, { stdio: "ignore" });
    return true;
  } catch {
    return false;
  }
}

/** The first candidate that is a working Python 3 with pip, or undefined. */
export function findPython(
  candidates: readonly string[] = PYTHON_CANDIDATES,
  works: (cmd: string) => boolean = pythonWorks,
): string | undefined {
  return candidates.find((cmd) => works(cmd));
}

/** Copies only the Python package + downloader, and vendors tzdata (no .env, data or tests). */
export function lambdaCode(): lambda.Code {
  const copyFiles = (out: string) => {
    fs.cpSync(path.join(SOURCE_ROOT, "paperpilot"), path.join(out, "paperpilot"), {
      recursive: true,
      filter: (src) => !src.includes("__pycache__"),
    });
    fs.mkdirSync(path.join(out, "scripts"), { recursive: true });
    fs.copyFileSync(path.join(SOURCE_ROOT, "scripts", "download_spy.py"), path.join(out, "scripts", "download_spy.py"));
  };
  return lambda.Code.fromAsset(SOURCE_ROOT, {
    assetHashType: cdk.AssetHashType.OUTPUT,
    bundling: {
      image: lambda.Runtime.PYTHON_3_13.bundlingImage,
      command: [
        "bash", "-c",
        "pip install --quiet --target /asset-output tzdata && cp -r paperpilot /asset-output/ && " +
          "mkdir -p /asset-output/scripts && cp scripts/download_spy.py /asset-output/scripts/",
      ],
      local: {
        tryBundle(outputDir: string): boolean {
          const python = findPython();
          if (python === undefined) {
            return false; // no local Python 3 with pip: fall back to Docker bundling
          }
          try {
            execSync(`${python} -m pip install --quiet --target "${outputDir}" tzdata`, { stdio: "inherit" });
          } catch {
            return false; // fall back to Docker bundling
          }
          copyFiles(outputDir);
          return true;
        },
      },
    },
  });
}

export class PaperPilotStack extends cdk.Stack {
  public readonly fn: lambda.Function;

  constructor(scope: Construct, id: string, props: PaperPilotStackProps = {}) {
    super(scope, id, props);
    const budget = props.budget ?? 500;
    if (!Number.isFinite(budget) || budget <= 0) {
      throw new Error(`budget must be a positive finite number, got ${budget}`);
    }
    const cadence = props.cadence ?? DEFAULT_CADENCE;
    if (!CADENCES.includes(cadence)) {
      throw new Error(`cadence must be one of ${CADENCES.join(", ")}, got ${cadence}`);
    }

    // Alpaca PAPER keys. Deployed with placeholders; the Lambda refuses to trade
    // until you put your real paper keys in (see README). Never commit keys.
    const secret = new secretsmanager.Secret(this, "AlpacaPaperKeys", {
      secretName: SECRET_NAME,
      description: "Alpaca PAPER trading API keys for PaperPilot (paper account only)",
      secretObjectValue: {
        APCA_API_KEY_ID: cdk.SecretValue.unsafePlainText("REPLACE_ME"),
        APCA_API_SECRET_KEY: cdk.SecretValue.unsafePlainText("REPLACE_ME"),
      },
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });

    // Kill switch: anything but "off" blocks every order. Starts "on" (blocked)
    // so nothing trades until you have checked the setup and switched it off.
    const killSwitch = new ssm.StringParameter(this, "KillSwitch", {
      parameterName: KILL_SWITCH_PARAM,
      stringValue: "on",
      description: "PaperPilot kill switch: 'off' allows paper orders; any other value blocks them",
    });

    const table = new dynamodb.Table(this, "AuditTable", {
      partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });

    // Shared failure-email reservations. Fixed name lets the independently
    // deployed intraday stack reference just this table without cross-stack exports.
    const failureBudget = new dynamodb.Table(this, "FailureAlertBudget", {
      tableName: FAILURE_ALERT_TABLE_NAME,
      partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: "expires_at",
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });
    const topic = new sns.Topic(this, "Notifications", { displayName: "PaperPilot" });
    if (props.notifyEmail) {
      topic.addSubscription(new subs.EmailSubscription(props.notifyEmail));
    }

    this.fn = new lambda.Function(this, "WeeklyPaperTrade", {
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: "paperpilot.aws_lambda.handler",
      code: lambdaCode(),
      timeout: cdk.Duration.minutes(3),
      memorySize: 512,
      // Never two runs at once (unless skipped for a low-limit new account).
      reservedConcurrentExecutions: props.skipReservedConcurrency ? undefined : 1,
      retryAttempts: 2,
      description: `PaperPilot ${cadence} 200-day rule -> at most one Alpaca PAPER order per signal`,
      environment: {
        APCA_API_BASE_URL: PAPER_BASE_URL,
        SECRET_ID: SECRET_NAME,
        KILL_SWITCH_PARAM: KILL_SWITCH_PARAM,
        TABLE_NAME: table.tableName,
        TOPIC_ARN: topic.topicArn,
        BUDGET: String(budget),
        CADENCE: cadence,
      },
      logGroup: new logs.LogGroup(this, "WeeklyPaperTradeLogs", {
        retention: logs.RetentionDays.THREE_MONTHS,
        removalPolicy: cdk.RemovalPolicy.DESTROY,
      }),
    });
    if (props.skipReservedConcurrency) {
      cdk.Annotations.of(this.fn).addWarningV2("paperpilot:no-reserved-concurrency",
        "Reserved concurrency is OFF: two runs could overlap. Keep the kill switch on and " +
          "redeploy without skipReservedConcurrency once your Lambda concurrency limit is raised.");
    }
    secret.grantRead(this.fn);
    killSwitch.grantRead(this.fn);
    table.grantReadWriteData(this.fn); // reads DAYDONE/WEEKDONE to skip finished signals
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ["dynamodb:GetItem", "dynamodb:PutItem"],
      resources: [failureBudget.tableArn],
    }));
    topic.grantPublish(this.fn);
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ["cloudwatch:PutMetricData"],
      resources: ["*"],
      conditions: { StringEquals: { "cloudwatch:namespace": "PaperPilot" } },
    }));

    // Paper-only guard at synth time: refuse to produce a template whose
    // function points anywhere but Alpaca's paper endpoint.
    this.node.addValidation({
      validate: () => {
        const cfn = this.fn.node.defaultChild as lambda.CfnFunction;
        const env = this.resolve(cfn.environment) ?? {};
        const vars = env.variables ?? env.Variables ?? {};
        const url = vars.APCA_API_BASE_URL;
        return url === PAPER_BASE_URL
          ? []
          : [`APCA_API_BASE_URL must be ${PAPER_BASE_URL} (paper trading only)`];
      },
    });

    const schedulerRole = new iam.Role(this, "SchedulerRole", {
      assumedBy: new iam.ServicePrincipal("scheduler.amazonaws.com"),
    });
    this.fn.grantInvoke(schedulerRole);
    const schedules: Array<[string, string, string, string]> = [
      ["AfterCloseSchedule", SCHEDULE, "trade",
        `Weekdays 17:15 New York, after every close; ${cadence} signal (holidays are no-ops)`],
      ["PreOpenRetrySchedule", RETRY_SCHEDULE, "trade",
        "Daily 07:15 New York retry before the next open; skipped if the signal run already finished"],
      ["PreOpenCheckSchedule", CHECK_SCHEDULE, "check",
        "Weekdays 08:00 New York; alerts if the latest signal run has not finished before the open"],
    ];
    for (const [id, expression, mode, description] of schedules) {
      new scheduler.CfnSchedule(this, id, {
        description,
        scheduleExpression: expression,
        scheduleExpressionTimezone: SCHEDULE_TZ,
        flexibleTimeWindow: { mode: "OFF" },
        state: "ENABLED",
        target: {
          arn: this.fn.functionArn,
          roleArn: schedulerRole.roleArn,
          input: JSON.stringify({ mode }),
          retryPolicy: DAILY_RETRY_POLICY,
        },
      });
    }

    const notify = new cwActions.SnsAction(topic);
    const errors = new cloudwatch.Alarm(this, "RunFailedAlarm", {
      alarmDescription: "PaperPilot Lambda raised an error",
      metric: this.fn.metricErrors({ period: cdk.Duration.hours(1), statistic: "Sum" }),
      threshold: 1,
      evaluationPeriods: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    const problem = new cloudwatch.Alarm(this, "RunProblemAlarm", {
      alarmDescription: "PaperPilot signal run did not finish cleanly (stale data, refusal, kill switch, error)",
      metric: new cloudwatch.Metric({
        namespace: "PaperPilot", metricName: "RunProblem", statistic: "Sum", period: cdk.Duration.hours(1),
      }),
      threshold: 1,
      evaluationPeriods: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    // The Lambda emits RunCompleted on every run, and the 07:15 retry runs every
    // day (weekends included); two UTC days without one means runs are being missed.
    const missed = new cloudwatch.Alarm(this, "MissedRunAlarm", {
      alarmDescription: "PaperPilot has not completed a scheduled run in 2 days",
      metric: new cloudwatch.Metric({
        namespace: "PaperPilot", metricName: "RunCompleted", statistic: "Sum", period: cdk.Duration.days(1),
      }),
      threshold: 1,
      evaluationPeriods: 2,
      datapointsToAlarm: 2,
      comparisonOperator: cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.BREACHING,
    });
    // Explicit per-signal check: the pre-open check found no finished run for the
    // latest signal (covers a skipped run that heartbeats would otherwise hide).
    const signalMissing = new cloudwatch.Alarm(this, "SignalMissingAlarm", {
      alarmDescription: "PaperPilot: the latest signal run has not finished and the targeted open is near",
      metric: new cloudwatch.Metric({
        namespace: "PaperPilot", metricName: "SignalRunMissing", statistic: "Sum", period: cdk.Duration.hours(1),
      }),
      threshold: 1,
      evaluationPeriods: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    for (const alarm of [errors, problem, missed, signalMissing]) {
      alarm.addAlarmAction(notify);
    }

    new cdk.CfnOutput(this, "FunctionName", { value: this.fn.functionName });
    new cdk.CfnOutput(this, "SecretName", { value: secret.secretName });
    new cdk.CfnOutput(this, "KillSwitchParameter", { value: killSwitch.parameterName });
    new cdk.CfnOutput(this, "TopicArn", { value: topic.topicArn });
    new cdk.CfnOutput(this, "TableName", { value: table.tableName });
  }
}
