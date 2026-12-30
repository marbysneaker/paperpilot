#!/usr/bin/env bash
# Run by scripts/ci_deploy.sh from infra/, right after the worker stack. Not meant for a laptop.
#
#   scripts/ci_deploy_schedules.sh diff     # show the planned move, deploy nothing
#   scripts/ci_deploy_schedules.sh deploy   # move the schedules to the worker's current version
#
# Points the nine intraday schedules (PaperPilotIntradaySchedules) at the worker version that
# the worker stack published last, and keeps every schedule ENABLED or DISABLED exactly as it
# is now: it reads each schedule's live state and passes it back as that schedule's state
# parameter. It never switches a schedule on or off, never changes the alert address or the
# worker's name, never moves to an older version and never touches a kill switch.
# scripts/ci_schedules_guard.py checks the plan, then the change set, then the live schedules
# and both stacks again just before the change set runs, then the schedules after it.
# It is not atomic: a switch made in the seconds between that last read and CloudFormation's
# write is overwritten. The kill switches still stop entries (docs/auto-deploy.md).
#
# Reads go through the CDK lookup role (read-only); the change set is run as the CDK deploy
# role, by its ID, like the other stacks in scripts/ci_deploy.sh.
set -euo pipefail

MODE="${1:-}"
if [[ "$MODE" != "diff" && "$MODE" != "deploy" ]]; then
  echo "usage: $0 diff|deploy" >&2
  exit 2
fi
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GUARD="$REPO_ROOT/scripts/ci_schedules_guard.py"
STACK="PaperPilotIntradaySchedules"
WORKER_STACK="PaperPilotIntradayWorker"
GROUP="paperpilot-intraday-paper"
NAMES=(
  paperpilot-intraday-scan paperpilot-intraday-monitor-open paperpilot-intraday-monitor-midday
  paperpilot-intraday-monitor-late paperpilot-intraday-early-exit paperpilot-intraday-regular-exit
  paperpilot-intraday-early-flat-check paperpilot-intraday-regular-flat-check paperpilot-intraday-missed-scan-check
)
APP=(--app "npx ts-node --prefer-ts-exts bin/paperpilot-intraday.ts")
OUT="${RUNNER_TEMP:-/tmp}/cdk-schedules"
mkdir -p "$OUT/live" "$OUT/before-run" "$OUT/after"

ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
if [[ -z "${AWS_ACCOUNT_ID:-}" || "$ACCOUNT" != "$AWS_ACCOUNT_ID" ]]; then
  echo "Signed in to an AWS account other than AWS_ACCOUNT_ID, or AWS_ACCOUNT_ID is missing." >&2
  exit 1
fi
REGION="${AWS_REGION:?AWS_REGION is required}"
SESSION="paperpilot-schedules-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-1}"

assume() {
  aws sts assume-role --role-arn "$1" --role-session-name "$SESSION" --query Credentials --output json
}
with_creds() {
  local creds="$1"; shift
  AWS_ACCESS_KEY_ID="$(jq -r .AccessKeyId <<<"$creds")" \
  AWS_SECRET_ACCESS_KEY="$(jq -r .SecretAccessKey <<<"$creds")" \
  AWS_SESSION_TOKEN="$(jq -r .SessionToken <<<"$creds")" \
    "$@"
}
LOOKUP_CREDS="$(assume "arn:aws:iam::${ACCOUNT}:role/cdk-hnb659fds-lookup-role-${ACCOUNT}-${REGION}")"
# Read-only calls, as the CDK lookup role (AWS ReadOnlyAccess).
reader() { with_creds "$LOOKUP_CREDS" aws "$@"; }

# Each schedule's live settings, one get-schedule JSON per schedule, into the folder $1.
read_schedules() {
  local dir="$1" name
  for name in "${NAMES[@]}"; do
    if ! reader scheduler get-schedule --group-name "$GROUP" --name "$name" --output json \
        > "$dir/$name.json" 2> "$dir/$name.err"; then
      echo "Can't read schedule $name:" >&2
      cat "$dir/$name.err" >&2
      exit 1
    fi
  done
}

# 1. Plan: the worker's current version, and every schedule's current state.
aws cloudformation describe-stacks --stack-name "$WORKER_STACK" --query 'Stacks[0]' --output json \
  > "$OUT/worker-stack.json"
if ! reader cloudformation describe-stacks --stack-name "$STACK" --query 'Stacks[0]' --output json \
    > "$OUT/schedules-stack.json" 2> "$OUT/schedules-stack.err"; then
  echo "Can't read stack $STACK:" >&2
  cat "$OUT/schedules-stack.err" >&2
  exit 1
fi
name="$(jq -r '[.Outputs[]? | select(.OutputKey == "PaperWorkerName") | .OutputValue] | if length == 1 then .[0] else "" end' "$OUT/worker-stack.json")"
version="$(jq -r '[.Outputs[]? | select(.OutputKey == "PaperWorkerVersion") | .OutputValue] | if length == 1 then .[0] else "" end' "$OUT/worker-stack.json")"
echo '{}' > "$OUT/worker-version.json"
if [[ "$name" =~ ^paperpilot-intraday-paper(-[a-zA-Z0-9_-]{1,35})?$ && "$version" =~ ^[1-9][0-9]{0,9}$ ]]; then
  reader lambda get-function-configuration --function-name "$name" --qualifier "$version" \
    --query '{FunctionName: FunctionName, Version: Version, FunctionArn: FunctionArn}' --output json \
    > "$OUT/worker-version.json" || echo '{}' > "$OUT/worker-version.json"
