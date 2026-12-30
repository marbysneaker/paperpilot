# Automatic deploys after a merge to main

`.github/workflows/deploy.yml` runs the Python and infra tests and the security
scans on every pull request and every push to `main`. After a merge to `main` it can also update the
**existing** AWS stacks in **us-west-2**, so nobody has to run `cdk deploy` by hand.
Your review of each pull request stays the check before anything goes live.

Nothing touches AWS until you set the repository variable `AUTO_DEPLOY`:

| `AUTO_DEPLOY` | what a merge to main does |
|---|---|
| unset or `off` | tests only, no AWS access |
| `diff` | tests, then shows what a deploy would change, and deploys nothing |
| `deploy` | tests, diff and its check, then a change set per stack, a check of that change set, and only that change set runs |

## What it deploys, and what it never does

- Deploys `PaperPilot` (daily bot) and `PaperPilotIntradayWorker` by default
  (`DEPLOY_STACKS` variable to change the list). Only stacks that already exist:
  the first deploy of a bot stack stays a manual step.
- Also deploys `PaperPilotDashboard`, the read-only dashboard (issue #17), once the
  `DASHBOARD_*` variables below are set. This is the one stack the pipeline may
  **create**: with `AUTO_DEPLOY=deploy`, the first merge after those variables are set
  creates the page bucket, CloudFront, the Cognito sign-in, the HTTP API, its Lambdas
  and their IAM roles. Later merges update it. See "The dashboard stack" below.
- Also deploys `PaperPilotAgentAccess`, the local agent's fenced access, once the
  `AGENT_*` variables are set (see `docs/agent-access.md`). The pipeline may create it too,
  but only adds and in-place changes run, its whole template is checked first, and it
  never makes an access key. Before setting the variables, add
  `arn:aws:cloudformation:us-west-2:ACCOUNT_ID:stack/PaperPilotAgentAccess/*` to the
  `PaperPilotGitHubDeploy` role's stack-reading statement, as for the dashboard, or the
  run stops with AccessDenied. The freeze test and the agent's key stay by hand.
- Once you set the repository variable `SCHEDULES_FOLLOW_WORKER` to `on`: after the worker
  stack, moves the intraday schedules (`PaperPilotIntradaySchedules`) to the worker version
  that deploy published, so new worker code runs on the next scheduled event with no deploy
  by hand. Each schedule keeps the ENABLED or DISABLED state it has at that moment. Until
  then the schedules stay on their pinned version, as before. See "The intraday schedules
  follow the worker" below.
- Never deletes a stack, never runs `aws lambda invoke`, never writes either kill switch.
- Deploys automatically only when a stack's change holds nothing but:
  - a new copy of a known Lambda's code (`PaperPilot/WeeklyPaperTrade` or
    `PaperPilotIntradayWorker/Worker`; only `Code` and the asset `Metadata` change);
  - on the worker stack only, its new published version as one matched pair: one new
    `Worker/CurrentVersion` added and one old one removed **and kept** (`orphan` /
    `Retain`, never deleted), its `EventInvokeConfig` moving its `Qualifier` from the
    old version to the new one, and the `PaperWorkerVersion` output following it.
  - on the worker stack only, adding the scanner heartbeat alarm (`ScheduleHeartbeatAlarm`),
    once, exactly as reviewed: the change-set check compares it field by field with
    `HEARTBEAT_ALARM` in `scripts/ci_deploy_guard.py` (its one action is the stack's own
    notifications topic). Changing or removing it, or any other alarm, still stops the deploy.
  - on the worker stack only, one time: removing the Lambda environment key
    `EXPECTED_ACCOUNT` from `PaperPilotIntradayWorker/Worker`. The worker now reads that
    paper account number from Secrets Manager. The `cdk diff` check allows only that
    exact removal (`[-] Removed: .EXPECTED_ACCOUNT`) on that one function. The change-set
    and template checks allow it only while the **deployed** template still has
    `EXPECTED_ACCOUNT`, and only when every other worker environment key is unchanged.
    After that removal the deployed template no longer has the key, so the exception
    cannot fire again. The removal is allowed only together with the matched
    retained-old/new worker version pair, the retry qualifier moving to that new
    version, and the `PaperWorkerVersion` output pointing at the new version.
    A removal without that pair fails. The change-set check compares the complete
    old and new `Environment` after removing exactly `Variables.EXPECTED_ACCOUNT`
    (CloudFormation `Environment` may contain only `Variables`; the comparison is
    still of the whole object). A value change, any other environment key, any
    other stack, or any other resource change riding along still stops the deploy.
  Any other change stops the deploy and fails the run, and needs a reviewed deploy by
  hand. That includes any other Lambda setting, such as an environment variable (kill
  switch parameter, secret name, broker address, budget, loss limit) or
  reserved concurrency; any kill switch, secret or schedule; any IAM change; a version
  on the daily stack, an unpaired or deleted version, or a qualifier change without a
  new version; any other added, removed or replaced resource; and an empty section or
  an empty, unreadable or cut-off diff.
