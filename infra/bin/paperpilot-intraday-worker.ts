#!/usr/bin/env node
import * as cdk from "aws-cdk-lib";
import { IntradayWorkerStack } from "../lib/intraday-worker-stack";

// Deploys only the PP-5 worker (no schedules; PP-6 owns them, all disabled).
const app = new cdk.App();
const ctx = (k: string) => app.node.tryGetContext(k);
const num = (k: string) => (ctx(k) === undefined ? undefined : Number(ctx(k)));
/** undefined when absent; true for on/true, false for off/false; anything else refuses to synth. */
const onOff = (k: string): boolean | undefined => {
  const v = ctx(k);
  if (v === undefined) return undefined;
  const s = String(v).trim().toLowerCase();
  if (s === "on" || s === "true") return true;
  if (s === "off" || s === "false") return false;
  throw new Error(`-c ${k} must be on or off, got ${JSON.stringify(v)}`);
};
new IntradayWorkerStack(app, "PaperPilotIntradayWorker", {
  notifyEmail: ctx("notifyEmail"),
  budget: num("budget"),
  lossLimit: num("lossLimit"),
  expectedAccount: ctx("expectedAccount"),
  skipReservedConcurrency: ctx("skipReservedConcurrency") === true || ctx("skipReservedConcurrency") === "true",
  // Unset: no variable, the worker's code default applies (fallback on since Dec 29, 2026).
  // -c fallbackPick=off forces strict only; -c fallbackPick=on forces the fallback on.
  fallbackPick: onOff("fallbackPick"),
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
});
