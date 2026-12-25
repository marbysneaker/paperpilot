#!/usr/bin/env bash
# Run by .github/workflows/deploy.yml from infra/. Not meant for a laptop.
#
#   scripts/ci_deploy.sh diff     # show what a deploy would change, deploy nothing
#   scripts/ci_deploy.sh deploy   # diff, check the diff, then deploy
#
# Only updates stacks that already exist in the account and region. It never
# deletes a stack, never runs `aws lambda invoke`, never writes the kill switch,
# and never deploys PaperPilotIntradaySchedules (that one stays a reviewed, manual step).
#
# Environment (set by the workflow from GitHub secrets and variables):
#   DEPLOY_STACKS            space-separated; default "PaperPilot PaperPilotIntradayWorker"
#   NOTIFY_EMAIL             alert email the stacks were deployed with (required)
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
  python3 "$GUARD" "$stack" "$OUT_DIR/$stack.txt"
done

if [[ "$MODE" == "diff" ]]; then
  echo "Diff only (AUTO_DEPLOY=diff): nothing was deployed."
  exit 0
fi

for stack in $STACKS; do
  stack_args "$stack"
  echo "::group::cdk deploy $stack"
  npx cdk deploy "$stack" "${ARGS[@]}" --require-approval never --no-color
  echo "::endgroup::"
done
echo "Deployed: $STACKS"
