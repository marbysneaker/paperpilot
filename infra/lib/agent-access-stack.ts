import * as cdk from "aws-cdk-lib";
import * as budgets from "aws-cdk-lib/aws-budgets";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import * as fs from "node:fs";
import * as path from "node:path";
import { Construct } from "constructs";
import {
  CHECK_SCHEDULE, DAILY_RETRY_POLICY, KILL_SWITCH_PARAM, RETRY_SCHEDULE, SCHEDULE, SCHEDULE_TZ,
} from "./paperpilot-stack";
import { INTRADAY_KILL_SWITCH_PARAM, WORKER_NAME } from "./intraday-worker-stack";
import {
  INTRADAY_EVENT_BASE, INTRADAY_RETRY_POLICY, INTRADAY_SCHEDULE_DEFS, INTRADAY_SCHEDULE_GROUP, INTRADAY_SCHEDULE_NAMES,
  INTRADAY_SCHEDULE_TZ,
} from "./intraday-schedules-stack";

/**
 * A fenced-in AWS identity for a future local agent (an LLM on marby's desktop) that
 * looks after PaperPilot without a human in the loop, plus a monthly cost budget that
 * freezes that identity's credentials when actual spend reaches the limit. The freeze stops
 * the agent; it is not a spend cap, and it doesn't undo what the agent already changed.
 *
 * Who is who:
 *   - AGENT_USER_NAME: an IAM user with no password and no keys. Its only right is to
 *     assume the agent role. marby creates its access key by hand, for the desktop.
 *   - AGENT_ROLE_NAME: what the agent actually works as, in short sessions. It can read the
 *     PaperPilot stacks, and its ONLY write is invoking the operator. It has no raw AWS write.
 *   - OPERATOR_FUNCTION_NAME: a small Lambda (paperpilot/agent_operator) that makes one kind
 *     of change: turn one of the bots' existing schedules on or off. What each schedule is
 *     (mode, expression, target, role) comes from this stack, not the live schedule; any drift
 *     in the group is refused. Protection schedules (monitor, exit, flat check, missed scan,
 *     pre-open check) are never turned off; entry schedules (scan, trade) only go on while every
 *     protection schedule in their group is on; one change per schedule per 10 minutes; one
 *     request at a time (reserved concurrency 1); auto-delete always off. Bot code changes go
 *     through a reviewed PR and CI.
 *   - FREEZE_POLICY_NAME: deny-all. The budget action attaches it to both the user and the
 *     role when actual spend reaches 100% of the budget. Only a human detaches it.
 *
 * What the agent can never do, whatever else is added: IAM changes (so it can't raise
 * its own access or remove the freeze), STS, Secrets Manager, Organizations, account
 * or billing changes, writes to the kill switches, deleting tables or stacks, any
 * CloudFormation write, invoking any function but the operator, changing any function's
 * code, configuration or concurrency, or calling UpdateSchedule or PassRole itself.
 *
 * CI never deploys this stack (scripts/ci_deploy.sh doesn't list it). It is deployed by
 * hand: see docs/agent-access.md.
 */

export const AGENT_USER_NAME = "paperpilot-local-agent";
export const AGENT_ROLE_NAME = "PaperPilotLocalAgent";
export const FREEZE_POLICY_NAME = "PaperPilotLocalAgentFreeze";
export const OPERATOR_FUNCTION_NAME = "paperpilot-agent-operator";
/** The daily stack's schedules, in the order dailyScheduleNames lists them. */
export const DAILY_SCHEDULE_DEFS = [
  { label: "AfterCloseSchedule", expression: SCHEDULE, mode: "trade" },
  { label: "PreOpenRetrySchedule", expression: RETRY_SCHEDULE, mode: "trade" },
  { label: "PreOpenCheckSchedule", expression: CHECK_SCHEDULE, mode: "check" },
];
/** Each schedule changes at most once in this many seconds. */
export const OPERATOR_MIN_INTERVAL_SECONDS = 600;
/** The operator's code: paperpilot/agent_operator, from infra/lib (ts-node) or infra/dist/lib (compiled). */
export const OPERATOR_DIR = [path.resolve(__dirname, "..", "..", "paperpilot", "agent_operator"),
  path.resolve(__dirname, "..", "..", "..", "paperpilot", "agent_operator")].find(
  (dir) => fs.existsSync(path.join(dir, "handler.py")),
) ?? (() => { throw new Error("cannot find paperpilot/agent_operator next to infra/"); })();
export const BUDGET_NAME = "PaperPilotMonthly";
export const DEFAULT_MONTHLY_LIMIT_USD = 50;
/** Email alerts at these percentages of the monthly limit (actual spend). */
export const ALERT_PERCENTS = [80, 100];
/** The credential freeze runs when actual spend reaches this percentage. */
export const FREEZE_PERCENT = 100;

