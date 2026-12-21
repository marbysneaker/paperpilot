#!/usr/bin/env node
import * as cdk from "aws-cdk-lib";
import { PaperPilotStack } from "../lib/paperpilot-stack";

const app = new cdk.App();
const budget = app.node.tryGetContext("budget");
// Temporary, for new accounts limited to 10 concurrent Lambdas:
//   cdk deploy -c skipReservedConcurrency=true
const skip = app.node.tryGetContext("skipReservedConcurrency");
// Optional: cdk deploy -c cadence=weekly   (default: daily)
const cadence = app.node.tryGetContext("cadence");
new PaperPilotStack(app, "PaperPilot", {
  // Optional: cdk deploy -c notifyEmail=you@example.com
  notifyEmail: app.node.tryGetContext("notifyEmail"),
  budget: budget === undefined ? undefined : Number(budget),
  skipReservedConcurrency: skip === true || skip === "true",
  cadence: cadence === undefined ? undefined : String(cadence),
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
});
