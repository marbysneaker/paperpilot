#!/usr/bin/env bash
# Run by .github/workflows/deploy.yml from infra/. Not meant for a laptop.
#
#   scripts/ci_deploy.sh diff     # show what a deploy would change, deploy nothing
#   scripts/ci_deploy.sh deploy   # diff and check it, then create a change set per stack,
#                                 # check that change set, and execute exactly it
#
# Only updates stacks that already exist in the account and region, except the
# read-only dashboard (PaperPilotDashboard) and the local agent's fenced access
# (PaperPilotAgentAccess), which it may also create the first time. It never makes an
# access key: the agent's key, and the freeze test before it, stay a person's steps.
# It never deletes a stack, never runs `aws lambda invoke`, never writes the kill switch,
# PaperPilotIntradaySchedules is never in DEPLOY_STACKS: after the worker stack, the
# schedules follow the worker's new version through scripts/ci_deploy_schedules.sh, which
# keeps every schedule ENABLED or DISABLED as it is. Off unless SCHEDULES_FOLLOW_WORKER=on.
#
# Environment (set by the workflow from GitHub secrets and variables):
#   DEPLOY_STACKS            space-separated; default "PaperPilot PaperPilotIntradayWorker",
#                            plus PaperPilotDashboard when DASHBOARD_AUTH_PREFIX is set
#   NOTIFY_EMAIL             alert email the stacks were deployed with (required)
#   AWS_ACCOUNT_ID           the only AWS account a deploy may run in (required to deploy)
#   DAILY_BUDGET, DAILY_CADENCE, DAILY_SKIP_RESERVED_CONCURRENCY          optional
#   INTRADAY_BUDGET, INTRADAY_LOSS_LIMIT, INTRADAY_SKIP_RESERVED_CONCURRENCY  optional
#   DASHBOARD_DAILY_TABLE, DASHBOARD_INTRADAY_TABLE, DASHBOARD_AUTH_PREFIX  required for PaperPilotDashboard
#   DASHBOARD_SIGNED_IN_DAYS                                                 optional
#   AGENT_DAILY_FUNCTION, AGENT_DAILY_SCHEDULES, AGENT_DAILY_SCHEDULER_ROLE,
#   AGENT_INTRADAY_SCHEDULER_ROLE, plus DASHBOARD_DAILY_TABLE and DASHBOARD_INTRADAY_TABLE
#                            required for PaperPilotAgentAccess (joins the default list
#                            when AGENT_DAILY_FUNCTION is set)
#   AGENT_MONTHLY_LIMIT, AGENT_SKIP_OPERATOR_CONCURRENCY                     optional
#   SCHEDULES_FOLLOW_WORKER  "on" moves the intraday schedules to each new worker version;
#                            unset or anything else leaves them where they are
set -euo pipefail

MODE="${1:-}"
if [[ "$MODE" != "diff" && "$MODE" != "deploy" ]]; then
  echo "usage: $0 diff|deploy" >&2
  exit 2
fi
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GUARD="$REPO_ROOT/scripts/ci_deploy_guard.py"
OUT_DIR="${RUNNER_TEMP:-/tmp}/cdk-diff"
mkdir -p "$OUT_DIR"

STACKS="${DEPLOY_STACKS:-PaperPilot PaperPilotIntradayWorker${DASHBOARD_AUTH_PREFIX:+ PaperPilotDashboard}${AGENT_DAILY_FUNCTION:+ PaperPilotAgentAccess}}"
# The only stacks this script may create the first time: the read-only dashboard and the
# agent's access stack. Each has its own full template check in the guard.
CREATABLE=" PaperPilotDashboard PaperPilotAgentAccess "
creatable() { [[ "$CREATABLE" == *" $1 "* ]]; }
if [[ -z "${NOTIFY_EMAIL:-}" ]]; then
  echo "NOTIFY_EMAIL secret is missing: deploying without it would remove the alert emails." >&2
  exit 1
fi