/** Every action the agent role's own policies may allow. Anything else fails synth. */
export const AGENT_ALLOWED_ACTIONS = [
  // CloudFormation: read only
  "cloudformation:DescribeStacks", "cloudformation:DescribeStackResource", "cloudformation:DescribeStackResources",
  "cloudformation:ListStackResources", "cloudformation:DescribeStackEvents", "cloudformation:GetTemplate",
  "cloudformation:GetTemplateSummary", "cloudformation:ListChangeSets", "cloudformation:DescribeChangeSet",
  "cloudformation:ListStacks",
  // Lambda: read both bots and the operator; invoke the operator, nothing else
  "lambda:ListFunctions", "lambda:GetFunction", "lambda:GetFunctionConfiguration", "lambda:ListVersionsByFunction",
  "lambda:ListAliases", "lambda:GetPolicy", "lambda:GetFunctionConcurrency", "lambda:GetFunctionEventInvokeConfig",
  "lambda:ListFunctionEventInvokeConfigs",
  "lambda:InvokeFunction",
  // EventBridge Scheduler: read only (changes go through the operator)
  "scheduler:ListSchedules", "scheduler:ListScheduleGroups", "scheduler:GetSchedule", "scheduler:GetScheduleGroup",
  // DynamoDB: read only, the two bot tables
  "dynamodb:DescribeTable", "dynamodb:GetItem", "dynamodb:BatchGetItem", "dynamodb:Query", "dynamodb:Scan",
  // Kill switches: read only
  "ssm:GetParameter", "ssm:GetParameterHistory",
  // CloudWatch alarms and metrics: read only
  "cloudwatch:DescribeAlarms", "cloudwatch:DescribeAlarmHistory", "cloudwatch:GetMetricData",
  "cloudwatch:GetMetricStatistics", "cloudwatch:ListMetrics",
  // CloudWatch Logs: read only, PaperPilot log groups
  "logs:DescribeLogGroups", "logs:DescribeLogStreams", "logs:GetLogEvents", "logs:FilterLogEvents",
  "logs:StartQuery", "logs:StopQuery", "logs:GetQueryResults",
];

/** Every action the operator's own role may allow. Anything else fails synth. */
export const OPERATOR_ALLOWED_ACTIONS = [
  "scheduler:GetSchedule", "scheduler:UpdateSchedule", "iam:PassRole",
  "logs:CreateLogStream", "logs:PutLogEvents",
];