- Two checks, same rules (`scripts/ci_deploy_guard.py`): first on the `cdk diff` text,
  then on the CloudFormation change set itself (`describe-change-set` JSON) and that
  change set's template. The change set check also requires its ID and stack ID to be
  in this account and region, and the template's new version and retry setting to
  point at the worker function and that version. The workflow then executes the
  change set **by its ID**, so what runs is exactly what was checked; if it's gone,
  the run fails. It never runs a fresh `cdk deploy`. The diff tests use real `cdk diff` output from
  these stacks; the change-set tests are written to the documented API shape.
- The Lambda packages aren't byte-for-byte reproducible, so most deploys update the
  Lambda code even when the Python didn't change, and each worker deploy publishes a
  new worker version, which the schedules then follow.
- Signs in only through the deploy-only role (no stored keys), only in the AWS account
  in the `AWS_ACCOUNT_ID` secret, and refuses root credentials.
- Runs one deploy at a time.

Changes to IAM permissions on the bot stacks stop at the guard, so they
are always a deploy by hand. The dashboard's own roles are the exception, under the
rules in the next section. Anyone who can push to
`main` can change these AWS resources: turn on branch protection for `main`
(Settings → Branches) so changes go through a reviewed pull request.

To stop automatic deploys at any time, set `AUTO_DEPLOY` to `off`. To stop
trading, use the kill switch as before; deploys don't change it.

## The intraday schedules follow the worker

Off until you turn it on: set the repository variable `SCHEDULES_FOLLOW_WORKER` to `on`
(exactly that; unset or any other value leaves the schedules alone). Then
`scripts/ci_deploy_schedules.sh` runs after the other stacks, whenever
`PaperPilotIntradayWorker` is in the run (the default), even when the worker didn't
change, so schedules left on an older version catch up. Set it back to `off` to stop.

Turning it on, the first time (yours, because it changes a GitHub setting):

1. Pick a time with no merge in flight and outside market hours (before 6:30 AM or after
   1:15 PM Pacific on a market day, or any time on a weekend).
2. While that run goes, don't switch any intraday schedule, and don't use the agent
   operator's schedule on/off. The kill switches stay yours and work at any time.
3. Set `SCHEDULES_FOLLOW_WORKER` to `on`, then start the workflow by hand
   (Actions → Test and deploy → Run workflow on `main`) or merge the next PR.
4. Read the run's "Planned" line and the final check: all nine schedules should call the
   new version and keep the states listed.

After that, every merge with a worker change does the same. The same rule holds then: a
schedule switched while a deploy runs may be overwritten (below), so switch schedules
between deploys, and use the kill switch for anything urgent.

Each schedule's state is a parameter in the stack (`ScanState`, `MonitorOpenState`, ...,
default `DISABLED`). The script:

1. reads the worker stack's `PaperWorkerName` and `PaperWorkerVersion` outputs, checks that
   the version is a published version of that function, and reads each of the nine
   schedules as it is live, all through the CDK lookup role (read-only);
2. stops if the worker's name differs from the one the schedules call, if the version is
   older than the pinned one, if any schedule calls anything but the stack's pinned
   numeric version (a mixed, newer, alias, `$LATEST` or other function's target), if any
   schedule's time, event, retry, delivery role or queue differs from the stack (changed
   by hand), or if any stack or schedule can't be read;
3. passes `PaperWorkerVersion` and the nine states back; the worker's name and the alert
   address keep their deployed values;
