"""scripts/ci_deploy.sh with fake `aws` and `npx`: which stacks it may create, and when it stops.

No AWS, no CDK: the fakes answer from files and log every call they get.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "ci_deploy.sh"
ACCOUNT = "123456789012"
FIXTURES = ROOT / "tests" / "fixtures"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None or shutil.which("jq") is None,
                                reason="needs bash and jq")

FAKE_AWS = r'''#!/usr/bin/env bash
echo "aws $*" >> "$FAKE_LOG"
args="$*"
case "$args" in
  "sts get-caller-identity"*) echo "$FAKE_ACCOUNT" ;;
  "sts assume-role"*) echo '{"AccessKeyId":"AK","SecretAccessKey":"SK","SessionToken":"ST"}' ;;
  "cloudformation describe-stacks --stack-name "*" --query Stacks[0].StackStatus"*)
    stack="$4"
    f="$FAKE_DIR/status-$stack"
    if [[ -f "$FAKE_DIR/denied-$stack" ]]; then echo "An error occurred (AccessDenied)" >&2; exit 254; fi
    if [[ -f "$f" ]]; then cat "$f"; else echo "An error occurred (ValidationError): Stack with id $stack does not exist" >&2; exit 254; fi ;;
  "cloudformation describe-stacks --stack-name "*) echo '{}' ;;
  "cloudformation describe-change-set --stack-name "*) echo "$FAKE_CS_ID" ;;
  "cloudformation describe-change-set --change-set-name "*) cat "$FAKE_DIR/changeset.json" ;;
  "cloudformation get-template --change-set-name "*) cat "$FAKE_DIR/template.json" ;;
  "cloudformation get-template --stack-name "*) echo '{}' ;;
  "cloudformation execute-change-set "*)
    stack="$(cat "$FAKE_DIR/executing")"; echo "$FAKE_FINAL" > "$FAKE_DIR/status-$stack" ;;
  "cloudformation wait "*) ;;
  "cloudformation delete-change-set "*) ;;
  *) echo "unexpected aws call: $args" >&2; exit 99 ;;
esac
'''

FAKE_NPX = r'''#!/usr/bin/env bash
echo "npx $*" >> "$FAKE_LOG"
if [[ "$2" == "diff" ]]; then cat "$FAKE_DIR/diff-$3.txt"; fi
if [[ "$2" == "deploy" ]]; then echo "$3" > "$FAKE_DIR/executing"; fi
'''


def run(tmp_path, mode, env_over, statuses=None, denied=(), diffs=None, final="CREATE_COMPLETE"):
    fake = tmp_path / "fake"
    bin_dir = tmp_path / "bin"
    fake.mkdir()
    bin_dir.mkdir()
    for name, body in (("aws", FAKE_AWS), ("npx", FAKE_NPX)):
        p = bin_dir / name
        p.write_text(body)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    for stack, status in (statuses or {}).items():
        (fake / f"status-{stack}").write_text(status + "\n")
    for stack in denied:
        (fake / f"denied-{stack}").write_text("")
    for stack, text in (diffs or {}).items():
        (fake / f"diff-{stack}.txt").write_text(text)
    template = json.loads((FIXTURES / "dashboard" / "template.json").read_text())
    (fake / "template.json").write_text(json.dumps(json.dumps(template)))  # TemplateBody as a JSON string
    cs_id = (f"arn:aws:cloudformation:us-west-2:{ACCOUNT}:changeSet/paperpilot-ci-1-1/"
             "11111111-2222-3333-4444-555555555555")
    changes = [{"Type": "Resource", "ResourceChange": {"Action": "Add", "LogicalResourceId": k,
               "ResourceType": r["Type"], "Replacement": "False", "Scope": [], "Details": []}}
               for k, r in template["Resources"].items()]
    (fake / "changeset.json").write_text(json.dumps({
        "StackName": "PaperPilotDashboard", "ChangeSetId": cs_id,
        "StackId": f"arn:aws:cloudformation:us-west-2:{ACCOUNT}:stack/PaperPilotDashboard/"
                   "66666666-7777-8888-9999-000000000000",
        "Status": "CREATE_COMPLETE", "ExecutionStatus": "AVAILABLE", "Changes": changes}))
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp_path),
        "FAKE_LOG": str(tmp_path / "calls.log"), "FAKE_DIR": str(fake), "FAKE_ACCOUNT": ACCOUNT,
        "FAKE_CS_ID": cs_id, "FAKE_FINAL": final, "RUNNER_TEMP": str(tmp_path),
        "AWS_ACCOUNT_ID": ACCOUNT, "AWS_REGION": "us-west-2", "NOTIFY_EMAIL": "alerts@example.com",
        **env_over,
    }
    r = subprocess.run(["bash", str(SCRIPT), mode], cwd=ROOT / "infra", env=env,
                       capture_output=True, text=True, timeout=60)
    log = (tmp_path / "calls.log").read_text() if (tmp_path / "calls.log").exists() else ""
    return r, log


# The table names match the placeholders the fixture template was synthesized with.
DASH_ENV = {"DEPLOY_STACKS": "PaperPilotDashboard", "DASHBOARD_DAILY_TABLE": "T1-abc",
            "DASHBOARD_INTRADAY_TABLE": "T2-abc", "DASHBOARD_AUTH_PREFIX": "paperpilot-test"}
DASH_DIFF = {"PaperPilotDashboard": (FIXTURES / "cdk_diff" / "dashboard_new_stack.txt").read_text()}


def test_new_dashboard_is_created_after_its_change_set_passes(tmp_path):
    r, log = run(tmp_path, "deploy", DASH_ENV, diffs=DASH_DIFF)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "this run creates it" in r.stdout and "PaperPilotDashboard: CREATE_COMPLETE" in r.stdout
    assert "bin/paperpilot-dashboard.ts" in log and "authDomainPrefix=paperpilot-test" in log
    assert "execute-change-set --change-set-name arn:aws:cloudformation" in log
    assert "wait stack-create-complete" in log and "get-template --stack-name" not in log


def test_dashboard_reading_other_tables_than_the_variables_stops(tmp_path):
    env = {**DASH_ENV, "DASHBOARD_DAILY_TABLE": "PaperPilot-AuditTable-OTHER"}
    r, log = run(tmp_path, "deploy", env, diffs=DASH_DIFF)
    assert r.returncode == 1 and "two bot tables" in r.stdout
    assert "execute-change-set" not in log


def test_dashboard_diff_mode_deploys_nothing(tmp_path):
    r, log = run(tmp_path, "diff", DASH_ENV, diffs=DASH_DIFF)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "execute-change-set" not in log and "cdk deploy" not in log


def test_access_error_is_never_taken_for_a_new_stack(tmp_path):
    r, log = run(tmp_path, "diff", DASH_ENV, denied=["PaperPilotDashboard"], diffs=DASH_DIFF)
    assert r.returncode == 1 and "AccessDenied" in r.stderr
    assert "cdk diff" not in log


def test_failed_create_stops_the_run(tmp_path):
    r, _ = run(tmp_path, "deploy", DASH_ENV, diffs=DASH_DIFF, final="ROLLBACK_COMPLETE")
    assert r.returncode == 1 and "ROLLBACK_COMPLETE" in r.stderr


def test_dashboard_needs_its_variables(tmp_path):
    env = {**DASH_ENV, "DASHBOARD_AUTH_PREFIX": ""}
    r, log = run(tmp_path, "diff", env, diffs=DASH_DIFF)
    assert r.returncode != 0 and "DASHBOARD_AUTH_PREFIX" in r.stderr
    assert "cdk diff" not in log


def test_bot_stack_still_is_never_created(tmp_path):
    r, log = run(tmp_path, "diff", {"DEPLOY_STACKS": "PaperPilot"})
    assert r.returncode == 1 and "first deploy is done by hand" in r.stderr
    assert "cdk diff" not in log


def test_dashboard_joins_the_default_list_only_when_set_up(tmp_path):
    statuses = {"PaperPilot": "UPDATE_COMPLETE", "PaperPilotIntradayWorker": "UPDATE_COMPLETE"}
    diffs = {s: f"Stack {s}\nThere were no differences\n" for s in statuses}
    base = {}
    (tmp_path / "a").mkdir()
    r, log = run(tmp_path / "a", "diff", base, statuses=statuses, diffs=diffs)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PaperPilotDashboard" not in log
    assert "expectedAccount=" not in log
    assert "INTRADAY_EXPECTED_ACCOUNT" not in (r.stdout + r.stderr)
    (tmp_path / "b").mkdir()
    env = {**base, **{k: v for k, v in DASH_ENV.items() if k != "DEPLOY_STACKS"}}
    r, log = run(tmp_path / "b", "diff", env, statuses=statuses, diffs={**diffs, **DASH_DIFF})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "cdk diff PaperPilotDashboard" in log