/** Denied outright to both the agent and the operator, on every resource. */
export const BASE_DENIED_ACTIONS = [
  // IAM writes: no raising its own access, no removing the freeze. (PassRole is fenced separately.)
  "iam:Add*", "iam:Attach*", "iam:Change*", "iam:Create*", "iam:Deactivate*", "iam:Delete*", "iam:Detach*",
  "iam:Enable*", "iam:Put*", "iam:Remove*", "iam:Reset*", "iam:Resync*", "iam:Set*", "iam:Tag*", "iam:Untag*",
  "iam:Update*", "iam:Upload*",
  // No new credentials or role chaining (sts:GetCallerIdentity still works: no policy can block it)
  "sts:*",
  "secretsmanager:*",
  "organizations:*", "account:*",
  // Billing: no budget, payment or billing changes
  "budgets:*", "aws-portal:*", "billing:*", "payments:*", "purchase-orders:*", "tax:*", "ce:Create*",
  "ce:Delete*", "ce:Update*",
  // CloudFormation: no deploys, deletes or stack policy changes
  "cloudformation:Create*", "cloudformation:Update*", "cloudformation:Delete*", "cloudformation:Execute*",
  "cloudformation:Set*", "cloudformation:Import*", "cloudformation:Continue*", "cloudformation:Cancel*",
  "cloudformation:Rollback*", "cloudformation:Signal*",
  // DynamoDB: no deletes, no table changes, no item writes
  "dynamodb:DeleteTable", "dynamodb:UpdateTable", "dynamodb:DeleteBackup", "dynamodb:UpdateContinuousBackups",
  "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem",
  "dynamodb:TransactWriteItems", "dynamodb:PartiQLDelete", "dynamodb:PartiQLInsert", "dynamodb:PartiQLUpdate",
  // Lambda: no new or deleted functions, no invokes, no config, concurrency or access changes
  "lambda:CreateFunction", "lambda:DeleteFunction", "lambda:InvokeFunctionUrl",
  "lambda:InvokeAsync", "lambda:UpdateFunctionConfiguration", "lambda:PutFunctionConcurrency",
  "lambda:DeleteFunctionConcurrency", "lambda:AddPermission", "lambda:RemovePermission",
  "lambda:CreateFunctionUrlConfig", "lambda:UpdateFunctionUrlConfig", "lambda:DeleteFunctionUrlConfig",
  "lambda:CreateAlias", "lambda:UpdateAlias", "lambda:DeleteAlias", "lambda:CreateEventSourceMapping",
  "lambda:UpdateEventSourceMapping", "lambda:PutProvisionedConcurrencyConfig",
  // No new versions: the intraday schedules run a pinned version, switched only by the
  // reviewed schedules-stack deploy (its delivery role may invoke only that version).
  "lambda:PublishVersion", "lambda:PutFunctionEventInvokeConfig", "lambda:UpdateFunctionEventInvokeConfig",
  "lambda:DeleteFunctionEventInvokeConfig",
  // Scheduler: no new or deleted schedules or groups
  "scheduler:CreateSchedule", "scheduler:DeleteSchedule", "scheduler:CreateScheduleGroup",
  "scheduler:DeleteScheduleGroup", "scheduler:TagResource", "scheduler:UntagResource",
  // The watchdogs stay as they are: alarms, alerts, logs and the audit trail
  "cloudwatch:PutMetricAlarm", "cloudwatch:DeleteAlarms", "cloudwatch:SetAlarmState",
  "cloudwatch:DisableAlarmActions", "cloudwatch:PutCompositeAlarm",
  "sns:DeleteTopic", "sns:Unsubscribe", "sns:SetTopicAttributes", "sns:RemovePermission",
  "logs:DeleteLogGroup", "logs:DeleteLogStream", "logs:PutRetentionPolicy", "logs:DeleteRetentionPolicy",
  "cloudtrail:StopLogging", "cloudtrail:DeleteTrail", "cloudtrail:UpdateTrail", "cloudtrail:PutEventSelectors",
  // No function code changes by either: bot and operator code change only through a reviewed PR.
  "lambda:UpdateFunctionCode",
];

/** The agent: also no raw schedule writes and no PassRole. Its one write is invoking the operator. */
export const AGENT_DENIED_ACTIONS = [...BASE_DENIED_ACTIONS, "scheduler:UpdateSchedule", "iam:PassRole"];
/** The operator: also never invokes anything. */
export const OPERATOR_DENIED_ACTIONS = [...BASE_DENIED_ACTIONS, "lambda:InvokeFunction"];

