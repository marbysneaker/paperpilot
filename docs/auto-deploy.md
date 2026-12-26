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
| `deploy` | tests, diff, safety check on the diff, then deploy |

## What it deploys, and what it never does

- Deploys `PaperPilot` (daily bot) and `PaperPilotIntradayWorker` by default
  (`DEPLOY_STACKS` variable to change the list). Only stacks that already exist:
  the first deploy of any stack stays a manual step.
- Never deploys `PaperPilotIntradaySchedules`: an update can switch enabled
  schedules back to disabled. Deploy it by hand, as in `docs/pp6-intraday-schedules.md`.
  A new worker version is published on each worker deploy, but the schedules keep
  invoking the version pinned in their `PaperWorkerVersion` parameter until you update it.
- Never deletes a stack, never runs `aws lambda invoke`, never writes either kill switch.
- Deploys automatically only when the diff holds nothing but a new copy of the
  Lambda code (the function's `Code` and asset `Metadata`), the intraday worker's
  new published version and the setting that follows it, and output changes. Any
  other change stops the deploy and fails the run, and needs a reviewed deploy by
  hand. That includes any Lambda setting such as an environment variable (kill
  switch parameter, secret name, broker address, budget, loss limit, account) or
  reserved concurrency, any kill switch, secret or schedule, any IAM change, and any
  added, removed or replaced resource. An empty or unreadable diff stops it too.
  The check is `scripts/ci_deploy_guard.py`; its tests use real `cdk diff` output.
- The Lambda packages aren't byte-for-byte reproducible, so most deploys update the
  Lambda code even when the Python didn't change, and each worker deploy publishes a
  new (unused) worker version. The guard allows exactly that.
- Refuses the AWS root account's credentials.
- Runs one deploy at a time.

Changes to IAM permissions in a merged pull request stop at the guard, so they
are always a deploy by hand. Anyone who can push to
`main` can change these AWS resources: turn on branch protection for `main`
(Settings → Branches) so changes go through a reviewed pull request.

To stop automatic deploys at any time, set `AUTO_DEPLOY` to `off`. To stop
trading, use the kill switch as before; deploys don't change it.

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
| Checkov 3.4.17 | risky settings in the CloudFormation templates synthesized from the CDK app (all three stacks) | the high-impact checks listed below | every other failed check |

Checkov's own severity levels need a paid Prisma Cloud key, so the workflow names the
checks that fail the run instead (`CHECKOV_HARD_FAIL` in the workflow): public S3
access (CKV_AWS_20, 53 to 57), secrets in EC2 user data (CKV_AWS_46), roles anyone can
assume (CKV_AWS_60, 61), admin or `*` policies (CKV_AWS_62, 63), credentials exposure
(CKV_AWS_107), unconstrained permissions management (CKV_AWS_109) and privilege
escalation (CKV_AWS_110). To make another check blocking, add its ID there.

CKV_AWS_45 (secrets in a Lambda's environment) is a warning, not blocking. On the
PR's first runs it failed for the intraday worker on GitHub's runner, while the same
templates, synthesized the same way with the same Checkov version, pass on a local
computer, and none of the worker's environment values reads as a secret to Checkov's
own detector. The synthesized values are placeholders anyway; Gitleaks is the gate
for secrets in the code.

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

### Option A (recommended): deploy-only role, no stored keys

GitHub signs in to this role with a short-lived token for each run. No access key
exists, so there's nothing to leak or rotate.

1. **IAM → Identity providers → Add provider.** Type: OpenID Connect.
   Provider URL `https://token.actions.githubusercontent.com`, audience `sts.amazonaws.com`.
2. **IAM → Policies → Create policy → JSON.** Paste `infra/iam/github-deploy-policy.json`,
   then replace every `ACCOUNT_ID` in it (8 places) with your 12-digit account ID.
   Name it `PaperPilotGitHubDeploy` (any name works). It only lets GitHub use the
   three CDK roles a deploy needs (deploy, file publishing and lookup) that
   `cdk bootstrap` made in us-west-2, and check that the two stacks exist.
3. **IAM → Roles → Create role → Custom trust policy.** Paste
   `infra/iam/github-oidc-trust-policy.json`. It only trusts this repository's `main`
   branch. Attach `PaperPilotGitHubDeploy`, name the role `PaperPilotGitHubDeploy`,
   and copy its ARN.
4. **GitHub → repo Settings → Secrets and variables → Actions → New repository secret:**
   `AWS_DEPLOY_ROLE_ARN` = the role ARN.

### Option B: deploy-only IAM user keys

1. Create the `PaperPilotGitHubDeploy` policy as in step 2 above, with your account
   ID in place of every `ACCOUNT_ID`. The trust policy file is only for option A.
2. **IAM → Users → Create user** `paperpilot-github-deploy`, no console access,
   attach `PaperPilotGitHubDeploy` directly.
3. On the user: **Security credentials → Create access key** (use case: application
   running outside AWS).
4. GitHub secrets: `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`.

If both are set, the workflow uses the role. **Never use the root account's keys**:
the workflow refuses them.

### Secrets and variables the deploy needs

Settings → Secrets and variables → Actions.

| name | kind | value |
|---|---|---|
| `NOTIFY_EMAIL` | secret | the alert email you deployed with (`-c notifyEmail=...`). Required: without it a deploy would remove the email alerts. |
| `INTRADAY_EXPECTED_ACCOUNT` | secret | the $500 Alpaca paper account number (`PA...`), as in `-c expectedAccount=...`. Required for the worker. |
| `AUTO_DEPLOY` | variable | `off`, `diff` or `deploy` (see above) |
| `DAILY_SKIP_RESERVED_CONCURRENCY` | variable | `true` only if the daily stack was deployed with `-c skipReservedConcurrency=true` |
| `INTRADAY_SKIP_RESERVED_CONCURRENCY` | variable | `true` if the worker was deployed with `-c skipReservedConcurrency=true` (the PP-5 deploy steps used it) |
| `DAILY_BUDGET`, `DAILY_CADENCE` | variables | only if you deployed with `-c budget=...` or `-c cadence=...` |
| `INTRADAY_BUDGET`, `INTRADAY_LOSS_LIMIT` | variables | only if you deployed with those flags |
| `DEPLOY_STACKS` | variable | optional, e.g. `PaperPilot` for the daily bot only |

These must match the flags you used when you deployed by hand, or the first
deploy would change those settings. The `diff` step below catches a mismatch.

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

The guard closes the gaps Dot and Grok Bot found on Dec 25 (Lambda setting changes and
empty or unreadable diffs). These AWS-side changes are still open, and they're yours
to make or approve, because they change AWS:

1. **Narrow what CloudFormation can do.** The deploy role passes changes to the CDK
   execution role, which `cdk bootstrap` gives full admin rights by default. Re-run
   `cdk bootstrap` in us-west-2 with `--cloudformation-execution-policies` set to a
   policy limited to the services these stacks use (Lambda, DynamoDB, SNS, SSM,
   Secrets Manager, Scheduler, SQS, CloudWatch, Logs, IAM roles under the stack
   names). That is what makes the deploy role a real boundary.
2. **Deny the protected resources in IAM too**, not only in the guard: add explicit
   denies for writing `/paperpilot/kill-switch`, `/paperpilot/intraday/kill-switch`,
   the `paperpilot/alpaca-paper` secret and the schedules, on the execution policy above.
3. **Pin the account.** Add the account ID as an `AWS_ACCOUNT_ID` secret and pass it
   to the AWS sign-in step's `allowed-account-ids`, so other credentials can't deploy
   anywhere else.
4. **Prefer the role over keys.** Option A stores no key. If you start with option B,
   switch to A later and delete the user's access key.
5. **Deploy the exact reviewed change.** Today the workflow checks a `cdk diff`, then
   runs `cdk deploy`, which builds again. A stricter flow creates a change set
   (`cdk deploy --no-execute`), checks the change set's own JSON, then executes that
   change set. It needs `cloudformation:DescribeChangeSet` and `ExecuteChangeSet`
   on the two stacks added to the deploy policy.
6. **Turn on branch protection for `main`** with a required review and the `test`
   and `security` checks required.
7. **Before the first automatic deploy**, check that the paper account is flat with no
   open orders, keep the daily kill switch on, and keep the intraday schedules on
   their pinned worker version.

## Later

- The dashboard stack (branch `claude/dashboard-v1`) isn't in the list. After it's
  merged and deployed once by hand, add it to `scripts/ci_deploy.sh` and to the
  `CheckThePaperPilotStacksExist` statement of the policy.
- To update a pinned action, replace both the SHA and the version comment, and
  take the SHA from the action's own release tag.
