#!/usr/bin/env node
import * as cdk from "aws-cdk-lib";
import { PaperPilotStack } from "../lib/paperpilot-stack";

const app = new cdk.App();
const budget = app.node.tryGetContext("budget");
new PaperPilotStack(app, "PaperPilot", {
  // Optional: cdk deploy -c notifyEmail=you@example.com
  notifyEmail: app.node.tryGetContext("notifyEmail"),
  budget: budget === undefined ? undefined : Number(budget),
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
});