# Builds the cdk arguments for one stack into the array ARGS.
stack_args() {
  local stack="$1"
  ARGS=()
  case "$stack" in
    PaperPilot)
      ARGS+=(-c "notifyEmail=$NOTIFY_EMAIL")
      [[ -n "${DAILY_BUDGET:-}" ]] && ARGS+=(-c "budget=$DAILY_BUDGET")
      [[ -n "${DAILY_CADENCE:-}" ]] && ARGS+=(-c "cadence=$DAILY_CADENCE")
      [[ "${DAILY_SKIP_RESERVED_CONCURRENCY:-}" == "true" ]] && ARGS+=(-c "skipReservedConcurrency=true")
      ;;
    PaperPilotIntradayWorker)
      ARGS+=(--app "npx ts-node --prefer-ts-exts bin/paperpilot-intraday-worker.ts")
      ARGS+=(-c "notifyEmail=$NOTIFY_EMAIL")
      [[ -n "${INTRADAY_BUDGET:-}" ]] && ARGS+=(-c "budget=$INTRADAY_BUDGET")
      [[ -n "${INTRADAY_LOSS_LIMIT:-}" ]] && ARGS+=(-c "lossLimit=$INTRADAY_LOSS_LIMIT")
      [[ "${INTRADAY_SKIP_RESERVED_CONCURRENCY:-}" == "true" ]] && ARGS+=(-c "skipReservedConcurrency=true")
      ;;
    PaperPilotDashboard)
      local missing=""
      for v in DASHBOARD_DAILY_TABLE DASHBOARD_INTRADAY_TABLE DASHBOARD_AUTH_PREFIX; do
        [[ -z "${!v:-}" ]] && missing="$missing $v"
      done
      if [[ -n "$missing" ]]; then
        echo "Variables missing for PaperPilotDashboard:$missing" >&2
        return 1
      fi
      ARGS+=(--app "npx ts-node --prefer-ts-exts bin/paperpilot-dashboard.ts")
      ARGS+=(-c "dailyTable=$DASHBOARD_DAILY_TABLE" -c "intradayTable=$DASHBOARD_INTRADAY_TABLE")
      ARGS+=(-c "authDomainPrefix=$DASHBOARD_AUTH_PREFIX")
      [[ -n "${DASHBOARD_SIGNED_IN_DAYS:-}" ]] && ARGS+=(-c "signedInDays=$DASHBOARD_SIGNED_IN_DAYS")
      ;;
    PaperPilotAgentAccess)
      local missing=""
      for v in AGENT_DAILY_FUNCTION AGENT_DAILY_SCHEDULES AGENT_DAILY_SCHEDULER_ROLE AGENT_INTRADAY_SCHEDULER_ROLE \
          DASHBOARD_DAILY_TABLE DASHBOARD_INTRADAY_TABLE; do
        [[ -z "${!v:-}" ]] && missing="$missing $v"
      done
      if [[ -n "$missing" ]]; then
        echo "Variables missing for PaperPilotAgentAccess:$missing" >&2
        return 1
      fi
      ARGS+=(--app "npx ts-node --prefer-ts-exts bin/paperpilot-agent-access.ts")
      # Its own output folder, so the guard can check the operator's code against this commit.
      ARGS+=(--output "$OUT_DIR/cdk.out.$stack")
      ARGS+=(-c "notifyEmail=$NOTIFY_EMAIL" -c "dailyFunction=$AGENT_DAILY_FUNCTION")
      ARGS+=(-c "dailyTable=$DASHBOARD_DAILY_TABLE" -c "intradayTable=$DASHBOARD_INTRADAY_TABLE")
      ARGS+=(-c "dailySchedules=$AGENT_DAILY_SCHEDULES" -c "dailySchedulerRole=$AGENT_DAILY_SCHEDULER_ROLE")
      ARGS+=(-c "intradaySchedulerRole=$AGENT_INTRADAY_SCHEDULER_ROLE")
      [[ -n "${AGENT_MONTHLY_LIMIT:-}" ]] && ARGS+=(-c "monthlyLimit=$AGENT_MONTHLY_LIMIT")
      [[ "${AGENT_SKIP_OPERATOR_CONCURRENCY:-}" == "true" ]] && ARGS+=(-c "skipOperatorReservedConcurrency=true")
      ;;
    PaperPilotIntradaySchedules)
      echo "Don't list PaperPilotIntradaySchedules in DEPLOY_STACKS: it follows the worker stack on its own (scripts/ci_deploy_schedules.sh), keeping each schedule's state." >&2
      return 1
      ;;
    *)
      echo "Unknown stack '$stack'. Allowed: PaperPilot PaperPilotIntradayWorker PaperPilotDashboard PaperPilotAgentAccess" >&2
      return 1
      ;;
  esac
  return 0
}

