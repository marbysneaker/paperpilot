#!/usr/bin/env node
import * as cdk from "aws-cdk-lib";
import { IntradayWorkerStack } from "../lib/intraday-worker-stack";

// Deploys only the PP-5 worker (no schedules; PP-6 owns them, all disabled).
const app = new cdk.App();
const ctx = (k: string) => app.node.tryGetContext(k);
const num = (k: string) => (ctx(k) === undefined ? undefined : Number(ctx(k)));
new IntradayWorkerStack(app, "PaperPilotIntradayWorker", {
  notifyEmail: ctx("notifyEmail"),
  budget: num("budget"),
  lossLimit: num("lossLimit"),
  expectedAccount: ctx("expectedAccount"),
  skipReservedConcurrency: ctx("skipReservedConcurrency") === true || ctx("skipReservedConcurrency") === "true",
  // -c fallbackPick=off goes back to strict-only picks (default on for paper).
  fallbackPick: !(ctx("fallbackPick") === false || ["false", "off"].includes(String(ctx("fallbackPick")))),
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
});
