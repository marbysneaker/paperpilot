from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("ci_deploy_guard", ROOT / "scripts" / "ci_deploy_guard.py")
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

# Real `cdk diff --no-color` output (aws-cdk 2.1151.0), made with `cdk diff --template`
# against templates synthesized from this repo, including the build output around it.
FIXTURES = ROOT / "tests" / "fixtures" / "cdk_diff"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def lambda_diff(stack: str, prop_block: str) -> str:
    return (f"Stack {stack}\nResources\n"
            "[~] AWS::Lambda::Function PaperPilot/WeeklyPaperTrade WeeklyPaperTrade22736586\n"
            f"{prop_block}\n\n"
            "✨  Number of stacks with differences: 1\n")


# --- allowed -------------------------------------------------------------------

def test_no_differences_is_safe():
    diff = "Stack PaperPilot\nThere were no differences\n\n✨  Number of stacks with differences: 0\n"
    assert guard.problems("PaperPilot", diff) == []


def test_real_code_only_update_is_safe():
    # Includes pip's coloured warning and bundling lines before the header.
    assert guard.problems("PaperPilot", fixture("daily_code_only.txt")) == []


def test_real_worker_new_version_is_safe():
    # New version, old one retained (orphan), EventInvokeConfig follows the version, output changes.
    assert guard.problems("PaperPilotIntradayWorker", fixture("worker_new_version.txt")) == []


# --- Lambda settings that redirect or loosen the bots ----------------------------

def test_real_env_and_concurrency_change_is_blocked():
    found = guard.problems("PaperPilot", fixture("daily_env_and_concurrency.txt"))
    assert len(found) == 1
    assert "Environment" in found[0] and "ReservedConcurrentExecutions" in found[0]


def test_real_reserved_concurrency_removal_is_blocked():
    found = guard.problems("PaperPilotIntradayWorker", fixture("worker_concurrency_off.txt"))
    assert any("ReservedConcurrentExecutions" in f for f in found)


@pytest.mark.parametrize("var, old, new", [
    ("KILL_SWITCH_PARAM", "/paperpilot/kill-switch", "/paperpilot/other"),
    ("SECRET_ID", "paperpilot/alpaca-paper", "paperpilot/other"),
    ("APCA_API_BASE_URL", "https://paper-api.alpaca.markets", "https://api.alpaca.markets"),
    ("BUDGET", "500", "5000"),
    ("LOSS_LIMIT", "25", "250"),
    ("EXPECTED_ACCOUNT", "PA000000000", "PA999999999"),
])
def test_lambda_environment_change_is_blocked(var, old, new):
    block = (" ├─ [~] Code\n │   └─ [~] .S3Key:\n │       ├─ [-] a.zip\n │       └─ [+] b.zip\n"
             f" └─ [~] Environment\n     └─ [~] .Variables:\n         └─ [~] .{var}:\n"
             f"             ├─ [-] {old}\n             └─ [+] {new}")
    found = guard.problems("PaperPilot", lambda_diff("PaperPilot", block))
    assert len(found) == 1 and "Environment" in found[0]


@pytest.mark.parametrize("prop", ["Role", "Timeout", "Runtime", "Handler", "Architectures"])
def test_other_lambda_setting_is_blocked(prop):
    block = f" └─ [~] {prop}\n     ├─ [-] x\n     └─ [+] y"
    assert prop in guard.problems("PaperPilot", lambda_diff("PaperPilot", block))[0]


def test_lambda_with_no_properties_is_blocked():
    diff = ("Stack PaperPilot\nResources\n"
            "[~] AWS::Lambda::Function PaperPilot/WeeklyPaperTrade WeeklyPaperTrade22736586\n")
    assert guard.problems("PaperPilot", diff)


# --- protected and unlisted resources --------------------------------------------