# Check every stack before deploying any of them.
NEW=" "   # stacks this run creates
ALERT_MIGRATION=0
for stack in $STACKS; do
  stack_args "$stack"
  status="$(aws cloudformation describe-stacks --stack-name "$stack" \
    --query 'Stacks[0].StackStatus' --output text 2> "$OUT_DIR/$stack.describe.err" || true)"
  if creatable "$stack" && [[ -z "$status" ]] && ! grep -q "does not exist" "$OUT_DIR/$stack.describe.err"; then
    # Only "does not exist" means new. Anything else, such as AccessDenied, stops here.
    echo "Can't read stack $stack:" >&2
    cat "$OUT_DIR/$stack.describe.err" >&2
    exit 1
  fi
  if creatable "$stack" && [[ -z "$status" || "$status" == "None" || "$status" == "REVIEW_IN_PROGRESS" ]]; then
    # Not created yet (REVIEW_IN_PROGRESS: an earlier run prepared a change set and stopped).
    echo "$stack doesn't exist yet: this run creates it, if its change set passes the check."
    NEW="$NEW$stack "
    status="NEW"
  fi
  if [[ -z "$status" || "$status" == "None" ]]; then
    echo "Stack $stack doesn't exist in this account and region. Check the credentials and region; the first deploy is done by hand." >&2
    exit 1
  fi
  case "$status" in
    *_IN_PROGRESS|*_FAILED|ROLLBACK_COMPLETE)
      echo "Stack $stack is in state $status. Fix it by hand before deploying." >&2
      exit 1 ;;
  esac
  echo "::group::cdk diff $stack"
  set +e
  npx cdk diff "$stack" "${ARGS[@]}" --no-color > "$OUT_DIR/$stack.txt" 2>&1
  rc=$?
  set -e
  cat "$OUT_DIR/$stack.txt"
  echo "::endgroup::"
  if [[ $rc -ne 0 ]]; then
    echo "cdk diff failed for $stack (exit $rc)." >&2
    exit 1
  fi
  python3 "$GUARD" "$stack" "$OUT_DIR/$stack.txt" --account "${AWS_ACCOUNT_ID:?AWS_ACCOUNT_ID is required}"
  if [[ "$stack" == PaperPilot ]] && grep -Fq '[+] AWS::DynamoDB::Table PaperPilot/FailureAlertBudget ' "$OUT_DIR/$stack.txt"; then
    ALERT_MIGRATION=1
  elif [[ "$stack" == PaperPilotIntradayWorker ]] && grep -Fq '[+] AWS::SQS::Queue PaperPilotIntradayWorker/WorkerExecutionFailures ' "$OUT_DIR/$stack.txt"; then
    ALERT_MIGRATION=1
  fi
done
# PP-57's shared budget must be created (or verified as unchanged) before the
# new worker version is installed. Do not allow a partial/reversed selection.
if [[ "$ALERT_MIGRATION" == 1 ]]; then
  daily_seen=0
  worker_seen=0
  for stack in $STACKS; do
    if [[ "$stack" == PaperPilot ]]; then
      if [[ "$daily_seen" == 1 || "$worker_seen" == 1 ]]; then
        echo "PP-57 failure-budget migration requires exactly one daily stack before the worker." >&2
        exit 1
      fi
      daily_seen=1
    elif [[ "$stack" == PaperPilotIntradayWorker ]]; then
      if [[ "$daily_seen" != 1 || "$worker_seen" == 1 ]]; then
        echo "PP-57 failure-budget migration requires PaperPilot before PaperPilotIntradayWorker in DEPLOY_STACKS." >&2
        exit 1
      fi
      worker_seen=1
    fi
  done
  if [[ "$worker_seen" != 1 ]]; then
    echo "PP-57 failure-budget migration requires PaperPilot before PaperPilotIntradayWorker in DEPLOY_STACKS." >&2
    exit 1
  fi
fi

# The intraday schedules follow the worker: after the worker stack, never on their own.
follow_worker() {
  [[ " $STACKS " == *" PaperPilotIntradayWorker "* && "${SCHEDULES_FOLLOW_WORKER:-}" == "on" ]]
}

if [[ "$MODE" == "diff" ]]; then
  if follow_worker; then
    bash "$REPO_ROOT/scripts/ci_deploy_schedules.sh" diff
  fi
  echo "Diff only (AUTO_DEPLOY=diff): nothing was deployed."
  exit 0
fi

# Deploy: create a change set per stack, check the change set itself, and execute
# exactly that change set. Nothing runs until every stack's change set has passed.
ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
if [[ -z "${AWS_ACCOUNT_ID:-}" || "$ACCOUNT" != "$AWS_ACCOUNT_ID" ]]; then
  echo "Signed in to an AWS account other than AWS_ACCOUNT_ID, or AWS_ACCOUNT_ID is missing." >&2
  exit 1
