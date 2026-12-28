# Local agent access and the $50 budget freeze

Stack: `PaperPilotAgentAccess` (`infra/lib/agent-access-stack.ts`, app `infra/bin/paperpilot-agent-access.ts`).

It gives a future local agent (a model on marby's desktop) a fenced-in AWS identity that
can look after PaperPilot without a human in the loop, and a monthly cost budget that
freezes that identity when actual spend reaches the limit.

CI never deploys this stack: `scripts/ci_deploy.sh` doesn't list it, and the CloudFormation
role CI uses can't create IAM anyway. It is deployed by hand, once, by marby.

## What it creates

| Resource | Name | What it does |
|---|---|---|
| IAM user | `paperpilot-local-agent` | No password, no keys. Its one right is `sts:AssumeRole` on the agent role. marby makes its access key by hand for the desktop. |
| IAM role | `PaperPilotLocalAgent` | What the agent works as, in sessions of at most 1 hour. Trusts only that user. |
| Managed policy | `PaperPilotLocalAgentFreeze` | Deny everything. Not attached until the budget action runs. |
| IAM role | (generated) | Lets AWS Budgets attach or detach that one policy on that one user and role, nothing else. |
| Budget | `PaperPilotMonthly` | $50 a month, actual cost, **for the whole AWS account**. Emails at 80% and 100%. |
| Budget action | (generated) | At 100% of actual spend, attaches the freeze policy to the agent role and user, automatically, and emails. |

Why a user plus a role rather than one user with a policy: the agent's working credentials
are short-lived role sessions, the long-lived key on the desktop can do nothing but start a
session, and the freeze lands on both. A deny attached to the role applies to sessions that
are already open, so a running agent is stopped on its next call.

## What the agent can do

- **Read:** the PaperPilot stacks (`PaperPilot*`), the two bots' Lambda functions, the bots'
  schedules, the two bot tables, the two kill switches, CloudWatch alarms and metrics, and
  the `PaperPilot*` log groups.
- **Change:** the two bots' Lambda **code** (`UpdateFunctionCode`, `PublishVersion`), the
  worker's per-version retry settings, and the bots' **existing** schedules (`UpdateSchedule`).
  `UpdateSchedule` needs `iam:PassRole`, so the role may pass only the two existing scheduler
  roles, and only to the Scheduler service.

## What it can never do

Denied outright, whatever else is attached later: IAM writes (so it can't raise its own
access or detach the freeze), all of STS, Secrets Manager, Organizations, account settings,
budgets and billing, every CloudFormation write (no deploys, no stack deletes), table deletes
or changes and item writes, creating or deleting functions or schedules, **invoking** a bot,
changing a bot's configuration (environment, role, timeout), concurrency, aliases or
permissions, changing alarms, alert subscriptions, log retention or CloudTrail, and any write
to `/paperpilot/kill-switch` or `/paperpilot/intraday/kill-switch`.

A synth-time check fails the build if anyone adds an allowed action to the agent role that
isn't on `AGENT_ALLOWED_ACTIONS`, or attaches a managed policy to it.

## Things to know

- **Budgets data lags.** AWS refreshes cost data a few times a day, so spend can pass $50
  for several hours before the freeze runs. The tight permissions above are what cover that
  gap: the agent can't create new resources that cost money.
- **Account-wide.** The budget counts every cost in the account, not just PaperPilot's.
- **Code rights are real rights.** New code runs as the bot's own role, which can read the
  Alpaca paper keys and place paper orders, and it can ignore the kill switch. The kill
  switch only stops code that checks it. marby's stop that the agent can't undo: set the
  bot's reserved concurrency to 0 (the agent is denied concurrency changes), or disable the
  schedules by hand and attach the freeze policy.
- **Drift.** The agent's code changes aren't in CloudFormation. The next CI deploy puts the
  repository's code back, which is what we want: changes the agent makes should also go
  through a PR.
- **Daily schedule names.** The daily schedules live in the default group with names
  CloudFormation made. The policy assumes they start with `PaperPilot-`. Check with
  `aws scheduler list-schedules --group-name default` after deploying; if they don't, the
  agent simply can't update them until the pattern is fixed.
- **Not included:** flipping the kill switches when the budget trips, and a CloudTrail trail.
  Both are possible follow-ups.

## Deploy (marby, by hand, admin credentials, same account and region as the bots)

```bash
cd infra
npx cdk deploy PaperPilotAgentAccess \
  --app "npx ts-node --prefer-ts-exts bin/paperpilot-agent-access.ts" \
  -c notifyEmail=YOUR_ALERT_EMAIL \
  -c dailyFunction=PAPERPILOT_FUNCTION_NAME \
  -c dailyTable=PAPERPILOT_TABLE_NAME \
  -c intradayTable=INTRADAY_TABLE_NAME
```

Take the names from the outputs: `PaperPilot` → `FunctionName` and `TableName`,
`PaperPilotIntradayWorker` → `TableName`. Add `-c monthlyLimit=75` for another limit.
Confirm the email AWS sends.

Then, in IAM, open the user `paperpilot-local-agent` and create its access key. The desktop
uses it only to assume `PaperPilotLocalAgent` (an AWS CLI profile with `role_arn` and
`source_profile` does this). Keep the key out of chats and the repo.

## After a freeze

The agent is stopped until a human lifts it. In the Budgets console, open
`PaperPilotMonthly` → **Actions** and reverse the action, or detach
`PaperPilotLocalAgentFreeze` from the user and role in IAM. The budget resets each month,
but the freeze stays until someone reverses it.
