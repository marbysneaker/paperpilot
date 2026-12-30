# Local agent access, its operator, and the $50 credential freeze

Stack: `PaperPilotAgentAccess` (`infra/lib/agent-access-stack.ts`, app `infra/bin/paperpilot-agent-access.ts`).
Operator code: `paperpilot/agent_operator/handler.py`.

It gives a future local agent (a model on marby's desktop) a fenced-in AWS identity that
can look after PaperPilot without a human in the loop, and a monthly cost budget that
freezes that identity's credentials when actual spend reaches the limit.

The agent has **no raw AWS write**. Its one write is invoking the **operator**, a small Lambda
that makes exactly one kind of change under fixed rules: turn one of the bots' existing
schedules on or off. Bot code changes go through a reviewed PR, and CI deploys them on merge.

**The freeze is not a spend cap.** It stops the agent from making any more AWS calls,
including calls to the operator. It does not undo changes already made, and it does not stop
the bots or anything else in the account from spending.

**Auto-deploy.** CI deploys this stack once the repository variables below are set; until
then it skips it. Its change set must pass its own full template check in
`scripts/ci_deploy_guard.py` (only adds and in-place changes, no conditional resources, every
agent read limited to the bots' own resources, the freeze unconditional and the budget exactly
`AGENT_MONTHLY_LIMIT` over all spending, the operator limited to the names in the variables
with the schedule definitions and cooldown pinned in `infra/agent-operator-schedules.json`, the budget action's role exactly able to attach the freeze, and the operator's code checked file by file against `paperpilot/agent_operator` in the same commit), and
it never makes an access key. A change to a bot schedule's time or settings has to be made in
that file too, or the guard stops the deploy. The
freeze test and the agent's key stay marby's, by hand. First add
`arn:aws:cloudformation:us-west-2:ACCOUNT_ID:stack/PaperPilotAgentAccess/*` to the
`PaperPilotGitHubDeploy` role's stack-reading statement (as in `infra/iam/github-deploy-policy.json`),
or the deploy run stops with AccessDenied. Then set these repository variables:

| Variable | Value |
|---|---|
| `AGENT_DAILY_FUNCTION` | `PaperPilot` stack output `FunctionName` |
| `AGENT_DAILY_SCHEDULES` | the daily stack's three schedule names, comma-separated, in order AfterClose, PreOpenRetry, PreOpenCheck |
| `AGENT_DAILY_SCHEDULER_ROLE` | the `PaperPilot` stack's scheduler role name |
| `AGENT_INTRADAY_SCHEDULER_ROLE` | the `PaperPilotIntradaySchedules` stack's scheduler role name |
| `DASHBOARD_DAILY_TABLE`, `DASHBOARD_INTRADAY_TABLE` | already set for the dashboard |
| `AGENT_MONTHLY_LIMIT` | optional, default 50 |
| `AGENT_SKIP_OPERATOR_CONCURRENCY` | optional, `true` only for accounts that refuse any Lambda reservation |

The commands under "Deploy by hand" below find the names. Two things to check after the first
automatic create: that the CDK execution role was allowed to create the IAM user and roles (if
it was narrowed to code-only, the create fails and nothing is left behind), and that
termination protection is on (`aws cloudformation update-termination-protection
--enable-termination-protection --stack-name PaperPilotAgentAccess`), because a stack created
from a change set may not get it.

## What it creates

| Resource | Name | What it does |
|---|---|---|
| IAM user | `paperpilot-local-agent` | No password, no keys. Its one right is `sts:AssumeRole` on the agent role. marby makes its access key by hand for the desktop. |
| IAM role | `PaperPilotLocalAgent` | What the agent works as, in sessions of at most 1 hour. Trusts only that user. Reads, plus invoking the operator. |
| Lambda | `paperpilot-agent-operator` | The agent's only write. Turns the bots' existing schedules on or off under the rules below. |
| IAM role | (generated) | The operator's own role: get and update the twelve bot schedules, pass the two scheduler roles to Scheduler, write its own logs. Nothing else. |
| Managed policy | `PaperPilotLocalAgentFreeze` | Deny everything. Not attached until the budget action runs. |
| IAM role | (generated) | Lets AWS Budgets attach or detach that one policy on that one user and role, nothing else. |
| Budget | `PaperPilotMonthly` | $50 a month, actual cost, **for the whole AWS account**. Emails at 80% and 100%. |
| Budget action | (generated) | At 100% of actual spend, attaches the freeze policy to the agent role and user, automatically, and emails. A credential freeze, not a spend cap. |

Why a user plus a role rather than one user with a policy: the agent's working credentials
are short-lived role sessions, the long-lived key on the desktop can do nothing but start a
session, and the freeze lands on both. A deny attached to the role applies to sessions that
are already open, so a running agent is stopped on its next call.

## What the agent can do

- **Read:** the PaperPilot stacks (`PaperPilot*`), the two bots' and the operator's Lambda
  functions, the bots' schedules, the two bot tables, the two kill switches, CloudWatch alarms
  and metrics, and the `PaperPilot*` log groups.
- **Invoke the operator**, and no other function.

That's all. Everything else is denied outright, whatever else is attached later: IAM writes
(including `PassRole`), all of STS, Secrets Manager, Organizations, account settings, budgets
and billing, every CloudFormation write, table deletes or changes and item writes, every
Lambda code, configuration, concurrency, version, alias or permission change, invoking any
other function, every raw Scheduler write (`UpdateSchedule`, create, delete), changing alarms,
alert subscriptions, log retention or CloudTrail, and any write to `/paperpilot/kill-switch`
or `/paperpilot/intraday/kill-switch`.

## The operator's rules

Requests:

```json
{"action": "list"}
{"action": "set_schedule_state", "schedule": "<group>/<name>", "state": "ENABLED", "reason": "why"}
```

What each schedule is comes from this stack's config, never from the live schedule: its
mode, whole event, expression, time zone, delivery window, retries, dead-letter queue, target
and role, as the reviewed bot stacks define them. The config is compact (shared values once
per group) to stay well inside Lambda's 4 KB limit on environment variables; a test checks the
size with the longest valid names. Modes
fall in two kinds:

- **Protection:** `monitor` (places and repairs protective stops on open positions), `exit`,
  `flat_check`, `missed_scan`, and the daily `check`.
- **Entry:** `scan` (picks and enters the day's trade) and the daily `trade`.

Before it writes anything, the operator checks:

1. **Allow list.** The schedule is one of the twelve bot schedules: the daily stack's three
   (names given at deploy time, in order AfterClose, PreOpenRetry, PreOpenCheck) and the nine
   fixed-name intraday ones.
2. **No drift anywhere in the group.** Every schedule in the group still has its configured
   target (the daily function exactly, or a published worker version) and role, its whole
   event (for intraday: `workflow`, `mode` and `scheduled_at`, nothing else), expression, time
   zone, delivery window (off), retries, a dead-letter queue (intraday), no auto-delete and no
   start or end date, and the nine intraday schedules all point at the same worker version. A
   protection schedule that is on but would send a rejected or late event doesn't count. If anything differs, the schedule was changed outside the
   reviewed path, and the operator refuses every change in that group until a human fixes it.
3. **Protection stays on.** Protection schedules, monitors included, can be turned on, never
   off, through the operator.
4. **Entry needs every protection schedule on.** `scan` can be turned on only while all three
   monitors, both exits, both flat checks and the missed-scan check are on; the daily `trade`
   schedules only while the pre-open check is on.
5. **Slow down.** Each schedule changes at most once every 10 minutes, and a schedule with no
   last-change time is refused.
6. **One request at a time.** The operator runs with reserved concurrency 1, so two requests
   can't both pass these checks before either writes. If it was deployed with
   `-c skipOperatorReservedConcurrency=true` (only for accounts whose Lambda limit refuses any
   reservation), it answers `list` but refuses every change.

Then it changes only `State`. The expression and time zone are written from the config, the
other fields are copied, extra fields in the request are ignored, and `ActionAfterCompletion`
is always `NONE`, so no schedule can delete itself. Each request is logged as one bounded line
(action, schedule, state, reason, each cut short) with the result.

Turning `scan` off stops new picks only. It doesn't cancel a pick already recorded or close an
open position; the worker's exits and the monitors do that, and the agent can't turn those off.

What the operator does **not** do: change timing, input, target, retries or end date; create
or delete schedules; change any code; switch the intraday worker to a new version (that stays
on the reviewed schedules-stack deploy, and its delivery role may invoke only the pinned
version); touch the kill switches. Concurrency limits set by hand or by CloudFormation outside
this stack aren't checked by the operator.

The operator's own role is guarded the same way as the agent's: a synth-time check fails the
build if either role allows an action that isn't on its list, or takes a managed policy.

## Things to know

- **Budgets data lags.** AWS refreshes cost data a few times a day, so spend can pass $50
  for several hours before the freeze runs. The tight permissions are what cover that gap:
  the agent can't create anything that costs money.
- **Account-wide.** The budget counts every cost in the account, not just PaperPilot's.
- **What the agent can still do through the operator:** turn protection schedules on, turn
  the entry schedules on once every protection schedule in their group is on, and turn entry
  schedules off. That is real trading control on the paper account.
- **The stop the agent can't undo** is marby's, by hand, in this order: first attach the
  freeze policy to the agent role and user (until then the agent can turn protection schedules
  back on through the operator), then turn the kill switches on, disable the schedules, and set
  a bot's reserved concurrency to 0 if needed. The agent is denied all of these directly.
- **Exact names.** The daily schedules and both scheduler roles have CloudFormation-made
  names, so you pass them in at deploy time (below). Copy them from the stack resources with
  the commands below and check each one. A name that doesn't exist fails closed, but a wrong
  name that belongs to some other existing schedule or role would be writable by the operator.
- **Not included:** flipping the kill switches when the budget trips, and a CloudTrail trail.
  Both are possible follow-ups.

## Deploy by hand (marby, admin credentials, same account and region as the bots)

```bash
cd infra
npx cdk deploy PaperPilotAgentAccess \
  --app "npx ts-node --prefer-ts-exts bin/paperpilot-agent-access.ts" \
  -c notifyEmail=YOUR_ALERT_EMAIL \
  -c dailyFunction=PAPERPILOT_FUNCTION_NAME \
  -c dailyTable=PAPERPILOT_TABLE_NAME \
  -c intradayTable=INTRADAY_TABLE_NAME \
  -c dailySchedules=AFTER_CLOSE_NAME,PRE_OPEN_RETRY_NAME,PRE_OPEN_CHECK_NAME \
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

A schedule's physical ID may come back as `default|NAME` or as an ARN: pass only the name,
in the order of their logical IDs: `AfterCloseSchedule…`, `PreOpenRetrySchedule…`,
`PreOpenCheckSchedule…`. A wrong order fails closed: the operator sees the mode or expression
differ and refuses changes to the daily schedules.

The operator uses reserved concurrency 1. If the account's Lambda limit refuses any
reservation (new accounts limited to 10), raise the limit first, or deploy with
`-c skipOperatorReservedConcurrency=true` and accept that the operator then only lists.
Add `-c monthlyLimit=75` for another limit. Confirm the email AWS sends.

## Test the freeze before making the desktop key

CI checks the template, not that AWS Budgets actually runs the action. Before the agent gets a
key, check it end to end once:

1. Deploy with a limit below this month's spend so far (check Billing), for example
   `-c monthlyLimit=0.01`. If the month's spend is still $0, this test has to wait.
2. Make a temporary access key for `paperpilot-local-agent`, open an agent-role session with
   it, and run a harmless read such as `aws cloudformation describe-stacks --stack-name PaperPilot`,
   and the operator's `list` request:
   `aws lambda invoke --function-name paperpilot-agent-operator --cli-binary-format raw-in-base64-out --payload '{"action":"list"}' out.json`.
3. Wait for the budget action to run (Budgets refreshes a few times a day; the action shows as
   executed and the email arrives). Run the same read in the same open session: it should be
   denied. Then try to open a **new** agent-role session with the user's key: the assume-role
   call should be denied too.
   Invoking the operator, even with `{"action": "list"}`, should be denied as well.
4. Reverse the action (below). Check that a new session opens and the read works again, delete
   the temporary key, and redeploy with the real limit. In the Budgets console, check that the action is back to
   waiting (standby) for the next time the limit is reached.

Then, in IAM, open the user `paperpilot-local-agent` and create its access key. The desktop
uses it only to assume `PaperPilotLocalAgent` (an AWS CLI profile with `role_arn` and
`source_profile` does this). Keep the key out of chats and the repo.

## After a freeze

The agent is stopped until a human lifts it. In the Budgets console, open
`PaperPilotMonthly` → **Actions** and reverse the action, or detach
`PaperPilotLocalAgentFreeze` from the user and role in IAM. The budget resets each month,
but the freeze stays until someone reverses it.
