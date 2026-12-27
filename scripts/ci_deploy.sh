#!/usr/bin/env bash
# Run by .github/workflows/deploy.yml from infra/. Not meant for a laptop.
#
#   scripts/ci_deploy.sh diff     # show what a deploy would change, deploy nothing
#   scripts/ci_deploy.sh deploy   # diff and check it, then create a change set per stack,
#                                 # check that change set, and execute exactly it
#
# Only updates stacks that already exist in the account and region. It never
# deletes a stack, never runs `aws lambda invoke`, never writes the kill switch,
# and never deploys PaperPilotIntradaySchedules (that one stays a reviewed, manual step).
#
# Environment (set by the workflow from GitHub secrets and variables):
#   DEPLOY_STACKS            space-separated; default "PaperPilot PaperPilotIntradayWorker"
#   NOTIFY_EMAIL             alert email the stacks were deployed with (required)
#   AWS_ACCOUNT_ID           the only AWS account a deploy may run in (required to deploy)
#   INTRADAY_EXPECTED_ACCOUNT  Alpaca paper account (PA...), required for PaperPilotIntradayWorker
#   DAILY_BUDGET, DAILY_CADENCE, DAILY_SKIP_RESERVED_CONCURRENCY          optional
#   INTRADAY_BUDGET, INTRADAY_LOSS_LIMIT, INTRADAY_SKIP_RESERVED_CONCURRENCY  optional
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

STACKS="${DEPLOY_STACKS:-PaperPilot PaperPilotIntradayWorker}"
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
      if [[ -z "${INTRADAY_EXPECTED_ACCOUNT:-}" ]]; then
        echo "INTRADAY_EXPECTED_ACCOUNT secret is missing (needed for PaperPilotIntradayWorker)." >&2
        return 1
      fi
      ARGS+=(--app "npx ts-node --prefer-ts-exts bin/paperpilot-intraday-worker.ts")
      ARGS+=(-c "expectedAccount=$INTRADAY_EXPECTED_ACCOUNT" -c "notifyEmail=$NOTIFY_EMAIL")
      [[ -n "${INTRADAY_BUDGET:-}" ]] && ARGS+=(-c "budget=$INTRADAY_BUDGET")
      [[ -n "${INTRADAY_LOSS_LIMIT:-}" ]] && ARGS+=(-c "lossLimit=$INTRADAY_LOSS_LIMIT")
      [[ "${INTRADAY_SKIP_RESERVED_CONCURRENCY:-}" == "true" ]] && ARGS+=(-c "skipReservedConcurrency=true")
      ;;
    PaperPilotIntradaySchedules)
      echo "PaperPilotIntradaySchedules is never deployed automatically: an update can switch enabled schedules off. Deploy it by hand." >&2
      return 1
      ;;
    *)
      echo "Unknown stack '$stack'. Allowed: PaperPilot PaperPilotIntradayWorker" >&2
      return 1
      ;;
  esac
  return 0
}

# Check every stack before deploying any of them.
for stack in $STACKS; do
  stack_args "$stack"
  status="$(aws cloudformation describe-stacks --stack-name "$stack" \
    --query 'Stacks[0].StackStatus' --output text 2>/dev/null || true)"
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
done

if [[ "$MODE" == "diff" ]]; then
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
  cfn get-template --stack-name "$stack" --template-stage Original \
    --query TemplateBody --output json > "$OUT_DIR/$stack.previous-template.json"
  cfn describe-stacks --stack-name "$stack" --query 'Stacks[0]' --output json > "$OUT_DIR/$stack.previous-stack.json"
  cfn get-template --change-set-name "$cs_id" --template-stage Original \
    --query TemplateBody --output json > "$OUT_DIR/$stack.template.json"
  if ! python3 "$GUARD" --change-set "$stack" "$OUT_DIR/$stack.changeset.json" \
      "$OUT_DIR/$stack.template.json" --account "$ACCOUNT" \
      --previous "$OUT_DIR/$stack.previous-template.json" "$OUT_DIR/$stack.previous-stack.json"; then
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
  cfn wait stack-update-complete --stack-name "$stack"
  status="$(cfn describe-stacks --stack-name "$stack" --query 'Stacks[0].StackStatus' --output text)"
  echo "$stack: $status"
  echo "::endgroup::"
  if [[ "$status" != "UPDATE_COMPLETE" ]]; then
    echo "$stack ended in $status after the change set ran." >&2
    exit 1
  fi
done
echo "Deployed the checked change sets: ${READY[*]:-none}"
