"""scripts/ci_deploy_schedules.sh (and its call from scripts/ci_deploy.sh) with fake `aws` and `npx`.

No AWS, no CDK: the fakes answer from files and log every call. They check that the
schedules follow the worker's version, keep each live state, and stop when anything
doesn't match.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

import schedules_fixtures as fx

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "scripts" / "ci_deploy.sh"
SCHEDULES = ROOT / "scripts" / "ci_deploy_schedules.sh"
MIXED = fx.states()

pytestmark = pytest.mark.skipif(shutil.which("bash") is None or shutil.which("jq") is None,
                                reason="needs bash and jq")

FAKE_AWS = r'''#!/usr/bin/env bash
echo "aws $* key=${AWS_ACCESS_KEY_ID:-none}" >> "$FAKE_LOG"
args="$*"
case "$args" in
  "sts get-caller-identity"*) echo "$FAKE_ACCOUNT" ;;
  "sts assume-role --role-arn "*lookup-role*) echo '{"AccessKeyId":"LOOKUP","SecretAccessKey":"S","SessionToken":"T"}' ;;
  "sts assume-role"*) echo '{"AccessKeyId":"DEPLOY","SecretAccessKey":"S","SessionToken":"T"}' ;;
  "cloudformation describe-stacks --stack-name "*" --query Stacks[0].StackStatus"*)
    f="$FAKE_DIR/status-$4"
    if [[ -f "$f" ]]; then cat "$f"; else echo "Stack with id $4 does not exist" >&2; exit 254; fi ;;
  "cloudformation describe-stacks --stack-name PaperPilotIntradayWorker --query Stacks[0] "*)
    cat "$FAKE_DIR/worker-stack.json" ;;
  "cloudformation describe-stacks --stack-name PaperPilotIntradaySchedules --query Stacks[0] "*)
    if [[ -f "$FAKE_DIR/denied-schedules" ]]; then echo "An error occurred (AccessDenied)" >&2; exit 254; fi
    cat "$FAKE_DIR/schedules-stack.json" ;;
  "lambda get-function-configuration"*) cat "$FAKE_DIR/worker-version.json" ;;
  "scheduler get-schedule --group-name paperpilot-intraday-paper --name "*)
    f="$FAKE_DIR/live/$6.json"
    if [[ -f "$f" ]]; then cat "$f"; else echo "ResourceNotFoundException" >&2; exit 254; fi
    if [[ -f "$FAKE_DIR/bump-worker-after-plan" && "$6" == "paperpilot-intraday-missed-scan-check" ]]; then
      rm "$FAKE_DIR/bump-worker-after-plan"
      jq '(.Outputs[] | select(.OutputKey == "PaperWorkerVersion") | .OutputValue) = "6"' \
        "$FAKE_DIR/worker-stack.json" > "$FAKE_DIR/x" && mv "$FAKE_DIR/x" "$FAKE_DIR/worker-stack.json"
    fi
    # A person switching a schedule while the deploy gets ready.
    if [[ -f "$FAKE_DIR/flip-after-plan" && "$6" == "paperpilot-intraday-missed-scan-check" ]]; then
      rm "$FAKE_DIR/flip-after-plan"
      jq '.State = "ENABLED"' "$FAKE_DIR/live/paperpilot-intraday-monitor-open.json" > "$FAKE_DIR/x" \
        && mv "$FAKE_DIR/x" "$FAKE_DIR/live/paperpilot-intraday-monitor-open.json"
    fi ;;
  "cloudformation describe-change-set --stack-name "*)
    if [[ -f "$FAKE_DIR/no-cs-$4" ]]; then echo "An error occurred (ChangeSetNotFound)" >&2; exit 254; fi
    echo "$FAKE_CS_ID" ;;
  "cloudformation describe-change-set --change-set-name "*) cat "$FAKE_DIR/changeset.json" ;;
  "cloudformation get-template --change-set-name "*) cat "$FAKE_DIR/template.json" ;;
  "cloudformation get-template --stack-name "*) cat "$FAKE_DIR/previous-template.json" ;;
  "cloudformation execute-change-set "*)
    echo "$FAKE_FINAL" > "$FAKE_DIR/status-PaperPilotIntradaySchedules"
    if [[ "$FAKE_FINAL" == "UPDATE_COMPLETE" ]]; then cp "$FAKE_DIR"/after/*.json "$FAKE_DIR/live/"; fi ;;
  "cloudformation wait "*) ;;
  "cloudformation delete-change-set "*) ;;
  *) echo "unexpected aws call: $args" >&2; exit 99 ;;
esac
'''

FAKE_NPX = r'''#!/usr/bin/env bash
echo "npx $*" >> "$FAKE_LOG"
if [[ "$2" == "diff" ]]; then printf 'Stack %s\nThere were no differences\n' "$3"; fi
'''


def setup(tmp_path, live=MIXED, after=None, worker="5", deployed="3", final="UPDATE_COMPLETE",
          change_set=None, template=None, worker_version=None):
    fake, bin_dir = tmp_path / "fake", tmp_path / "bin"
    for d in (fake, bin_dir, fake / "live", fake / "after"):
        d.mkdir(parents=True)
    for name, body in (("aws", FAKE_AWS), ("npx", FAKE_NPX)):
        p = bin_dir / name
        p.write_text(body)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    files = {
        "worker-stack.json": fx.worker_stack(worker),
        "schedules-stack.json": fx.schedules_stack(deployed),
        "worker-version.json": worker_version if worker_version is not None else fx.worker_version(worker),
        "changeset.json": change_set if change_set is not None else fx.change_set(live, worker),
        "template.json": json.dumps(template if template is not None else fx.template()),
        "previous-template.json": json.dumps(fx.previous_template()),
    }
    for name, data in files.items():
        (fake / name).write_text(json.dumps(data))
    (fake / "status-PaperPilotIntradaySchedules").write_text("UPDATE_COMPLETE\n")
    for name, s in fx.live(live, version=deployed).items():
        (fake / "live" / f"{name}.json").write_text(json.dumps(s))
    for name, s in fx.live(after if after is not None else live, version=worker).items():
        (fake / "after" / f"{name}.json").write_text(json.dumps(s))
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp_path),
        "FAKE_LOG": str(tmp_path / "calls.log"), "FAKE_DIR": str(fake), "FAKE_ACCOUNT": fx.ACCOUNT,
        "FAKE_CS_ID": fx.CS_ID, "FAKE_FINAL": final, "RUNNER_TEMP": str(tmp_path),
        "AWS_ACCOUNT_ID": fx.ACCOUNT, "AWS_REGION": "us-west-2", "NOTIFY_EMAIL": "alerts@example.com",
        "INTRADAY_EXPECTED_ACCOUNT": "PA0TEST000", "SCHEDULES_FOLLOW_WORKER": "on",
    }
    return fake, env


def run(script, mode, env, tmp_path, **over):
    r = subprocess.run(["bash", str(script), mode], cwd=ROOT / "infra", env={**env, **over},
                       capture_output=True, text=True, timeout=60)
    log = (tmp_path / "calls.log").read_text() if (tmp_path / "calls.log").exists() else ""
    return r, log


def test_script_names_match_the_guard():
    text = SCHEDULES.read_text()
    block = text[text.index("NAMES=("):text.index(")", text.index("NAMES=("))]
    assert re.findall(r"paperpilot-intraday-[a-z-]+", block) == fx.NAMES


def test_deploy_moves_the_version_and_keeps_every_state(tmp_path):
    fake, env = setup(tmp_path)
    r, log = run(SCHEDULES, "deploy", env, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "from worker version 3 to 5" in r.stdout
    assert "all nine schedules call worker version 5 and kept their state" in r.stdout
    deploy = next(line for line in log.splitlines() if line.startswith("npx cdk deploy"))
    assert "PaperPilotIntradaySchedules:PaperWorkerVersion=5" in deploy
    assert "PaperPilotIntradaySchedules:ScanState=ENABLED" in deploy
    assert "PaperPilotIntradaySchedules:MonitorOpenState=DISABLED" in deploy
    assert "AlertEmail" not in deploy and "PaperWorkerName" not in deploy
    assert "bin/paperpilot-intraday.ts" in deploy and "--method=prepare-change-set" in deploy
    assert f"execute-change-set --change-set-name {fx.CS_ID}" in log
    # Schedules are read as the read-only lookup role; the change set runs as the deploy role.
    assert all("key=LOOKUP" in line for line in log.splitlines() if "scheduler get-schedule" in line)
    assert all("key=DEPLOY" in line for line in log.splitlines() if "execute-change-set" in line)
    # Nothing writes a schedule, a kill switch or invokes a Lambda directly.
    for word in ("update-schedule", "create-schedule", "delete-schedule", "ssm put-parameter", "lambda invoke"):
        assert word not in log


def test_diff_mode_changes_nothing(tmp_path):
    _, env = setup(tmp_path)
    r, log = run(SCHEDULES, "diff", env, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "cdk diff PaperPilotIntradaySchedules" in log
    assert "cdk deploy" not in log and "execute-change-set" not in log and "assume-role --role-arn arn:aws:iam::123456789012:role/cdk-hnb659fds-deploy-role" not in log


def test_a_schedule_switched_during_the_deploy_stops_it(tmp_path):
    fake, env = setup(tmp_path)
    # The flip happens on the last read of the plan, so the plan saw the old state.
    (fake / "flip-after-plan").write_text("")
    r, log = run(SCHEDULES, "deploy", env, tmp_path)
    assert r.returncode == 1
    assert "changed while this deploy was getting ready" in r.stderr
    assert "monitor-open is ENABLED, but it was DISABLED" in r.stdout
    assert "execute-change-set" not in log and "delete-change-set" in log


def test_a_change_set_that_switches_a_schedule_is_deleted_not_run(tmp_path):
    cs = fx.change_set(MIXED)
    for p in cs["Parameters"]:
        if p["ParameterKey"] == "ScanState":
            p["ParameterValue"] = "DISABLED"
    _, env = setup(tmp_path, change_set=cs)
    r, log = run(SCHEDULES, "deploy", env, tmp_path)
    assert r.returncode == 1 and "ScanState isn't the planned value" in r.stdout
    assert "execute-change-set" not in log and "delete-change-set" in log


def test_a_worker_version_that_isnt_published_stops_before_cdk(tmp_path):
    _, env = setup(tmp_path, worker_version={})
    r, log = run(SCHEDULES, "deploy", env, tmp_path)
    assert r.returncode == 1 and "isn't a published version" in r.stdout
    assert "npx" not in log


def test_moving_back_to_an_older_version_stops(tmp_path):
    _, env = setup(tmp_path, worker="2", deployed="3")
    r, log = run(SCHEDULES, "deploy", env, tmp_path)
    assert r.returncode == 1 and "older" in r.stdout and "npx" not in log


def test_an_unreadable_schedules_stack_stops(tmp_path):
    fake, env = setup(tmp_path)
    (fake / "denied-schedules").write_text("")
    r, log = run(SCHEDULES, "deploy", env, tmp_path)
    assert r.returncode == 1 and "AccessDenied" in r.stderr and "npx" not in log


def test_a_failed_update_fails_the_run(tmp_path):
    _, env = setup(tmp_path, final="UPDATE_ROLLBACK_COMPLETE")
    r, _ = run(SCHEDULES, "deploy", env, tmp_path)
    assert r.returncode == 1 and "UPDATE_ROLLBACK_COMPLETE" in r.stderr


def test_a_state_that_changed_in_the_update_fails_the_run(tmp_path):
    _, env = setup(tmp_path, after=fx.states(enabled=()))
    r, _ = run(SCHEDULES, "deploy", env, tmp_path)
    assert r.returncode == 1 and "paperpilot-intraday-scan is DISABLED, but it was ENABLED" in r.stdout


def test_no_change_set_still_checks_the_live_schedules(tmp_path):
    fake, env = setup(tmp_path, worker="3", deployed="3")
    (fake / "no-cs-PaperPilotIntradaySchedules").write_text("")
    r, log = run(SCHEDULES, "deploy", env, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "already match the plan" in r.stdout and "execute-change-set" not in log
    assert "all nine schedules call worker version 3" in r.stdout


def test_a_newer_worker_deployed_during_the_run_stops_it(tmp_path):
    fake, env = setup(tmp_path)
    # Another deploy publishes version 6 between the plan and the change set.
    (fake / "bump-worker-after-plan").write_text("")
    r, log = run(SCHEDULES, "deploy", env, tmp_path)
    assert r.returncode == 1 and "worker stack changed since the plan" in r.stdout
    assert "execute-change-set" not in log


def test_a_switch_after_the_change_set_ran_is_reported(tmp_path):
    # The person switches the scan off after CloudFormation wrote it: the run fails and says so.
    _, env = setup(tmp_path, after=fx.states(enabled=()))
    r, _ = run(SCHEDULES, "deploy", env, tmp_path)
    assert r.returncode == 1 and "paperpilot-intraday-scan is DISABLED, but it was ENABLED" in r.stdout


def test_a_switch_between_the_last_read_and_the_write_is_the_documented_gap(tmp_path):
    # Not atomic: a switch landing after the preflight read and before CloudFormation's write is
    # overwritten with the planned state, so the afterwards check passes. The run names the window
    # so the person can check, and the docs and guard say so; the kill switches are untouched.
    _, env = setup(tmp_path)
    r, log = run(SCHEDULES, "deploy", env, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "a switch made in that window was overwritten" in r.stdout
    assert "ssm" not in log
    assert "Not atomic" in (ROOT / "scripts" / "ci_schedules_guard.py").read_text()
    assert "not atomic" in (ROOT / "docs" / "auto-deploy.md").read_text()


# --- called from scripts/ci_deploy.sh ----------------------------------------------

def _bot_stacks(fake):
    for s in ("PaperPilot", "PaperPilotIntradayWorker"):
        (fake / f"status-{s}").write_text("UPDATE_COMPLETE\n")
        (fake / f"no-cs-{s}").write_text("")   # nothing to deploy on the bot stacks


def test_deploy_runs_the_schedules_after_the_worker(tmp_path):
    fake, env = setup(tmp_path)
    _bot_stacks(fake)
    r, log = run(DEPLOY, "deploy", env, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    lines = log.splitlines()
    worker = max(i for i, line in enumerate(lines) if "cdk deploy PaperPilotIntradayWorker" in line)
    schedules = min(i for i, line in enumerate(lines) if "cdk deploy PaperPilotIntradaySchedules" in line)
    assert worker < schedules
    assert "all nine schedules call worker version 5" in r.stdout


def test_diff_mode_shows_the_schedules_plan(tmp_path):
    fake, env = setup(tmp_path)
    _bot_stacks(fake)
    r, log = run(DEPLOY, "diff", env, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "cdk diff PaperPilotIntradaySchedules" in log and "cdk deploy" not in log


@pytest.mark.parametrize("value", ["", "off", "true", "ON", "yes"])
def test_schedules_stay_put_unless_the_variable_is_on(tmp_path, value):
    # Opt-in: only the exact value "on" lets a deploy touch the schedules.
    fake, env = setup(tmp_path)
    _bot_stacks(fake)
    r, log = run(DEPLOY, "deploy", env, tmp_path, SCHEDULES_FOLLOW_WORKER=value)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PaperPilotIntradaySchedules" not in log and "scheduler" not in log


def test_schedules_dont_run_without_the_worker(tmp_path):
    fake, env = setup(tmp_path)
    _bot_stacks(fake)
    r, log = run(DEPLOY, "deploy", env, tmp_path, DEPLOY_STACKS="PaperPilot")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PaperPilotIntradaySchedules" not in log


def test_schedules_stack_is_never_listed_in_deploy_stacks(tmp_path):
    _, env = setup(tmp_path)
    r, log = run(DEPLOY, "diff", env, tmp_path, DEPLOY_STACKS="PaperPilotIntradaySchedules")
    assert r.returncode != 0 and "follows the worker stack on its own" in r.stderr
    assert "cdk" not in log
