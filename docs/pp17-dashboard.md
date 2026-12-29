# PP-17: private read-only dashboard (v1)

Issue #17. One phone-friendly page for the owner that shows what the bots already
store: the daily SPY bot's recent runs, each intraday session's scan, pick, fills and
P&L before fees, both kill switches (read live) and every `PaperPilot*` alarm.
Each intraday pick is tagged "strict pick" or "fallback pick" (the looser pick, on in paper
since Dec 29, 2026, shown in the warning colour), from the `pick_type` the worker saves; a
session that didn't record one shows no tag.

**Deploying:** the auto-deploy pipeline creates and updates this stack once its
`DASHBOARD_*` repository variables are set and `AUTO_DEPLOY=deploy` (see
"The dashboard stack" in `docs/auto-deploy.md`). Until those variables exist, merging
deploys nothing for the dashboard. The by-hand steps below still work.

## What it can and can't do

- One route, `GET /api/dashboard`, behind a Cognito JWT authorizer. No other method or route exists.
- The reader Lambda's role allows only `dynamodb:GetItem`/`Query` on the two bot tables,
  `ssm:GetParameter` on the two kill-switch names, `cloudwatch:DescribeAlarms`, and logging to its
  own log group. It explicitly denies table writes, `ssm:PutParameter`, `secretsmanager:*`,
  Lambda invokes and schedules. `cdk synth` fails if any other allow is added to that role.
- It never reads the Alpaca secret, so it has no route to the broker. P&L comes from the fills
  the worker records, before fees.
- An unreadable source shows as **unavailable**, never as zero. Errors return only their type,
  so AWS messages with account IDs or ARNs never reach the page.
- Sign-in: one user, created by an admin. Self sign-up is off and an authenticator-app code is
  required (no SMS). The phone stays signed in for 30 days by default (`signedInDays`).
- The page is static HTML and JavaScript (no build step), served from a private S3 bucket through
  CloudFront over HTTPS. It writes data with `textContent` only.

## Not in v1 (later phases)

- Cumulative P&L vs SPY and the research panel (phase 2).
- Per-stock no-pick reasons and near-misses: needs the #15 scan journal (`JOURNAL#<date>` in the
  intraday table; this reader can already query that table, so no new permission).
- The #16 AI daily note and the AWS cost panel (phase 3).

## Deploy by hand (optional; the pipeline can do it instead)

Same AWS account and region as the bots (US West, Oregon). Read the two table names from the
existing stacks' `TableName` outputs; nothing in those stacks changes.

```bash
cd infra
npm ci
npm test
npx cdk diff --app "npx ts-node --prefer-ts-exts bin/paperpilot-dashboard.ts" PaperPilotDashboard \
  -c dailyTable=<PaperPilot TableName output> -c intradayTable=<PaperPilotIntradayWorker TableName output> \
  -c authDomainPrefix=<unique lowercase prefix>
npx cdk deploy --app "npx ts-node --prefer-ts-exts bin/paperpilot-dashboard.ts" PaperPilotDashboard \
  -c dailyTable=... -c intradayTable=... -c authDomainPrefix=...
```

Then create the one user (use the `UserPoolId` output) and open `DashboardUrl` on the phone.
The first sign-in asks for a new password and sets up the authenticator app:

```bash
aws cognito-idp admin-create-user --user-pool-id <UserPoolId> --username <your email> \
  --user-attributes Name=email,Value=<your email> Name=email_verified,Value=true
```

Estimated cost is about $0.50 a month at ~20 page opens a day (see the issue #17 plan).
To remove it: `cdk destroy` this stack. The user pool is retained so the sign-in isn't lost by accident.