fi
REGION="${AWS_REGION:?AWS_REGION is required}"
CS_NAME="paperpilot-ci-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-1}"
DEPLOY_ROLE="arn:aws:iam::${ACCOUNT}:role/cdk-hnb659fds-deploy-role-${ACCOUNT}-${REGION}"
CREDS="$(aws sts assume-role --role-arn "$DEPLOY_ROLE" --role-session-name "$CS_NAME" \
  --query Credentials --output json)"

# CloudFormation calls as the CDK deploy role, which can read and run change sets.
cfn() {
  AWS_ACCESS_KEY_ID="$(jq -r .AccessKeyId <<<"$CREDS")" \
  AWS_SECRET_ACCESS_KEY="$(jq -r .SecretAccessKey <<<"$CREDS")" \
  AWS_SESSION_TOKEN="$(jq -r .SessionToken <<<"$CREDS")" \
    aws cloudformation "$@"
}

READY=()      # stack names, in order
READY_IDS=()  # the ID of each checked change set, executed by ID only
for stack in $STACKS; do
  stack_args "$stack"
  echo "::group::cdk prepare change set $stack"
  npx cdk deploy "$stack" "${ARGS[@]}" --method=prepare-change-set --change-set-name "$CS_NAME" \
    --require-approval never --no-color
  echo "::endgroup::"
  # Look the name up once to learn the change set's ID; from here on use only the ID.
  set +e
  cs_id="$(cfn describe-change-set --stack-name "$stack" --change-set-name "$CS_NAME" \
    --query ChangeSetId --output text 2> "$OUT_DIR/$stack.changeset.err")"
  rc=$?
  set -e
  if [[ $rc -ne 0 ]]; then
    if grep -q "ChangeSetNotFound" "$OUT_DIR/$stack.changeset.err"; then
      echo "$stack: no change set was created, so there is nothing to deploy."
      continue
    fi
    cat "$OUT_DIR/$stack.changeset.err" >&2
    exit 1
  fi
  cfn describe-change-set --change-set-name "$cs_id" --include-property-values --output json > "$OUT_DIR/$stack.changeset.json"
  cfn get-template --change-set-name "$cs_id" --template-stage Original \
    --query TemplateBody --output json > "$OUT_DIR/$stack.template.json"
  PREVIOUS=()
  if ! creatable "$stack"; then
    # The bot stacks' checks compare with what's deployed now. The dashboard's and the
    # agent stack's checks read only the change set and its own template, so a new stack
    # needs no "before".
    cfn get-template --stack-name "$stack" --template-stage Original \
      --query TemplateBody --output json > "$OUT_DIR/$stack.previous-template.json"
    cfn describe-stacks --stack-name "$stack" --query 'Stacks[0]' --output json > "$OUT_DIR/$stack.previous-stack.json"
    PREVIOUS=(--previous "$OUT_DIR/$stack.previous-template.json" "$OUT_DIR/$stack.previous-stack.json")
  fi
  ASSETS=()
  [[ "$stack" == PaperPilotAgentAccess ]] && ASSETS=(--assets "$OUT_DIR/cdk.out.$stack/$stack.assets.json")
  if ! python3 "$GUARD" --change-set "$stack" "$OUT_DIR/$stack.changeset.json" \
      "$OUT_DIR/$stack.template.json" --account "$ACCOUNT" "${PREVIOUS[@]}" "${ASSETS[@]}"; then
    cfn delete-change-set --change-set-name "$cs_id" || true
    exit 1
  fi
  READY+=("$stack")
  READY_IDS+=("$cs_id")
done

for i in "${!READY[@]}"; do
  stack="${READY[$i]}"
  cs_id="${READY_IDS[$i]}"
  echo "::group::execute change set $stack"
  # By ID: if the checked change set is gone or was replaced, this fails instead of
  # running something else.
  cfn execute-change-set --change-set-name "$cs_id"
  if [[ "$NEW" == *" $stack "* ]]; then
    want="CREATE_COMPLETE"
    cfn wait stack-create-complete --stack-name "$stack" || true
  else
    want="UPDATE_COMPLETE"
    cfn wait stack-update-complete --stack-name "$stack" || true
  fi
  status="$(cfn describe-stacks --stack-name "$stack" --query 'Stacks[0].StackStatus' --output text)"
  echo "$stack: $status"
  echo "::endgroup::"
  if [[ "$status" != "$want" ]]; then
    echo "$stack ended in $status after the change set ran." >&2
    exit 1
  fi
done
echo "Deployed the checked change sets: ${READY[*]:-none}"

# Point the intraday schedules at the worker version just published, each keeping its
# state. Runs even when the worker had no change, so schedules left behind catch up.
if follow_worker; then
  bash "$REPO_ROOT/scripts/ci_deploy_schedules.sh" deploy
fi
