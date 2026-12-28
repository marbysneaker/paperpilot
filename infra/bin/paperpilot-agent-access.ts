#!/usr/bin/env node
import * as cdk from "aws-cdk-lib";
import { AgentAccessStack } from "../lib/agent-access-stack";

// The local agent's fenced-in role and the monthly budget that freezes it. Deploy by hand
// into the SAME account and region as the bots (see docs/agent-access.md); CI never deploys it.
const app = new cdk.App();
const ctx = (k: string) => app.node.tryGetContext(k);
new AgentAccessStack(app, "PaperPilotAgentAccess", {
  notifyEmail: ctx("notifyEmail"),
  dailyFunctionName: ctx("dailyFunction"),
  dailyTableName: ctx("dailyTable"),
  intradayTableName: ctx("intradayTable"),
  // Comma-separated: the PaperPilot stack's three schedule names (default group).
  dailyScheduleNames: ctx("dailySchedules") === undefined ? undefined as any
    : String(ctx("dailySchedules")).split(",").map((n) => n.trim()).filter((n) => n !== ""),
  dailySchedulerRoleName: ctx("dailySchedulerRole"),
  intradaySchedulerRoleName: ctx("intradaySchedulerRole"),
  monthlyLimitUsd: ctx("monthlyLimit") === undefined ? undefined : Number(ctx("monthlyLimit")),
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
});