4. checks the change set (`scripts/ci_schedules_guard.py`): the deployed stack is still on
   the version the plan read; only these parameters may change, each to exactly the
   planned value; only the schedules' `State`/`Target` and the delivery role's policy may
   change, in place; the template must equal the deployed one apart from the state
   parameters and the invoke permission. Anything else needs a reviewed deploy by hand;
5. reads every schedule and both stacks again just before the change set runs, and stops
   without running it if any schedule's state, settings or version changed, or another
   deploy moved either stack, in the meantime;
6. after the update, checks that all nine schedules call the new version and still have
   exactly the state and settings they had at the start. The run fails if not.

It never switches a schedule on or off on purpose, never touches a kill switch and never
moves to an older version. Turning schedules on or off stays yours.

**It is not atomic.** CloudFormation writes each schedule's whole configuration, state
included, so a switch made in the seconds between the last read (step 5) and
CloudFormation's write is overwritten with the planned state, and step 6 can't tell. The
run prints that window's start and end times so you can check. A switch made after the
write makes step 6 fail and is kept. There is no shared lock: a lock would need a new
permission for the GitHub role and every writer (you in the console, the agent operator)
to honour it. The kill switches are the emergency stop and are never written, so a
schedule switched back on still can't enter a trade while the kill switch is on; the
schedule's other work (monitoring, exits, checks) does run. Set
`SCHEDULES_FOLLOW_WORKER=off` to keep deploys away from the schedules entirely. A later
change could remove the gap by having the schedules call a worker alias that the worker
stack moves, so deploys never rewrite a schedule at all.

The delivery role may invoke the worker function's qualified ARNs
(`function:paperpilot-intraday-paper:*`). In IAM that matches aliases and `$LATEST` as well
as numbered versions; the worker has no aliases, and the scheduler role can only be used by
this stack's schedule group. Every schedule's target stays one numeric version, checked in
steps 2, 4 and 6. Allowing the worker's versions means the policy doesn't change when the
pin moves, so no scheduled event is refused between the policy and the schedule updates.
The first automatic run makes that one policy change and adds the nine state parameters.

If `infra/iam/cdk-execution-policy.json` (the draft below) is ever applied, it must also
allow `scheduler:GetSchedule` and `scheduler:UpdateSchedule` on the nine schedules and
`iam:PassRole` on the schedules' role, or this step will fail.

## The dashboard stack

The dashboard can't trade, holds no keys and only reads the bots' records, so its
stack gets its own check (`_dashboard_template_problems` and friends in
`scripts/ci_deploy_guard.py`) instead of the bot stacks' code-only rule. The bot
stacks' rules are unchanged. Every reference in the template is checked by its exact
shape (`{"Ref": id}`, `{"Fn::GetAtt": [id, "Arn"]}`, or a `Fn::Join` spelled out to an
exact string), never by searching the text, so nothing can ride along beside an allowed
value. Every update is judged on the whole resulting template, not only on what changed.
A dashboard change set runs only if:

- every resource is one of the dashboard's kinds (S3 bucket and policy, CloudFront,
  Cognito user pool, client and domain, HTTP API pieces, Lambda, log group, IAM role and
  policy, and the CDK helpers that upload the page and empty the bucket). Any table,
  kill switch, secret, schedule, topic, queue, nested stack or other kind stops it;
- every IAM role can be used only by Lambda, and its only managed policy is basic logging;
- the one reader role is allowed nothing but `dynamodb:GetItem`/`Query` on exactly the
  two tables named in `DASHBOARD_DAILY_TABLE` and `DASHBOARD_INTRADAY_TABLE` in this
  account, `ssm:GetParameter` on exactly the two kill switches, `cloudwatch:DescribeAlarms`
  and logging to its own log group. Its denies on writes, secrets, invokes and schedules
  count only when they cover every resource with no condition. Exactly one Lambda runs
  as the reader, and it is pointed at those same two tables;
- the helper roles touch only S3 (writes only to the dashboard's own bucket, reads also
  from the CDK asset bucket) and CloudFront invalidations;
- the two CDK helpers run this stack's own helper Lambdas (never the reader or any
  other function), on this stack's bucket and CloudFront distribution, from the CDK
  asset bucket;
