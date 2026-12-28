# Local agent access and the $50 credential freeze

Stack: `PaperPilotAgentAccess` (`infra/lib/agent-access-stack.ts`, app `infra/bin/paperpilot-agent-access.ts`).

It gives a future local agent (a model on marby's desktop) a fenced-in AWS identity that
can look after PaperPilot without a human in the loop, and a monthly cost budget that
freezes that identity's credentials when actual spend reaches the limit.

**The freeze is not a spend cap.** It stops the agent from making any more AWS calls. It
does not undo code or schedule changes the agent already made, and it does not stop the bots
or anything else in the account from spending.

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
| Budget action | (generated) | At 100% of actual spend, attaches the freeze policy to the agent role and user, automatically, and emails. A credential freeze, not a spend cap. |

Why a user plus a role rather than one user with a policy: the agent's working credentials
are short-lived role sessions, the long-lived key on the desktop can do nothing but start a
session, and the freeze lands on both. A deny attached to the role applies to sessions that
are already open, so a running agent is stopped on its next call.

## What the agent can do

- **Read:** the PaperPilot stacks (`PaperPilot*`), the two bots' Lambda functions, the bots'
  schedules, the two bot tables, the two kill switches, CloudWatch alarms and metrics, and
  the `PaperPilot*` log groups.
- **Change, each by exact ARN, nothing else:**
  - the **daily** bot's Lambda code (`UpdateFunctionCode`). Its schedules call the unqualified
    function, so new code runs on the next scheduled run;
  - the bots' **existing** schedules (`UpdateSchedule`): the daily stack's three, named at
    deploy time, and the nine intraday schedules, which have fixed names;
  - `iam:PassRole`, which `UpdateSchedule` needs: only the two existing scheduler roles, named
    at deploy time, and only to the Scheduler service. Passing either role grants nothing
    new: the daily one can invoke only the daily bot, the intraday one only the pinned worker
    version and its dead-letter queue.
- **Not the intraday worker's code or versions.** Its schedules run one pinned version, and its
  delivery role may invoke only that version. A new version is rolled out by the reviewed
  schedules-stack deploy, as today. The agent is denied `UpdateFunctionCode` on the worker and
  `PublishVersion` everywhere, so there is no half-working path to a new worker version.

## What it can never do

Denied outright, whatever else is attached later: IAM writes (so it can't raise its own
access or detach the freeze), all of STS, Secrets Manager, Organizations, account settings,
budgets and billing, every CloudFormation write (no deploys, no stack deletes), table deletes
or changes and item writes, creating or deleting functions or schedules, **invoking** a bot,
changing a bot's configuration (environment, role, timeout), concurrency, aliases or
permissions, publishing versions, changing the intraday worker's code, changing alarms, alert subscriptions, log retention or CloudTrail, and any write
to `/paperpilot/kill-switch` or `/paperpilot/intraday/kill-switch`.

A synth-time check fails the build if anyone adds an allowed action to the agent role that
isn't on `AGENT_ALLOWED_ACTIONS`, or attaches a managed policy to it.

## Things to know

- **Budgets data lags.** AWS refreshes cost data a few times a day, so spend can pass $50
  for several hours before the freeze runs. The tight permissions above are what cover that
  gap: the agent can't create new resources that cost money.
- **Account-wide.** The budget counts every cost in the account, not just PaperPilot's.
- **Code rights are real rights.** New daily code runs as the daily bot's own role, which can
  read the Alpaca paper keys, write its table and place paper orders, and it can ignore the
  kill switch: the kill switch only stops code that checks it. Schedule rights can turn the
  disabled intraday schedules on or change their timing. The agent's denies don't apply to
  what the bots' own roles do.
- **The stop the agent can't undo** is marby's, by hand: set the bot's reserved concurrency to
  0 (the agent is denied concurrency changes), disable the schedules, and attach the freeze
  policy. Do all three if the agent misbehaves; the freeze alone leaves its changes running.
- **Drift.** The agent's code changes aren't in CloudFormation. The next CI deploy puts the
  repository's code back, which is what we want: changes the agent makes should also go
  through a PR.
- **Exact names.** The daily schedules and both scheduler roles have CloudFormation-made
  names, so you pass them in at deploy time (below). A wrong name fails closed: the agent
  simply can't update that resource.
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
  -c intradayTable=INTRADAY_TABLE_NAME \
  -c dailySchedules=NAME1,NAME2,NAME3 \
  -c dailySchedulerRole=DAILY_SCHEDULER_ROLE_NAME \
  -c intradaySchedulerRole=INTRADAY_SCHEDULER_ROLE_NAME
```

Take the names from the outputs: `PaperPilot` → `FunctionName` and `TableName`,
`PaperPilotIntradayWorker` → `TableName`. For the rest:

```bash
# the daily stack's three schedules (default group)
aws cloudformation describe-stack-resources --stack-name PaperPilot \
  --query "StackResources[?ResourceType=='AWS::Scheduler::Schedule'].PhysicalResourceId"
# the two scheduler roles
aws cloudformation describe-stack-resources --stack-name PaperPilot \
  --query "StackResources[?ResourceType=='AWS::IAM::Role' && starts_with(LogicalResourceId, 'SchedulerRole')].PhysicalResourceId"
aws cloudformation describe-stack-resources --stack-name PaperPilotIntradaySchedules \
  --query "StackResources[?ResourceType=='AWS::IAM::Role' && starts_with(LogicalResourceId, 'SchedulerRole')].PhysicalResourceId"
```

A schedule's physical ID may come back as `default|NAME` or as an ARN: pass only the name.
Add `-c monthlyLimit=75` for another limit. Confirm the email AWS sends.

## Test the freeze before making the desktop key

CI checks the template, not that AWS Budgets actually runs the action. Before the agent gets a
key, check it end to end once:

1. Deploy with a limit below this month's spend so far (check Billing), for example
   `-c monthlyLimit=0.01`. If the month's spend is still $0, this test has to wait.
2. Make a temporary access key for `paperpilot-local-agent`, open an agent-role session with
   it, and run a harmless read such as `aws cloudformation describe-stacks --stack-name PaperPilot`.
3. Wait for the budget action to run (Budgets refreshes a few times a day; the action shows as
   executed and the email arrives). Run the same read in the same open session: it should be
   denied.
4. Reverse the action (below), check the read works again, delete the temporary key, and
   redeploy with the real limit. In the Budgets console, check that the action is back to
   waiting (standby) for the next time the limit is reached.

Then, in IAM, open the user `paperpilot-local-agent` and create its access key. The desktop
uses it only to assume `PaperPilotLocalAgent` (an AWS CLI profile with `role_arn` and
`source_profile` does this). Keep the key out of chats and the repo.

## After a freeze

The agent is stopped until a human lifts it. In the Budgets console, open
`PaperPilotMonthly` → **Actions** and reverse the action, or detach
`PaperPilotLocalAgentFreeze` from the user and role in IAM. The budget resets each month,
but the freeze stays until someone reverses it.
