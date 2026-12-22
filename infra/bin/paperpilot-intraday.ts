#!/usr/bin/env node
import * as cdk from "aws-cdk-lib";
import { IntradaySchedulesStack } from "../lib/intraday-schedules-stack";

new IntradaySchedulesStack(new cdk.App(), "PaperPilotIntradaySchedules", {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
});