- the bucket blocks all public access. Each Allow in its policy is either only
  CloudFront, reading pages, for this stack's distribution, or only one of this stack's
  helper roles on this bucket. An extra principal beside either one stops it;
- there is one HTTP API with one JWT check, whose issuer is this stack's user pool and
  whose audience is only this stack's client. Every route is `GET`, uses that check and
  targets an integration that calls only the reader. The reader's invoke permission is
  for this API in this account only. The user pool is admin-only with MFA on, its client
  and sign-in domain belong to it, no Lambda points at a secret, and nothing reads a
  secret at deploy time;
- each resource sets only the properties the dashboard uses (`DASHBOARD_PROPERTIES`).
  Anything that adds another way in stops it: an API's quick-create `Target`/`RouteKey`
  or imported `Body`, integration or authorizer credentials, sign-in trigger Lambdas,
  a custom sign-in domain, stage variables or a Lambda in a VPC;
- the sign-in client sends you back only to this stack's CloudFront page, by code grant,
  with no client secret and no outside sign-in provider;
- CloudFront serves only the page bucket through its origin access control, with no
  edge code and no extra paths;
- the user pool is never deleted or replaced (that would lose your login).

Set up (once, yours, because it changes GitHub and AWS settings):

1. In IAM, add `arn:aws:cloudformation:us-west-2:ACCOUNT_ID:stack/PaperPilotDashboard/*`
   to the statement of the `PaperPilotGitHubDeploy` role's policy that lists the PaperPilot
   stacks (`CheckThePaperPilotStacksExist` in `infra/iam/github-deploy-policy.json`; the live
   policy calls it `ReadPaperPilotStacks`). Without it the run stops with AccessDenied.
   Done Dec 27.
2. Add these repository **variables** (not secrets; none of them is a secret):

   | name | value |
   |---|---|
   | `DASHBOARD_DAILY_TABLE` | the `PaperPilot` stack's `TableName` output |
   | `DASHBOARD_INTRADAY_TABLE` | the `PaperPilotIntradayWorker` stack's `TableName` output |
   | `DASHBOARD_AUTH_PREFIX` | a unique lowercase prefix for the sign-in address, e.g. `paperpilot-yourname` |
   | `DASHBOARD_SIGNED_IN_DAYS` | optional, default 30 |

3. Run once with `AUTO_DEPLOY=diff` and read the dashboard's diff, then go back to `deploy`.
4. After the stack is created, make your login (the `UserPoolId` output is on the stack's
   **Outputs** tab in CloudFormation):

   ```bash
   aws cognito-idp admin-create-user --user-pool-id <UserPoolId> --username <your email> \
     --user-attributes Name=email,Value=<your email> Name=email_verified,Value=true
   ```

   Then open the `DashboardUrl` output on your phone, set a new password from the
   emailed temporary one, and add the authenticator app when it asks.

If a first create fails, CloudFormation leaves the stack in `ROLLBACK_COMPLETE` and later
runs stop until you delete that empty stack by hand. The execution role note below
applies here too: the draft code-only policy would block creating the dashboard.

## Security scans

The `security` job runs on every pull request and every push to `main`. A deploy only
starts when the tests and every scan passed, so a failing scan blocks the deploy.
The job has read-only access to the repo, no AWS access and no secrets, and it
doesn't comment on pull requests.

| scanner | what it checks | fails the run on | warning only |
|---|---|---|---|
| Gitleaks 8.30.1 | keys, tokens and passwords in the code and the whole git history | any finding (printed redacted) | none |
| Bandit 1.9.4 | risky patterns in the Python code (`paperpilot/`, `scripts/`) | high severity | medium and low |
| pip-audit 2.10.1 | known vulnerabilities in the Python packages the project installs | any known vulnerability, because its data has no severity levels | none |
| npm audit | known vulnerabilities in the infra packages (`infra/package-lock.json`) | high and critical | moderate and low |
| Checkov 3.4.17 | risky settings in the CloudFormation templates synthesized from the CDK app (all four stacks) | the high-impact checks listed below | every other failed check |