fi
read_schedules "$OUT/live"
python3 "$GUARD" plan "$OUT" "$OUT/worker-stack.json" "$OUT/schedules-stack.json" \
  "$OUT/worker-version.json" "$OUT/live" --account "$ACCOUNT"
PARAMS=()
while IFS= read -r line; do
  [[ -n "$line" ]] && PARAMS+=(--parameters "$line")
done < "$OUT/parameters.txt"

echo "::group::cdk diff $STACK"
npx cdk diff "$STACK" "${APP[@]}" "${PARAMS[@]}" --no-color
echo "::endgroup::"
if [[ "$MODE" == "diff" ]]; then
  echo "Diff only (AUTO_DEPLOY=diff): the schedules were not changed."
  exit 0
fi

# 2. Change set: prepared by cdk, checked, then run by its ID.
DEPLOY_CREDS="$(assume "arn:aws:iam::${ACCOUNT}:role/cdk-hnb659fds-deploy-role-${ACCOUNT}-${REGION}")"
cfn() { with_creds "$DEPLOY_CREDS" aws cloudformation "$@"; }
CS_NAME="paperpilot-ci-schedules-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-1}"
echo "::group::cdk prepare change set $STACK"
npx cdk deploy "$STACK" "${APP[@]}" "${PARAMS[@]}" --method=prepare-change-set \
  --change-set-name "$CS_NAME" --require-approval never --no-color
echo "::endgroup::"
set +e
cs_id="$(cfn describe-change-set --stack-name "$STACK" --change-set-name "$CS_NAME" \
  --query ChangeSetId --output text 2> "$OUT/changeset.err")"
rc=$?
set -e
if [[ $rc -ne 0 ]]; then
  if ! grep -q "ChangeSetNotFound" "$OUT/changeset.err"; then
    cat "$OUT/changeset.err" >&2
    exit 1
  fi
  echo "$STACK: no change set was created: the schedules already match the plan."
else
  cfn describe-change-set --change-set-name "$cs_id" --include-property-values --output json > "$OUT/changeset.json"
  cfn get-template --change-set-name "$cs_id" --template-stage Original \
    --query TemplateBody --output json > "$OUT/template.json"
  cfn get-template --stack-name "$STACK" --template-stage Original \
    --query TemplateBody --output json > "$OUT/previous-template.json"
  cfn describe-stacks --stack-name "$STACK" --query 'Stacks[0]' --output json > "$OUT/previous-stack.json"
  if ! python3 "$GUARD" check "$OUT/expected.json" "$OUT/changeset.json" "$OUT/template.json" \
      "$OUT/previous-template.json" "$OUT/previous-stack.json" --account "$ACCOUNT"; then
    cfn delete-change-set --change-set-name "$cs_id" || true
    exit 1
  fi
  # Someone may have switched or edited a schedule, or deployed a stack, since the plan;
  # then this change set would undo it. Stop instead. This read is the last one before
  # the change set runs: a switch after it isn't caught (see docs/auto-deploy.md).
  WINDOW_START="$(date -u +%H:%M:%SZ)"
  aws cloudformation describe-stacks --stack-name "$WORKER_STACK" --query 'Stacks[0]' --output json \
    > "$OUT/worker-stack-before-run.json"
  reader cloudformation describe-stacks --stack-name "$STACK" --query 'Stacks[0]' --output json \
    > "$OUT/schedules-stack-before-run.json"
  read_schedules "$OUT/before-run"
  if ! python3 "$GUARD" preflight "$OUT/expected.json" "$OUT/before-run" "$OUT/worker-stack-before-run.json" \
      "$OUT/schedules-stack-before-run.json" --account "$ACCOUNT"; then
    echo "Something changed while this deploy was getting ready. Nothing ran; run the workflow again." >&2
    cfn delete-change-set --change-set-name "$cs_id" || true
    exit 1
  fi
  echo "::group::execute change set $STACK"
  cfn execute-change-set --change-set-name "$cs_id"
  cfn wait stack-update-complete --stack-name "$STACK" || true
  status="$(cfn describe-stacks --stack-name "$STACK" --query 'Stacks[0].StackStatus' --output text)"
  echo "$STACK: $status"
  echo "::endgroup::"
  if [[ "$status" != "UPDATE_COMPLETE" ]]; then
    echo "$STACK ended in $status after the change set ran." >&2
    exit 1
  fi
fi

# 3. Afterwards: every schedule calls the new version and kept its state and settings.
read_schedules "$OUT/after"
python3 "$GUARD" live "$OUT/expected.json" "$OUT/after" --account "$ACCOUNT" --pinned
if [[ -n "${WINDOW_START:-}" ]]; then
  echo "CloudFormation wrote the schedules' states between $WINDOW_START and $(date -u +%H:%M:%SZ) (UTC):" \
    "a switch made in that window was overwritten with the state listed above. If you switched a schedule" \
    "then, switch it again."
fi
