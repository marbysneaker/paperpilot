from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("ci_deploy_guard", ROOT / "scripts" / "ci_deploy_guard.py")
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


def test_no_differences_is_safe():
    assert guard.problems("PaperPilot", "Stack PaperPilot\nThere were no differences\n") == []


def test_code_update_is_safe():
    diff = """Stack PaperPilot
Resources
[~] AWS::Lambda::Function WeeklyPaperTrade WeeklyPaperTrade1A2B3C4D
 └─ [~] Code
     └─ [~] .S3Key:
         ├─ [-] abc.zip
         └─ [+] def.zip
"""
    assert guard.problems("PaperPilot", diff) == []


def test_new_worker_version_and_retained_old_version_are_safe():
    diff = """Resources
[+] AWS::Lambda::Version Worker/CurrentVersion WorkerCurrentVersionNEW1234
[-] AWS::Lambda::Version WorkerCurrentVersionOLD5678 orphan
"""
    assert guard.problems("PaperPilotIntradayWorker", diff) == []


def test_kill_switch_change_is_blocked():
    diff = """Resources
[~] AWS::SSM::Parameter KillSwitch KillSwitch1A2B3C4D
 └─ [~] Value
     ├─ [-] off
     └─ [+] on
"""
    found = guard.problems("PaperPilot", diff)
    assert len(found) == 1 and "kill switch" in found[0]


def test_secret_change_is_blocked():
    diff = "[~] AWS::SecretsManager::Secret AlpacaPaperKeys AlpacaPaperKeysABCD\n"
    assert "Alpaca keys" in guard.problems("PaperPilot", diff)[0]


def test_schedule_change_is_blocked():
    diff = "[~] AWS::Scheduler::Schedule Scan ScanABCD\n"
    assert "schedule" in guard.problems("PaperPilotIntradaySchedules", diff)[0]


def test_email_subscription_removal_is_blocked():
    diff = "[-] AWS::SNS::Subscription Notifications/sub NotificationsSubABCD destroy\n"
    assert "removes a resource" in guard.problems("PaperPilot", diff)[0]


def test_replacement_is_blocked():
    diff = """[~] AWS::DynamoDB::Table AuditTable AuditTableABCD replace
 └─ [~] KeySchema (requires replacement)
"""
    found = guard.problems("PaperPilot", diff)
    assert found and all("replaces a resource" in f for f in found)


def test_missing_stack_is_blocked():
    assert guard.problems("PaperPilot", "Stack PaperPilot does not exist\n")


def test_main_exit_codes(tmp_path):
    ok = tmp_path / "ok.txt"
    ok.write_text("There were no differences\n")
    bad = tmp_path / "bad.txt"
    bad.write_text("[~] AWS::SSM::Parameter KillSwitch KillSwitchABCD\n")
    assert guard.main(["x", "PaperPilot", str(ok)]) == 0
    assert guard.main(["x", "PaperPilot", str(bad)]) == 1