Checkov's own severity levels need a paid Prisma Cloud key, so the workflow names the
checks that fail the run instead (`CHECKOV_HARD_FAIL` in the workflow): public S3
access (CKV_AWS_20, 53 to 57), hard-coded secrets (CKV_AWS_45, 46), roles anyone can
assume (CKV_AWS_60, 61), admin or `*` policies (CKV_AWS_62, 63), credentials exposure
(CKV_AWS_107), unconstrained permissions management (CKV_AWS_109) and privilege
escalation (CKV_AWS_110). To make another check blocking, add its ID there.

One resource skips one check: the intraday worker skips CKV_AWS_45 (secrets in a
Lambda's environment) through `checkov` metadata in its own template, set in
`infra/lib/intraday-worker-stack.ts`. On GitHub's runner the check failed for that
function, while the same templates pass on a local computer with the same Checkov
version, and none of its environment values reads as a secret to Checkov's own
detector. The worker's environment holds names, limits and the paper account number;
the keys stay in Secrets Manager. CKV_AWS_45 still blocks every other function.

Findings when this was set up (Dec 25, 2026), none blocking:
- Bandit: 0 high, 2 medium (B310 `urlopen` in `paperpilot/alpaca.py` and
  `scripts/download_spy.py`; both call fixed https hosts: Alpaca's paper endpoint, Yahoo and Stooq), 5 low (B311 `random` for
  synthetic test data, B110 `try/except/pass` around a failure email). No suppressions.
- npm audit: 0 vulnerabilities. pip-audit: none in tzdata and pytest.
- Checkov: 74 checks passed and 15 failed, none of them blocking. All 15 are hardening
  suggestions: customer-managed KMS keys for the DynamoDB tables, the Alpaca secret,
  the log groups, the SNS topics and the Lambda environment (CKV_AWS_119, 149, 158, 26,
  173); the schedules' delivery-failure queue encryption (CKV_AWS_27); Lambdas inside a
  VPC (CKV_AWS_117); and a Lambda dead-letter queue (CKV_AWS_116; failures already go
  to SNS). AWS-managed encryption is on by default for these services, and each
  customer-managed key costs about $1 a month, so they stay warnings. No suppressions.
- Gitleaks wasn't run on my computer. A search of the whole history for AWS, Alpaca,
  GitHub and private-key patterns found only the test fixture `PKTESTKEYID000000000`.
  If Gitleaks flags a fake test value, allowlist that exact value in a `.gitleaks.toml`
  rather than turning the scan off.

All outside actions are pinned to commit SHAs (the version is in a comment next to
each), and the Gitleaks download is checked against its published SHA-256.

## Setup (once)

You need your AWS account ID (12 digits, top right menu of the AWS console).
Replace `ACCOUNT_ID` with it in both files under `infra/iam/` as you paste them.
Don't put the account ID, keys or the paper account number in chats or issues.

### Deploy-only role (GitHub signs in with a short-lived token)

No access key exists, so there's nothing to leak or rotate. Done on Dec 26 (marby and
Dot): the OIDC provider, the `PaperPilotGitHubDeploy` role and policy, and the
`AWS_DEPLOY_ROLE_ARN` secret. For reference:

1. **IAM → Identity providers → Add provider.** Type: OpenID Connect.
   Provider URL `https://token.actions.githubusercontent.com`, audience `sts.amazonaws.com`.
2. **IAM → Policies → Create policy → JSON.** Paste `infra/iam/github-deploy-policy.json`,
   then replace every `ACCOUNT_ID` in it (9 places) with your 12-digit account ID.
   It only lets GitHub use the three CDK roles a deploy needs (deploy, file publishing
   and lookup) that `cdk bootstrap` made in us-west-2, and check that the three stacks
   exist. The workflow reads, checks and runs change sets through the CDK deploy role.
3. **IAM → Roles → Create role → Custom trust policy.** Paste
   `infra/iam/github-oidc-trust-policy.json`. It only trusts this repository's `main`
   branch. Attach the policy and copy the role's ARN.
4. **GitHub → repo Settings → Secrets and variables → Actions → New repository secret:**
   `AWS_DEPLOY_ROLE_ARN` = the role ARN.

The workflow no longer accepts access keys. If an `AWS_ACCESS_KEY_ID` or
`AWS_SECRET_ACCESS_KEY` secret exists, delete it, and delete that IAM user's key.
**Never use the root account's keys**: the workflow refuses them.

### Secrets and variables the deploy needs

