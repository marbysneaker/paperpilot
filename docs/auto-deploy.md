# Automatic deploys after a merge to main

`.github/workflows/deploy.yml` runs the Python and infra tests on every pull
request and every push to `main`. After a merge to `main` it can also update the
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
- Stops the deploy (and fails the run) when the diff would change a kill switch
  parameter, the Alpaca keys secret or a schedule, remove a resource (for example
  the alert email subscription), or replace a resource. Those need a reviewed deploy
  by hand. The check is `scripts/ci_deploy_guard.py`.
- Refuses the AWS root account's credentials.
- Runs one deploy at a time.

Changes to IAM permissions in a merged pull request **do** deploy without a prompt
(`--require-approval never`), so read those in review. Anyone who can push to
`main` can change these AWS resources: turn on branch protection for `main`
(Settings → Branches) so changes go through a reviewed pull request.

To stop automatic deploys at any time, set `AUTO_DEPLOY` to `off`. To stop
trading, use the kill switch as before; deploys don't change it.

## Setup (once)

You need your AWS account ID (12 digits, top right menu of the AWS console).
Replace `ACCOUNT_ID` with it in both files under `infra/iam/` as you paste them.
Don't put the account ID, keys or the paper account number in chats or issues.

### Option A (recommended): deploy-only role, no stored keys

GitHub signs in to this role with a short-lived token for each run. No access key
exists, so there's nothing to leak or rotate.

1. **IAM → Identity providers → Add provider.** Type: OpenID Connect.
   Provider URL `https://token.actions.githubusercontent.com`, audience `sts.amazonaws.com`.
2. **IAM → Policies → Create policy → JSON.** Paste `infra/iam/github-deploy-policy.json`.
   Name it `PaperPilotGitHubDeploy`. It only lets GitHub use the CDK deploy roles that
   `cdk bootstrap` made in us-west-2 and check that the two stacks exist.
3. **IAM → Roles → Create role → Custom trust policy.** Paste
   `infra/iam/github-oidc-trust-policy.json`. It only trusts this repository's `main`
   branch. Attach `PaperPilotGitHubDeploy`, name the role `PaperPilotGitHubDeploy`,
   and copy its ARN.
4. **GitHub → repo Settings → Secrets and variables → Actions → New repository secret:**
   `AWS_DEPLOY_ROLE_ARN` = the role ARN.

### Option B: deploy-only IAM user keys

1. Create the `PaperPilotGitHubDeploy` policy as in step 2 above.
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

## Later

- The dashboard stack (branch `claude/dashboard-v1`) isn't in the list. After it's
  merged and deployed once by hand, add it to `scripts/ci_deploy.sh` and to the
  `CheckThePaperPilotStacksExist` statement of the policy.
- The workflow uses the version tags of GitHub's and AWS's official actions
  (`actions/*@v4/v5`, `aws-actions/configure-aws-credentials@v4`). Pinning them to
  commit SHAs is a further hardening step.
