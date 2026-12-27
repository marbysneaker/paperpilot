#!/usr/bin/env node
import * as cdk from "aws-cdk-lib";
import { DashboardStack } from "../lib/dashboard-stack";

// Issue #17: the read-only dashboard, its own stack. Deploy into the SAME account and
// region as the bots. It reads their tables and switches and changes none of them.
const app = new cdk.App();
const ctx = (k: string) => app.node.tryGetContext(k);
new DashboardStack(app, "PaperPilotDashboard", {
  dailyTableName: ctx("dailyTable"),
  intradayTableName: ctx("intradayTable"),
  authDomainPrefix: ctx("authDomainPrefix"),
  signedInDays: ctx("signedInDays") === undefined ? undefined : Number(ctx("signedInDays")),
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
});
