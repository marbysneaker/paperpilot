import * as cdk from "aws-cdk-lib";
import * as apigw from "aws-cdk-lib/aws-apigatewayv2";
import { HttpUserPoolAuthorizer } from "aws-cdk-lib/aws-apigatewayv2-authorizers";
import { HttpLambdaIntegration } from "aws-cdk-lib/aws-apigatewayv2-integrations";
import * as cloudfront from "aws-cdk-lib/aws-cloudfront";
import * as origins from "aws-cdk-lib/aws-cloudfront-origins";
import * as cognito from "aws-cdk-lib/aws-cognito";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as s3deploy from "aws-cdk-lib/aws-s3-deployment";
import * as fs from "node:fs";
import * as path from "node:path";
import { Construct } from "constructs";
import { KILL_SWITCH_PARAM, lambdaCode } from "./paperpilot-stack";
import { INTRADAY_KILL_SWITCH_PARAM } from "./intraday-worker-stack";

/**
 * Issue #17, v1: a private, read-only dashboard over what the bots already store.
 *
 * CloudFront + private S3 for the page, Cognito (one admin-created user, TOTP MFA
 * required, no self sign-up) for sign-in, an HTTP API with ONE GET route behind a
 * Cognito JWT authorizer, and one Lambda whose role may only read. This stack
 * changes nothing in the bot stacks: it takes their table names as plain strings.
 */

/** Every action the dashboard Lambda's own policies may allow. Anything else fails synth. */
export const DASHBOARD_ALLOWED_ACTIONS = [
  "dynamodb:GetItem",
  "dynamodb:Query",
  "ssm:GetParameter",
  "cloudwatch:DescribeAlarms",
];

/** Denied outright, whatever any other policy says: writes, secrets, invokes, schedules. */
export const DASHBOARD_DENIED_ACTIONS = [
  "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem",
  "dynamodb:TransactWriteItems", "dynamodb:DeleteTable", "dynamodb:UpdateTable",
  "ssm:PutParameter", "ssm:DeleteParameter", "ssm:DeleteParameters", "ssm:LabelParameterVersion",
  "secretsmanager:*",
  "lambda:InvokeFunction", "lambda:InvokeFunctionUrl", "lambda:UpdateFunctionCode", "lambda:UpdateFunctionConfiguration",
  "scheduler:*", "events:*",
  "sns:Publish",
  "cloudwatch:PutMetricData", "cloudwatch:SetAlarmState", "cloudwatch:PutMetricAlarm",
  "cloudwatch:DeleteAlarms", "cloudwatch:DisableAlarmActions",
];

export const DASHBOARD_ROUTE = "/api/dashboard";

/** The page files: web/dashboard at the repo root, from infra/lib (ts-node) or infra/dist/lib (compiled). */
export const PAGE_DIR = [path.resolve(__dirname, "..", "..", "web", "dashboard"),
  path.resolve(__dirname, "..", "..", "..", "web", "dashboard")].find(
  (dir) => fs.existsSync(path.join(dir, "index.html")),
) ?? (() => { throw new Error("cannot find web/dashboard next to infra/"); })();

export interface DashboardStackProps extends cdk.StackProps {
  /** The daily stack's audit table name (PaperPilot output TableName). */
  readonly dailyTableName: string;
  /** The intraday worker's state table name (PaperPilotIntradayWorker output TableName). */
  readonly intradayTableName: string;
  /** Globally unique prefix for the Cognito sign-in address, e.g. "paperpilot-marby". */
  readonly authDomainPrefix: string;
  /** Days the phone stays signed in before the app code is asked again. Default 30. */
  readonly signedInDays?: number;
}

export class DashboardStack extends cdk.Stack {
  public readonly fn: lambda.Function;

