import { test } from "node:test";
import * as assert from "node:assert/strict";
import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import { Match, Template } from "aws-cdk-lib/assertions";
import { DASHBOARD_ALLOWED_ACTIONS, DASHBOARD_ROUTE, DashboardStack } from "../lib/dashboard-stack";

const PROPS = { dailyTableName: "PaperPilot-AuditTable-TEST", intradayTableName: "PaperPilotIntradayWorker-StateTable-TEST",
  authDomainPrefix: "paperpilot-test" };

function stack(props: Record<string, unknown> = {}) {
  const app = new cdk.App({ context: { "aws:cdk:bundling-stacks": [] } });
  return new DashboardStack(app, "Test", { ...PROPS, ...props } as any);
}
const synth = (props: Record<string, unknown> = {}) => Template.fromStack(stack(props));

function readerStatements(t: Template): any[] {
  const roles = t.findResources("AWS::IAM::Role", { Properties: { Description: "PaperPilot dashboard: read-only" } });
  assert.equal(Object.keys(roles).length, 1);
  const [id, role] = Object.entries(roles)[0] as [string, any];
  const out = (role.Properties.Policies ?? []).flatMap((p: any) => p.PolicyDocument.Statement);
  for (const p of Object.values(t.findResources("AWS::IAM::Policy")) as any[]) {
    if (JSON.stringify(p.Properties.Roles).includes(id)) out.push(...p.Properties.PolicyDocument.Statement);
  }
  return out;
}

test("reader role allows only reads, denies writes, secrets, invokes and schedules", () => {
  const statements = readerStatements(synth());
  const allows = statements.filter((s) => s.Effect === "Allow").flatMap((s) => ([] as string[]).concat(s.Action));
  for (const a of allows) {
    assert.ok([...DASHBOARD_ALLOWED_ACTIONS, "logs:CreateLogStream", "logs:PutLogEvents"].includes(a), a);
  }
  const denies = statements.filter((s) => s.Effect === "Deny").flatMap((s) => ([] as string[]).concat(s.Action));
  for (const a of ["dynamodb:PutItem", "ssm:PutParameter", "secretsmanager:*", "lambda:InvokeFunction", "scheduler:*"]) {
    assert.ok(denies.includes(a), a);
  }
  assert.ok(!JSON.stringify(statements).includes("paperpilot/alpaca-paper"));
});

test("synth refuses a write permission added to the reader", () => {
  const s = stack();
  (s.fn.role as iam.Role).addToPolicy(new iam.PolicyStatement({ actions: ["ssm:PutParameter"], resources: ["*"] }));
  assert.throws(() => cdk.App.of(s)!.synth(), /may not allow ssm:PutParameter/);
});

test("the API has one GET route and it requires a Cognito sign-in", () => {
  const t = synth();
  const routes = Object.values(t.findResources("AWS::ApiGatewayV2::Route")).map((r: any) => r.Properties);
  const real = routes.filter((r) => !String(r.RouteKey).startsWith("OPTIONS"));
  assert.deepEqual(real.map((r) => r.RouteKey), [`GET ${DASHBOARD_ROUTE}`]);
  for (const r of real) assert.equal(r.AuthorizationType, "JWT");
  t.hasResourceProperties("AWS::ApiGatewayV2::Api", { CorsConfiguration: Match.objectLike({ AllowMethods: ["GET"] }) });
});

test("one admin-made user, authenticator MFA required, no SMS, no self sign-up", () => {
  const t = synth();
  t.hasResourceProperties("AWS::Cognito::UserPool", {
    MfaConfiguration: "ON",
    EnabledMfas: ["SOFTWARE_TOKEN_MFA"],
    AdminCreateUserConfig: { AllowAdminCreateUserOnly: true },
  });
  t.hasResourceProperties("AWS::Cognito::UserPoolClient", {
    GenerateSecret: false,
    AllowedOAuthFlows: ["code"],
    RefreshTokenValidity: 43200, // 30 days, in minutes
  });
});

test("page bucket is private and served only through CloudFront over HTTPS", () => {
  const t = synth();
  t.hasResourceProperties("AWS::S3::Bucket", {
    PublicAccessBlockConfiguration: { BlockPublicAcls: true, BlockPublicPolicy: true, IgnorePublicAcls: true, RestrictPublicBuckets: true },
  });
  t.hasResourceProperties("AWS::CloudFront::Distribution", { DistributionConfig: Match.objectLike({
    DefaultCacheBehavior: Match.objectLike({ ViewerProtocolPolicy: "redirect-to-https", AllowedMethods: ["GET", "HEAD"] }),
  }) });
  t.resourceCountIs("AWS::CloudFront::OriginAccessControl", 1);
});

test("nothing in the stack schedules, trades or creates bot resources", () => {
  const t = synth();
  for (const type of ["AWS::Scheduler::Schedule", "AWS::Events::Rule", "AWS::SSM::Parameter",
    "AWS::DynamoDB::Table", "AWS::SecretsManager::Secret", "AWS::SNS::Topic"]) {
    t.resourceCountIs(type, 0);
  }
  assert.ok(!JSON.stringify(t.toJSON()).includes("alpaca.markets"));
});

test("bad inputs are refused", () => {
  assert.throws(() => stack({ dailyTableName: undefined }), /dailyTableName is required/);
  assert.throws(() => stack({ authDomainPrefix: "PaperPilot" }), /authDomainPrefix/);
  assert.throws(() => stack({ signedInDays: 0 }), /signedInDays/);
});