/** Denied on the two kill-switch parameters: marby keeps them. */
export const KILL_SWITCH_DENIED_ACTIONS = [
  "ssm:PutParameter", "ssm:DeleteParameter", "ssm:DeleteParameters", "ssm:LabelParameterVersion",
  "ssm:UnlabelParameterVersion", "ssm:AddTagsToResource", "ssm:RemoveTagsFromResource",
];

export interface AgentAccessStackProps extends cdk.StackProps {
  /** Email for the budget alerts and the freeze notice (confirm the email AWS sends). Required. */
  readonly notifyEmail: string;
  /** The daily bot's function name (PaperPilot output FunctionName). Required. */
  readonly dailyFunctionName: string;
  /** The daily stack's audit table name (PaperPilot output TableName). Required. */
  readonly dailyTableName: string;
  /** The intraday worker's state table name (PaperPilotIntradayWorker output TableName). Required. */
  readonly intradayTableName: string;
  /**
   * The daily stack's three schedules, by name, in the default group, in this order:
   * AfterCloseSchedule, PreOpenRetrySchedule, PreOpenCheckSchedule. Required. A wrong order
   * fails closed: the operator sees the mode or expression differ and refuses every change.
   */
  readonly dailyScheduleNames: string[];
  /** The daily stack's scheduler role name (resource SchedulerRole in PaperPilot). Required. */
  readonly dailySchedulerRoleName: string;
  /** The intraday schedules stack's scheduler role name (PaperPilotIntradaySchedules). Required. */
  readonly intradaySchedulerRoleName: string;
  /** Monthly cost limit in US dollars, for the whole AWS account. Default 50. */
  readonly monthlyLimitUsd?: number;
  /**
   * For accounts whose Lambda concurrency limit refuses any reservation: deploy the operator
   * without reserved concurrency. It then answers "list" but refuses every change, because two
   * requests could pass its checks at once. Default false.
   */
  readonly skipOperatorReservedConcurrency?: boolean;
}

export class AgentAccessStack extends cdk.Stack {
  public readonly agentRole: iam.Role;
  public readonly agentUser: iam.User;
  public readonly freezePolicy: iam.ManagedPolicy;
  public readonly operator: lambda.Function;
  public readonly operatorRole: iam.Role;