@pytest.mark.parametrize("rtype, words", [
    ("AWS::SSM::Parameter", "kill switch"),
    ("AWS::SecretsManager::Secret", "Alpaca keys"),
    ("AWS::Scheduler::Schedule", "schedule"),
])
@pytest.mark.parametrize("op", ["+", "~", "-"])
def test_protected_resource_is_blocked(rtype, words, op):
    diff = f"Stack PaperPilot\nResources\n[{op}] {rtype} PaperPilot/X XABCD\n"
    found = guard.problems("PaperPilot", diff)
    assert len(found) == 1 and words in found[0]


def test_coloured_kill_switch_line_is_still_blocked():
    diff = "Stack PaperPilot\nResources\n\x1b[33m[~]\x1b[39m AWS::SSM::Parameter PaperPilot/KillSwitch KillSwitchABCD\n"
    assert "kill switch" in guard.problems("PaperPilot", diff)[0]


@pytest.mark.parametrize("line", [
    "[-] AWS::SNS::Subscription PaperPilot/Notifications/sub NotificationsSubABCD destroy",
    "[+] AWS::IAM::Policy PaperPilot/Extra ExtraABCD",
    "[~] AWS::IAM::Role PaperPilot/Role RoleABCD",
    "[~] AWS::DynamoDB::Table PaperPilot/AuditTable AuditTableABCD replace",
    "[~] AWS::CloudWatch::Alarm PaperPilot/Alarm AlarmABCD",
])
def test_resource_not_on_allowlist_is_blocked(line):
    assert guard.problems("PaperPilot", f"Stack PaperPilot\nResources\n{line}\n")


def test_event_invoke_config_retry_change_is_blocked():
    diff = ("Stack PaperPilotIntradayWorker\nResources\n"
            "[~] AWS::Lambda::EventInvokeConfig W/Cfg CfgABCD\n"
            " └─ [~] MaximumRetryAttempts\n     ├─ [-] 0\n     └─ [+] 2\n")
    assert guard.problems("PaperPilotIntradayWorker", diff)


def test_iam_statement_section_is_blocked():
    diff = "Stack PaperPilot\nIAM Statement Changes\n┌───┬───┐\n│ + │ x │\n└───┴───┘\n"
    assert "IAM Statement Changes" in guard.problems("PaperPilot", diff)[0]


def test_parameters_section_is_blocked():
    diff = "Stack PaperPilot\nParameters\n[+] Parameter Foo Foo: {\"Type\":\"String\"}\n"
    assert guard.problems("PaperPilot", diff)


# --- unreadable or mismatched output fails closed ---------------------------------

@pytest.mark.parametrize("text", ["", "   \n\n", "random text\n", "Error: something broke\n"])
def test_empty_or_unrecognised_output_is_blocked(text):
    assert guard.problems("PaperPilot", text)


def test_header_without_result_is_blocked():
    assert guard.problems("PaperPilot", "Stack PaperPilot\n")


def test_unrecognised_line_after_header_is_blocked():
    diff = "Stack PaperPilot\nThere were no differences\nSomething unexpected\n"
    assert guard.problems("PaperPilot", diff)


def test_other_stack_is_blocked():
    diff = "Stack PaperPilotIntradayWorker\nThere were no differences\n"
    assert guard.problems("PaperPilot", diff)


def test_two_stacks_are_blocked():
    diff = "Stack PaperPilot\nThere were no differences\nStack PaperPilotX\nThere were no differences\n"
    assert guard.problems("PaperPilot", diff)


def test_missing_stack_is_blocked():
    assert guard.problems("PaperPilot", "Stack PaperPilot does not exist\n")


def test_main_exit_codes(tmp_path):
    ok = tmp_path / "ok.txt"
    ok.write_text("Stack PaperPilot\nThere were no differences\n", encoding="utf-8")
    bad = tmp_path / "bad.txt"
    bad.write_text("Stack PaperPilot\nResources\n[~] AWS::SSM::Parameter K KABCD\n", encoding="utf-8")
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    assert guard.main(["x", "PaperPilot", str(ok)]) == 0
    assert guard.main(["x", "PaperPilot", str(bad)]) == 1
    assert guard.main(["x", "PaperPilot", str(empty)]) == 1
    assert guard.main(["x", "PaperPilot", str(tmp_path / "missing.txt")]) == 1