  constructor(scope: Construct, id: string, props: DashboardStackProps) {
    super(scope, id, props);
    for (const [name, v] of [["dailyTableName", props.dailyTableName], ["intradayTableName", props.intradayTableName]]) {
      if (typeof v !== "string" || !/^[A-Za-z0-9_.-]{3,255}$/.test(v)) {
        throw new Error(`${name} is required: the table name from the bot stack's TableName output`);
      }
    }
    if (typeof props.authDomainPrefix !== "string" || !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(props.authDomainPrefix)
      || /aws|amazon|cognito/.test(props.authDomainPrefix)) {
      throw new Error("authDomainPrefix is required: lowercase letters, digits and hyphens, without aws/amazon/cognito");
    }
    const signedInDays = props.signedInDays ?? 30;
    if (!Number.isInteger(signedInDays) || signedInDays < 1 || signedInDays > 3650) {
      throw new Error(`signedInDays must be a whole number of days from 1 to 3650, got ${signedInDays}`);
    }

    // ---------------------------------------------------------------- page hosting
    const site = new s3.Bucket(this, "Site", {
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      enforceSSL: true,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
    });

    // ---------------------------------------------------------------- reader Lambda
    const dailyTable = this.formatArn({ service: "dynamodb", resource: "table", resourceName: props.dailyTableName });
    const intradayTable = this.formatArn({ service: "dynamodb", resource: "table", resourceName: props.intradayTableName });
    const param = (name: string) => this.formatArn({ service: "ssm", resource: "parameter", resourceName: name.replace(/^\//, "") });

    const role = new iam.Role(this, "ReaderRole", {
      assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
      description: "PaperPilot dashboard: read-only",
      inlinePolicies: {
        ReadOnly: new iam.PolicyDocument({
          statements: [
            new iam.PolicyStatement({ actions: ["dynamodb:GetItem", "dynamodb:Query"], resources: [dailyTable, intradayTable] }),
            new iam.PolicyStatement({ actions: ["ssm:GetParameter"],
              resources: [param(KILL_SWITCH_PARAM), param(INTRADAY_KILL_SWITCH_PARAM)] }),
            new iam.PolicyStatement({ actions: ["cloudwatch:DescribeAlarms"], resources: ["*"] }),
            new iam.PolicyStatement({ effect: iam.Effect.DENY, actions: DASHBOARD_DENIED_ACTIONS, resources: ["*"] }),
          ],
        }),
      },
    });

    const logGroup = new logs.LogGroup(this, "ReaderLogs", {
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    // Logging is the only write the reader makes, and only to its own log group.
    role.attachInlinePolicy(new iam.Policy(this, "ReaderLogging", {
      statements: [new iam.PolicyStatement({
        actions: ["logs:CreateLogStream", "logs:PutLogEvents"],
        resources: [logGroup.logGroupArn, `${logGroup.logGroupArn}:*`],
      })],
    }));

    this.fn = new lambda.Function(this, "Reader", {
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: "paperpilot.dashboard.api.handler",
      code: lambdaCode(),
      role,
      timeout: cdk.Duration.seconds(10),
      memorySize: 256,
      description: "PaperPilot dashboard: read-only GET /api/dashboard",
      environment: {
        DAILY_TABLE: props.dailyTableName,
        INTRADAY_TABLE: props.intradayTableName,
        DAILY_KILL_SWITCH_PARAM: KILL_SWITCH_PARAM,
        INTRADAY_KILL_SWITCH_PARAM: INTRADAY_KILL_SWITCH_PARAM,
        ALARM_PREFIX: "PaperPilot",
        SESSIONS: "10",
      },
      logGroup,
    });

    // ---------------------------------------------------------------- CloudFront
    const distribution = new cloudfront.Distribution(this, "Cdn", {
      defaultRootObject: "index.html",
      priceClass: cloudfront.PriceClass.PRICE_CLASS_100,
      defaultBehavior: {
        origin: origins.S3BucketOrigin.withOriginAccessControl(site),
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
        allowedMethods: cloudfront.AllowedMethods.ALLOW_GET_HEAD,
        cachePolicy: cloudfront.CachePolicy.CACHING_DISABLED,
      },
    });
    const pageUrl = `https://${distribution.distributionDomainName}`;

    // ---------------------------------------------------------------- Cognito
    const userPool = new cognito.UserPool(this, "Users", {
      selfSignUpEnabled: false,
      signInAliases: { email: true },
      mfa: cognito.Mfa.REQUIRED,
      mfaSecondFactor: { sms: false, otp: true },
      accountRecovery: cognito.AccountRecovery.EMAIL_ONLY,
      passwordPolicy: { minLength: 12, requireLowercase: true, requireUppercase: true, requireDigits: true, requireSymbols: false },
      featurePlan: cognito.FeaturePlan.LITE,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });
    const domain = userPool.addDomain("SignIn", { cognitoDomain: { domainPrefix: props.authDomainPrefix } });
    const client = userPool.addClient("Page", {
      generateSecret: false,
      authFlows: {},
      preventUserExistenceErrors: true,
      supportedIdentityProviders: [cognito.UserPoolClientIdentityProvider.COGNITO],
      oAuth: {
        flows: { authorizationCodeGrant: true },
        scopes: [cognito.OAuthScope.OPENID, cognito.OAuthScope.EMAIL],
        callbackUrls: [`${pageUrl}/`],
        logoutUrls: [`${pageUrl}/`],
      },
      accessTokenValidity: cdk.Duration.hours(1),
      idTokenValidity: cdk.Duration.hours(1),
      refreshTokenValidity: cdk.Duration.days(signedInDays),
    });

    // ---------------------------------------------------------------- HTTP API (GET only)
    const api = new apigw.HttpApi(this, "Api", {
      description: "PaperPilot dashboard, read-only",
      corsPreflight: {
        allowOrigins: [pageUrl],
        allowMethods: [apigw.CorsHttpMethod.GET],
        allowHeaders: ["authorization"],
        maxAge: cdk.Duration.hours(1),
      },
      defaultAuthorizer: new HttpUserPoolAuthorizer("SignedIn", userPool, { userPoolClients: [client] }),
    });
    api.addRoutes({
      path: DASHBOARD_ROUTE,
      methods: [apigw.HttpMethod.GET],
      integration: new HttpLambdaIntegration("Read", this.fn),
    });
    // Keep a runaway refresh loop cheap: at most 2 requests a second on the default stage.
    const stage = api.defaultStage?.node.defaultChild as apigw.CfnStage;
    stage.defaultRouteSettings = { throttlingRateLimit: 2, throttlingBurstLimit: 5 };

    // ---------------------------------------------------------------- page files + config
    new s3deploy.BucketDeployment(this, "Page", {
      destinationBucket: site,
      sources: [
        s3deploy.Source.asset(PAGE_DIR),
        s3deploy.Source.jsonData("config.json", {
          apiUrl: api.apiEndpoint,
          authUrl: domain.baseUrl(),
          clientId: client.userPoolClientId,
          redirectUri: `${pageUrl}/`,
        }),
      ],
      distribution,
      distributionPaths: ["/*"],
    });

    // Read-only guard at synth time: the reader role's own policies may allow only
    // the read actions above (plus logging to its own log group), never anything else.
    this.node.addValidation({
      validate: () => {
        const errors: string[] = [];
        const actionsOf = (doc: any): Array<[string, string]> => {
          const out: Array<[string, string]> = [];
          for (const st of (doc?.Statement ?? [])) {
            for (const a of ([] as string[]).concat(st.Action ?? [])) out.push([st.Effect, a]);
          }
          return out;
        };
        const allowed = new Set([...DASHBOARD_ALLOWED_ACTIONS, "logs:CreateLogStream", "logs:PutLogEvents"]);
        const cfnRole = role.node.defaultChild as iam.CfnRole;
        const docs: any[] = (this.resolve(cfnRole.policies) ?? []).map((p: any) => p.policyDocument ?? p.PolicyDocument);
        const roleRef = JSON.stringify(this.resolve(role.roleName));
        for (const c of this.node.findAll()) {
          if (c instanceof iam.CfnPolicy) {
            const roles = JSON.stringify(this.resolve(c.roles) ?? []);
            if (roles.includes(roleRef)) docs.push(this.resolve(c.policyDocument));
          }
        }
        for (const doc of docs) {
          for (const [effect, action] of actionsOf(doc)) {
            if (effect === "Allow" && !allowed.has(action)) errors.push(`dashboard reader may not allow ${action}`);
          }
        }
        if ((this.resolve(cfnRole.managedPolicyArns) ?? []).length > 0) errors.push("dashboard reader takes no managed policies");
        return errors;
      },
    });

    new cdk.CfnOutput(this, "DashboardUrl", { value: `${pageUrl}/` });
    new cdk.CfnOutput(this, "UserPoolId", { value: userPool.userPoolId });
    new cdk.CfnOutput(this, "ApiUrl", { value: api.apiEndpoint });
  }
}