  constructor(scope: Construct, id: string, props: AgentAccessStackProps) {
    super(scope, id, { terminationProtection: true, ...props });
    // Name limits: Lambda functions and IAM roles 64 characters, DynamoDB tables 255.
    const names: Array<[string, unknown, number]> = [["dailyFunctionName", props.dailyFunctionName, 64],
      ["dailyTableName", props.dailyTableName, 255], ["intradayTableName", props.intradayTableName, 255],
      ["dailySchedulerRoleName", props.dailySchedulerRoleName, 64],
      ["intradaySchedulerRoleName", props.intradaySchedulerRoleName, 64]];
    for (const [name, v, max] of names) {
      if (typeof v !== "string" || v.length < 3 || v.length > max || !/^[A-Za-z0-9_.-]+$/.test(v)) {
        throw new Error(`${name} is required: the name from the bot stack's outputs`);
      }
    }
    const daily = props.dailyScheduleNames;
    if (!Array.isArray(daily) || daily.length !== 3 || new Set(daily).size !== 3
      || !daily.every((n) => typeof n === "string" && /^[A-Za-z0-9_.-]{1,64}$/.test(n))) {
      throw new Error("dailyScheduleNames is required: the daily stack's three schedule names, comma-separated");
    }
    if (typeof props.notifyEmail !== "string" || !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(props.notifyEmail)) {
      throw new Error("notifyEmail is required: the budget alerts and the freeze notice go there");
    }
    const limit = props.monthlyLimitUsd ?? DEFAULT_MONTHLY_LIMIT_USD;
    if (!Number.isFinite(limit) || limit <= 0 || limit > 1000) {
      throw new Error(`monthlyLimitUsd must be more than 0 and at most 1000, got ${limit}`);
    }

    const arn = (service: string, resource: string, resourceName: string, sep?: cdk.ArnFormat) =>
      this.formatArn({ service, resource, resourceName, arnFormat: sep });
    const fnArn = (n: string) => arn("lambda", "function", n, cdk.ArnFormat.COLON_RESOURCE_NAME);
    const fnArns = [props.dailyFunctionName, WORKER_NAME, OPERATOR_FUNCTION_NAME]
      .flatMap((n) => [fnArn(n), `${fnArn(n)}:*`]);
    const operatorArn = fnArn(OPERATOR_FUNCTION_NAME);
    const tableArns = [props.dailyTableName, props.intradayTableName].flatMap((n) => {
      const a = arn("dynamodb", "table", n);
      return [a, `${a}/index/*`];
    });
    const killSwitchArns = [KILL_SWITCH_PARAM, INTRADAY_KILL_SWITCH_PARAM]
      .map((p) => arn("ssm", "parameter", p.replace(/^\//, "")));
    // The operator names each schedule exactly: the daily ones live in the default group with
    // CloudFormation-made names (passed in), the intraday ones in their own group with fixed names.
    const schedules = [...daily.map((name) => ({ group: "default", name })),
      ...INTRADAY_SCHEDULE_NAMES.map((name) => ({ group: INTRADAY_SCHEDULE_GROUP, name }))];
    const scheduleArns = schedules.map((x) => arn("scheduler", "schedule", `${x.group}/${x.name}`));
    const scheduleReadArns = [arn("scheduler", "schedule", "default/*"),
      arn("scheduler", "schedule", `${INTRADAY_SCHEDULE_GROUP}/*`),
      arn("scheduler", "schedule-group", "default"), arn("scheduler", "schedule-group", INTRADAY_SCHEDULE_GROUP)];
    const roleArn = (n: string) => `arn:${this.partition}:iam::${this.account}:role/${n}`;
    const schedulerRoleArns = [roleArn(props.dailySchedulerRoleName), roleArn(props.intradaySchedulerRoleName)];
    const stackArns = [arn("cloudformation", "stack", "PaperPilot*/*")];
    const logArns = [arn("logs", "log-group", "PaperPilot*", cdk.ArnFormat.COLON_RESOURCE_NAME),
      arn("logs", "log-group", "PaperPilot*:*", cdk.ArnFormat.COLON_RESOURCE_NAME)];

    // ---------------------------------------------------------------- the operator
    const operatorLogs = new logs.LogGroup(this, "OperatorLogs", {
      retention: logs.RetentionDays.THREE_MONTHS,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });
    this.operatorRole = new iam.Role(this, "OperatorRole", {
      description: "PaperPilot agent operator: turn the bots' existing schedules on or off only",
      assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
      inlinePolicies: {
        Operator: new iam.PolicyDocument({
          statements: [
            new iam.PolicyStatement({ sid: "BotSchedules", resources: scheduleArns,
              actions: ["scheduler:GetSchedule", "scheduler:UpdateSchedule"] }),
            new iam.PolicyStatement({ sid: "PassSchedulerRoles", resources: schedulerRoleArns, actions: ["iam:PassRole"],
              conditions: { StringEquals: { "iam:PassedToService": "scheduler.amazonaws.com" } } }),
            new iam.PolicyStatement({ sid: "OwnLogs", resources: [operatorLogs.logGroupArn, `${operatorLogs.logGroupArn}:*`],
              actions: ["logs:CreateLogStream", "logs:PutLogEvents"] }),
            new iam.PolicyStatement({ sid: "DenyOutright", effect: iam.Effect.DENY, resources: ["*"],
              actions: OPERATOR_DENIED_ACTIONS }),
            new iam.PolicyStatement({ sid: "DenyKillSwitchWrites", effect: iam.Effect.DENY, resources: killSwitchArns,
              actions: KILL_SWITCH_DENIED_ACTIONS }),
            new iam.PolicyStatement({ sid: "DenyOtherPassRole", effect: iam.Effect.DENY, actions: ["iam:PassRole"],
              notResources: schedulerRoleArns }),
            new iam.PolicyStatement({ sid: "DenyPassRoleElsewhere", effect: iam.Effect.DENY, actions: ["iam:PassRole"],
              resources: ["*"], conditions: { StringNotEquals: { "iam:PassedToService": "scheduler.amazonaws.com" } } }),
          ],
        }),
      },
    });
    // What each schedule is, as the reviewed stacks define it. The operator trusts only this.
    // Compact (shared values once per group) to stay well inside Lambda's 4 KB environment limit.
    const retry = (r: { maximumRetryAttempts: number; maximumEventAgeInSeconds: number }) =>
      ({ MaximumRetryAttempts: r.maximumRetryAttempts, MaximumEventAgeInSeconds: r.maximumEventAgeInSeconds });
    const pinned = [
      { group: "default", role_arn: schedulerRoleArns[0], target_arn: fnArn(props.dailyFunctionName),
        timezone: SCHEDULE_TZ, event: {}, flexible: { Mode: "OFF" }, retry: retry(DAILY_RETRY_POLICY),
        dead_letter: false,
        schedules: daily.map((name, i) => [name, DAILY_SCHEDULE_DEFS[i].mode, DAILY_SCHEDULE_DEFS[i].expression]) },
      { group: INTRADAY_SCHEDULE_GROUP, role_arn: schedulerRoleArns[1], target_function_arn: fnArn(WORKER_NAME),
        timezone: INTRADAY_SCHEDULE_TZ, event: INTRADAY_EVENT_BASE, flexible: { Mode: "OFF" },
        retry: retry(INTRADAY_RETRY_POLICY), dead_letter: true,
        schedules: INTRADAY_SCHEDULE_DEFS.map((d) => [d.name, d.mode, d.expression]) },
    ];
    const serialized = !props.skipOperatorReservedConcurrency;
    this.operator = new lambda.Function(this, "Operator", {
      functionName: OPERATOR_FUNCTION_NAME,
      description: "PaperPilot agent operator: the agent's only write; turns bot schedules on or off within fixed rules",
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: "handler.handler",
      code: lambda.Code.fromAsset(OPERATOR_DIR, { exclude: ["__pycache__", "*.pyc"] }),
      role: this.operatorRole,
      timeout: cdk.Duration.seconds(30),
      memorySize: 128,
      // One request at a time, so two requests can't both pass the checks before either writes.
      reservedConcurrentExecutions: serialized ? 1 : undefined,
      retryAttempts: 0,
      environment: {
        SCHEDULES: this.toJsonString(pinned),
        MIN_INTERVAL_SECONDS: String(OPERATOR_MIN_INTERVAL_SECONDS),
        SERIALIZED: serialized ? "true" : "false",
      },
      logGroup: operatorLogs,
    });

    // ---------------------------------------------------------------- the agent
    this.agentUser = new iam.User(this, "AgentUser", { userName: AGENT_USER_NAME });
    this.agentRole = new iam.Role(this, "AgentRole", {
      roleName: AGENT_ROLE_NAME,
      description: "PaperPilot local agent: read the stacks; its only write is invoking the operator",
      assumedBy: new iam.ArnPrincipal(this.agentUser.userArn),
      maxSessionDuration: cdk.Duration.hours(1),
      inlinePolicies: {
        PaperPilotAgent: new iam.PolicyDocument({
          statements: [
            new iam.PolicyStatement({ sid: "ReadStacks", resources: stackArns, actions: [
              "cloudformation:DescribeStacks", "cloudformation:DescribeStackResource",
              "cloudformation:DescribeStackResources", "cloudformation:ListStackResources",
              "cloudformation:DescribeStackEvents", "cloudformation:GetTemplate", "cloudformation:GetTemplateSummary",
              "cloudformation:ListChangeSets", "cloudformation:DescribeChangeSet"] }),
            new iam.PolicyStatement({ sid: "ListOnly", resources: ["*"], actions: [
              "cloudformation:ListStacks", "lambda:ListFunctions", "scheduler:ListSchedules",
              "scheduler:ListScheduleGroups", "cloudwatch:DescribeAlarms", "cloudwatch:DescribeAlarmHistory",
              "cloudwatch:GetMetricData", "cloudwatch:GetMetricStatistics", "cloudwatch:ListMetrics",
              "logs:DescribeLogGroups", "logs:GetQueryResults", "logs:StopQuery"] }),
            new iam.PolicyStatement({ sid: "ReadBots", resources: fnArns, actions: [
              "lambda:GetFunction", "lambda:GetFunctionConfiguration", "lambda:ListVersionsByFunction",
              "lambda:ListAliases", "lambda:GetPolicy", "lambda:GetFunctionConcurrency",
              "lambda:GetFunctionEventInvokeConfig", "lambda:ListFunctionEventInvokeConfigs"] }),
            // The agent's one write: ask the operator for a schedule change.
            new iam.PolicyStatement({ sid: "InvokeOperator", resources: [operatorArn],
              actions: ["lambda:InvokeFunction"] }),
            new iam.PolicyStatement({ sid: "ReadSchedules", resources: scheduleReadArns,
              actions: ["scheduler:GetSchedule", "scheduler:GetScheduleGroup"] }),
            new iam.PolicyStatement({ sid: "ReadBotTables", resources: tableArns, actions: [
              "dynamodb:DescribeTable", "dynamodb:GetItem", "dynamodb:BatchGetItem", "dynamodb:Query", "dynamodb:Scan"] }),
            new iam.PolicyStatement({ sid: "ReadKillSwitches", resources: killSwitchArns,
              actions: ["ssm:GetParameter", "ssm:GetParameterHistory"] }),
            new iam.PolicyStatement({ sid: "ReadLogs", resources: logArns, actions: [
              "logs:DescribeLogStreams", "logs:GetLogEvents", "logs:FilterLogEvents", "logs:StartQuery"] }),
            new iam.PolicyStatement({ sid: "DenyOutright", effect: iam.Effect.DENY, resources: ["*"],
              actions: AGENT_DENIED_ACTIONS }),
            new iam.PolicyStatement({ sid: "DenyInvokeExceptOperator", effect: iam.Effect.DENY,
              actions: ["lambda:InvokeFunction"], notResources: [operatorArn] }),
            new iam.PolicyStatement({ sid: "DenyKillSwitchWrites", effect: iam.Effect.DENY, resources: killSwitchArns,
              actions: KILL_SWITCH_DENIED_ACTIONS }),
          ],
        }),
      },
    });
    // The user's one right: start an agent-role session. Its keys are made by hand.
    this.agentUser.attachInlinePolicy(new iam.Policy(this, "AgentUserAssumeRole", {
      statements: [new iam.PolicyStatement({ actions: ["sts:AssumeRole"], resources: [this.agentRole.roleArn] })],
    }));

    // ---------------------------------------------------------------- the freeze
    this.freezePolicy = new iam.ManagedPolicy(this, "FreezePolicy", {
      managedPolicyName: FREEZE_POLICY_NAME,
      description: "Attached by the PaperPilot budget action: freezes the local agent's credentials",
      statements: [new iam.PolicyStatement({ sid: "FreezeEverything", effect: iam.Effect.DENY,
        actions: ["*"], resources: ["*"] })],
    });

    const budgetsRole = new iam.Role(this, "BudgetActionRole", {
      description: "Lets AWS Budgets attach the freeze policy to the local agent, and nothing else",
      assumedBy: new iam.ServicePrincipal("budgets.amazonaws.com", {
        conditions: { StringEquals: { "aws:SourceAccount": this.account } },
      }),
      inlinePolicies: {
        AttachFreezeOnly: new iam.PolicyDocument({
          statements: [
            new iam.PolicyStatement({ actions: ["iam:AttachRolePolicy", "iam:DetachRolePolicy"],
              resources: [this.agentRole.roleArn],
              conditions: { ArnEquals: { "iam:PolicyARN": this.freezePolicy.managedPolicyArn } } }),
            new iam.PolicyStatement({ actions: ["iam:AttachUserPolicy", "iam:DetachUserPolicy"],
              resources: [this.agentUser.userArn],
              conditions: { ArnEquals: { "iam:PolicyARN": this.freezePolicy.managedPolicyArn } } }),
          ],
        }),
      },
    });

    const email = [{ subscriptionType: "EMAIL", address: props.notifyEmail }];
    const budget = new budgets.CfnBudget(this, "MonthlyBudget", {
      budget: {
        budgetName: BUDGET_NAME,
        budgetType: "COST",
        timeUnit: "MONTHLY",
        budgetLimit: { amount: limit, unit: "USD" },
      },
      notificationsWithSubscribers: ALERT_PERCENTS.map((pct) => ({
        notification: { notificationType: "ACTUAL", comparisonOperator: "GREATER_THAN", threshold: pct,
          thresholdType: "PERCENTAGE" },
        subscribers: email,
      })),
    });

    const action = new budgets.CfnBudgetsAction(this, "FreezeAgentAction", {
      budgetName: BUDGET_NAME,
      actionType: "APPLY_IAM_POLICY",
      notificationType: "ACTUAL",
      actionThreshold: { type: "PERCENTAGE", value: FREEZE_PERCENT },
      approvalModel: "AUTOMATIC",
      executionRoleArn: budgetsRole.roleArn,
      definition: { iamActionDefinition: {
        policyArn: this.freezePolicy.managedPolicyArn,
        roles: [this.agentRole.roleName],
        users: [this.agentUser.userName],
      } },
      subscribers: [{ type: "EMAIL", address: props.notifyEmail }],
    });
    action.addDependency(budget);

    // Least-privilege guard at synth time: the agent's and the operator's own policies may allow
    // only the actions on their lists, never NotAction/NotResource, and neither takes a managed
    // policy (the freeze is attached by AWS Budgets at run time, not here).
    this.node.addValidation({
      validate: () => {
        const errors: string[] = [];
        const guard = (role: iam.Role, list: string[], label: string) => {
          const allowed = new Set(list);
          const cfnRole = role.node.defaultChild as iam.CfnRole;
          const docs: any[] = (this.resolve(cfnRole.policies) ?? []).map((p: any) => p.policyDocument ?? p.PolicyDocument);
          const roleRef = JSON.stringify(this.resolve(role.roleName));
          for (const c of this.node.findAll()) {
            if (c instanceof iam.CfnPolicy && JSON.stringify(this.resolve(c.roles) ?? []).includes(roleRef)) {
              docs.push(this.resolve(c.policyDocument));
            }
          }
          for (const doc of docs) {
            for (const st of (doc?.Statement ?? [])) {
              if (st.Effect !== "Allow") continue;
              if (st.NotAction !== undefined || st.NotResource !== undefined) errors.push(`${label} may not allow NotAction or NotResource`);
              for (const a of ([] as string[]).concat(st.Action ?? [])) {
                if (!allowed.has(a)) errors.push(`${label} may not allow ${a}`);
              }
            }
          }
          if ((this.resolve(cfnRole.managedPolicyArns) ?? []).length > 0) errors.push(`${label} takes no managed policies`);
        };
        guard(this.agentRole, AGENT_ALLOWED_ACTIONS, "agent role");
        guard(this.operatorRole, OPERATOR_ALLOWED_ACTIONS, "operator role");
        return errors;
      },
    });

    new cdk.CfnOutput(this, "AgentUserName", { value: this.agentUser.userName });
    new cdk.CfnOutput(this, "AgentRoleArn", { value: this.agentRole.roleArn });
    new cdk.CfnOutput(this, "FreezePolicyArn", { value: this.freezePolicy.managedPolicyArn });
    new cdk.CfnOutput(this, "BudgetName", { value: BUDGET_NAME });
    new cdk.CfnOutput(this, "OperatorFunctionName", { value: this.operator.functionName });
  }
}