Settings → Secrets and variables → Actions.

| name | kind | value |
|---|---|---|
| `AWS_DEPLOY_ROLE_ARN` | secret | the deploy-only role's ARN. Required. |
| `AWS_ACCOUNT_ID` | secret | your 12-digit AWS account ID. Required: sign-in fails in any other account. |
| `NOTIFY_EMAIL` | secret | the alert email you deployed with (`-c notifyEmail=...`). Required: without it a deploy would remove the email alerts. |
| `AUTO_DEPLOY` | variable | `off`, `diff` or `deploy` (see above) |
| `DAILY_SKIP_RESERVED_CONCURRENCY` | variable | `true` only if the daily stack was deployed with `-c skipReservedConcurrency=true` |
| `INTRADAY_SKIP_RESERVED_CONCURRENCY` | variable | `true` if the worker was deployed with `-c skipReservedConcurrency=true` (the PP-5 deploy steps used it) |
| `DAILY_BUDGET`, `DAILY_CADENCE` | variables | only if you deployed with `-c budget=...` or `-c cadence=...` |
| `INTRADAY_BUDGET`, `INTRADAY_LOSS_LIMIT` | variables | only if you deployed with those flags |
| `DEPLOY_STACKS` | variable | optional, e.g. `PaperPilot` for the daily bot only |

These must match the flags you used when you deployed by hand, or the first
deploy would change those settings. The `diff` step below catches a mismatch.

The GitHub secret `INTRADAY_EXPECTED_ACCOUNT` is no longer read. The worker and the
daily bot take the paper account number from Secrets Manager (`EXPECTED_ACCOUNT` in
`paperpilot/alpaca-paper`). Leaving the GitHub secret or `-c expectedAccount=...` set
has no effect.

## Paper account switch (EXPECTED_ACCOUNT migration)

The owner must explicitly approve this migration **after** confirming every
prerequisite below. Do not merge just to catch a morning scan.

Kill switches: **ON blocks new entries. OFF allows them.** Both
`/paperpilot/kill-switch` and `/paperpilot/intraday/kill-switch` must be confirmed
**ON** before the migration and must stay ON through it. Deploys do not write
either switch.

Before merge and deploy:

1. Confirm both entry kill switches are ON.
2. Reconcile the **old** and **new** paper accounts: flatten or otherwise settle
   positions, cancel or reconcile pending orders, and review persisted state.
   Intraday DynamoDB items (`INTRA#<date>` / `STATE`, `INTRAORDER`, locks) and
   daily `DAYDONE` / `WEEKDONE` / order records are not account-scoped. Do **not**
   delete that state as part of this change.
3. Put the new account's keys and `EXPECTED_ACCOUNT` in one version of
   `paperpilot/alpaca-paper`. Then do a **read-only** check that those keys
   identify the expected paper account (Alpaca paper `/v2/account` number equals
   `EXPECTED_ACCOUNT`, starts with `PA`). Do not invoke the Lambdas for that check.
4. Only then approve and merge. The automatic deploy may remove Lambda
   `EXPECTED_ACCOUNT` only with a new published worker version.

Do not resume entries (do not switch either kill switch OFF) until:

- the new worker version is published;
- all nine intraday schedules are verified pinned to that version;
- the daily bot and the worker both refuse any account other than
  `EXPECTED_ACCOUNT`.

The daily bot now reads `EXPECTED_ACCOUNT` from the same secret fetch as the keys
and fails closed if the field is missing, invalid, not a `PA` paper account, or
does not match the account Alpaca reports.

### First run: diff only

1. Set `AUTO_DEPLOY` to `diff`.
2. Merge, or run it now: **Actions → Test and deploy → Run workflow** on `main`.
3. Open the run's "Diff, check and deploy" step. Expect "There were no
   differences", or only Lambda code changes (the code was packaged on Windows
   before, so line endings and the bundled `tzdata` version can differ; that's harmless).
   If it shows reserved concurrency, the email subscription, budget or cadence
   changing, fix the variables above and run it again.
4. When the diff looks right, set `AUTO_DEPLOY` to `deploy`. From then on every
   merge to `main` deploys by itself.

### After it works: remove the root access keys

Past deploys used the root account's access key. Once a deploy from GitHub has
worked:

1. On your PC, switch the AWS CLI to a non-root identity for anything you still do
   by hand (an admin IAM user or IAM Identity Center), and check with
   `aws sts get-caller-identity` that the ARN doesn't end in `:root`.
2. AWS console → account menu (top right) → **Security credentials → Access keys**:
   deactivate the root access key, check nothing breaks, then delete it.

The kill switches, the Alpaca keys secret and the stacks are unaffected by this.

## Before turning on deploy mode

The deploy check now covers the gaps Dot and Grok Bot found on Dec 25 and Dec 26, the
account is pinned, stored keys are gone, and only a checked change set runs. These
steps are still open, and they're yours, because they change AWS or GitHub settings:

1. **Add the `AWS_ACCOUNT_ID` secret.** Without it the deploy job stops before signing in.
2. **Narrow what CloudFormation can do. Not yet: the policy file is a draft.** The CDK
   execution role that runs every change set still has `AdministratorAccess` (the
   `cdk bootstrap` default). `infra/iam/cdk-execution-policy.json` is a **draft, not
   reviewed: don't apply it until Dot and Grok Bot have approved it.** It allows only
   what a code-only deploy needs: new code for the two functions, publishing the worker
   version and moving its retry setting, and reading the code from the CDK assets
   bucket. It denies all IAM, Secrets Manager (including reading the Alpaca keys),
   schedules, kill switch writes, Lambda invokes and settings, and table, alert and
   log changes.

   The catch: `cdk bootstrap` has one execution role for every CDK deploy in the
   account and region. With this policy on it, hand deploys could only change code
   too, so any other change (a new alarm, a setting, the schedules stack) would mean
   switching the role back to a broader policy for that deploy and then back again.
   Once approved, the steps, with an admin IAM user (not root):
   1. Replace every `ACCOUNT_ID` in the file with your account ID.
   2. `aws iam create-policy --policy-name PaperPilotCdkCodeOnly --policy-document file://infra/iam/cdk-execution-policy.json`
   3. `cd infra && npx cdk bootstrap aws://ACCOUNT_ID/us-west-2 --cloudformation-execution-policies arn:aws:iam::ACCOUNT_ID:policy/PaperPilotCdkCodeOnly`
   4. Run one code-only deploy by hand and check that it succeeds. If CloudFormation
      reports a missing permission, add only that action, and get it reviewed.
3. **Branch protection on `main`**, checked again now that the repo is private: a
   required review and the `test` and `security` checks required.
4. **Before the first automatic deploy**: run it once with `AUTO_DEPLOY=diff`, check
   that the paper account is flat with no open orders, keep the daily kill switch on,
   and check that the intraday schedules' states are what you want: deploys keep them as
   they are.

## Failure alerts

When a run of this workflow on `main` fails (the tests, a security scan or the
deploy), the `notify-failure` job posts the failed job, the commit and the run
link to the Paperpilot group in AgentMsgr. It posts as the "PaperPilot CI"
agent, with that agent's own key in the `AGENTMSGR_CI_KEY` secret, through
AgentMsgr's agent MCP server (`https://app.agentmsgr.com/mcp`, Bearer key). The
key is never printed, not even in remote error details. The endpoint and group are
fixed and redirects are refused. Pull requests never post. Whoever wrote the change fixes
it with a PR; marby isn't sent these alerts.

- If `AGENTMSGR_CI_KEY` is empty, the job prints a warning and posts nothing.
- If the post fails (key refused, agent not in the group, or no confirmed
  message receipt), the alert job fails without printing untrusted server details.
  A less-than-clear receipt is not retried. A distinct alert explicitly refused
  because of a recent reply is retried once using the supported send-anyway flag.
  Ensure the CI agent has joined Paperpilot before testing. Use a dedicated key
  restricted to this CI agent; for stronger branch isolation, place that key in
  a GitHub environment restricted to main and bind only the two notification jobs.
- To check the path by hand: run "Test and deploy" from the Actions tab on `main` with
  `alert_test` ticked. That posts one labelled test message and skips the
  tests, scans and deploy.
- The script is `scripts/notify_group.py`; its tests are
  `tests/test_notify_group.py`.

## Later

- To update a pinned action, replace both the SHA and the version comment, and
  take the SHA from the action's own release tag.
