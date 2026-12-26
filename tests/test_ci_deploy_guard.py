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


# --- worker version pairing (Dot's and Grok Bot's Dec 26 review) -------------------

OLD = "WorkerCurrentVersion8AEC97EC59f29284f665ddad9e2a4d355dbcac50"
NEW = "WorkerCurrentVersion8AEC97EC893677ca153ca0a1c692ca310f0ee171"
W = "PaperPilotIntradayWorker"


def worker_fixture(**swap: str) -> str:
    text = fixture("worker_new_version.txt")
    for old, new in swap.items():
        text = text.replace(old.replace("__", " "), new)
    return text


def test_deleted_worker_version_is_blocked():
    text = worker_fixture(**{f"{OLD}__orphan": f"{OLD} destroy"})
    assert any("deletes a worker version" in f for f in guard.problems(W, text))


def test_removed_version_without_new_one_is_blocked():
    lines = [line for line in fixture("worker_new_version.txt").splitlines()
             if not line.startswith("[+] AWS::Lambda::Version")]
    found = guard.problems(W, "\n".join(lines))
    assert any("one new version and one kept old version" in f for f in found)


def test_new_version_without_removed_one_is_blocked():
    lines = [line for line in fixture("worker_new_version.txt").splitlines()
             if not line.startswith("[-] AWS::Lambda::Version")]
    assert guard.problems(W, "\n".join(lines))


def test_two_new_versions_are_blocked():
    text = fixture("worker_new_version.txt").replace(
        f"[+] AWS::Lambda::Version {W}/Worker/CurrentVersion {NEW}",
        f"[+] AWS::Lambda::Version {W}/Worker/CurrentVersion {NEW}\n"
        f"[+] AWS::Lambda::Version {W}/Worker/CurrentVersion WorkerCurrentVersion8AEC97EC{'a' * 32}")
    assert guard.problems(W, text)


def test_version_of_another_function_is_blocked():
    text = worker_fixture(**{f"{W}/Worker/CurrentVersion__{NEW}": f"{W}/Other/CurrentVersion OtherCurrentVersionABC"})
    assert any("isn't the worker's current version" in f for f in guard.problems(W, text))


def test_version_on_daily_stack_is_blocked():
    diff = ("Stack PaperPilot\nResources\n"
            "[+] AWS::Lambda::Version PaperPilot/WeeklyPaperTrade/CurrentVersion WeeklyPaperTradeCurrentVersionABC\n")
    assert any("never makes" in f for f in guard.problems("PaperPilot", diff))


def test_qualifier_change_without_new_version_is_blocked():
    lines = [line for line in fixture("worker_new_version.txt").splitlines()
             if not line.startswith(("[+] AWS::Lambda::Version", "[-] AWS::Lambda::Version"))]
    found = guard.problems(W, "\n".join(lines))
    assert any("without a new worker version" in f for f in found)


def test_qualifier_change_on_daily_stack_is_blocked():
    diff = ("Stack PaperPilot\nResources\n"
            "[~] AWS::Lambda::EventInvokeConfig PaperPilot/Cfg CfgABCD replace\n"
            " └─ [~] Qualifier (requires replacement)\n")
    assert guard.problems("PaperPilot", diff)


def test_qualifier_pointing_elsewhere_is_blocked():
    text = fixture("worker_new_version.txt").replace(
        f'[+]   "{NEW}",', '[+]   "WorkerCurrentVersion8AEC97ECffffffffffffffffffffffffffffffff",')
    assert any("don't move to the new version" in f for f in guard.problems(W, text))


def test_version_output_pointing_elsewhere_is_blocked():
    text = fixture("worker_new_version.txt").replace(
        f'to {{"Value":{{"Fn::GetAtt":["{NEW}"', '"Value":{"Fn::GetAtt":["SomethingElse"')
    assert guard.problems(W, text)


def test_other_output_change_is_blocked():
    diff = "Stack PaperPilot\nOutputs\n[~] Output KillSwitchParameter KillSwitchParameter: a to b\n"
    assert any("output that isn't on the allowlist" in f for f in guard.problems("PaperPilot", diff))


@pytest.mark.parametrize("section", ["Resources", "Outputs"])
def test_empty_section_is_blocked(section):
    assert any("looks cut off" in f for f in guard.problems("PaperPilot", f"Stack PaperPilot\n{section}\n"))


def test_other_function_on_stack_is_blocked():
    block = " └─ [~] Code\n     └─ [~] .S3Key:"
    diff = ("Stack PaperPilot\nResources\n"
            "[~] AWS::Lambda::Function PaperPilot/Helper Helper1234\n" + block + "\n")
    assert any("isn't on the allowlist" in f for f in guard.problems("PaperPilot", diff))


def test_unknown_stack_is_blocked():
    assert guard.problems("PaperPilotIntradaySchedules", "Stack PaperPilotIntradaySchedules\nThere were no differences\n")


# --- change sets: what the workflow actually executes --------------------------------
# Hand-written to the shape `aws cloudformation describe-change-set` documents.

def change_set(stack: str, changes: list) -> dict:
    return {"StackName": stack, "Status": "CREATE_COMPLETE", "ExecutionStatus": "AVAILABLE",
            "Changes": [{"Type": "Resource", "ResourceChange": c} for c in changes]}


def code_change(logical: str, extra_names=()) -> dict:
    details = [{"Target": {"Attribute": "Properties", "Name": "Code", "RequiresRecreation": "Never"},
                "Evaluation": "Static", "ChangeSource": "DirectModification"}]
    details += [{"Target": {"Attribute": "Properties", "Name": n, "RequiresRecreation": "Never"},
                 "Evaluation": "Static", "ChangeSource": "DirectModification"} for n in extra_names]
    return {"Action": "Modify", "LogicalResourceId": logical, "ResourceType": "AWS::Lambda::Function",
            "Replacement": "False", "Scope": ["Properties", "Metadata"], "Details": details}


def version(action: str, logical: str, policy: str | None = None) -> dict:
    c = {"Action": action, "LogicalResourceId": logical, "ResourceType": "AWS::Lambda::Version",
         "Scope": [], "Details": []}
    if policy:
        c["PolicyAction"] = policy
    return c


def qualifier_change(cause: str = NEW) -> dict:
    return {"Action": "Modify", "LogicalResourceId": "WorkerCurrentVersionEventInvokeConfig213850B8",
            "ResourceType": "AWS::Lambda::EventInvokeConfig", "Replacement": "True", "Scope": ["Properties"],
            "Details": [{"Target": {"Attribute": "Properties", "Name": "Qualifier", "RequiresRecreation": "Always"},
                         "Evaluation": "Dynamic", "ChangeSource": "ResourceAttribute",
                         "CausingEntity": f"{cause}.Version"}]}


def worker_release(**over) -> list:
    return [over.get("code", code_change("Worker11F36D0F")),
            over.get("new", version("Add", NEW)),
            over.get("old", version("Remove", OLD, "Retain")),
            over.get("cfg", qualifier_change())]


def test_change_set_code_update_is_safe():
    assert guard.change_set_problems("PaperPilot", change_set("PaperPilot", [code_change("WeeklyPaperTrade22736586")])) == []


def test_change_set_worker_release_is_safe():
    assert guard.change_set_problems(W, change_set(W, worker_release())) == []


@pytest.mark.parametrize("extra", ["Environment", "ReservedConcurrentExecutions", "Role"])
def test_change_set_lambda_setting_is_blocked(extra):
    cs = change_set("PaperPilot", [code_change("WeeklyPaperTrade22736586", [extra])])
    assert extra in guard.change_set_problems("PaperPilot", cs)[0]


def test_change_set_deleted_version_is_blocked():
    cs = change_set(W, worker_release(old=version("Remove", OLD, "Delete")))
    assert any("deletes a worker version" in f for f in guard.change_set_problems(W, cs))


def test_change_set_unpaired_version_is_blocked():
    cs = change_set(W, [code_change("Worker11F36D0F"), version("Remove", OLD, "Retain"), qualifier_change()])
    assert guard.change_set_problems(W, cs)


def test_change_set_wrong_qualifier_is_blocked():
    cs = change_set(W, worker_release(cfg=qualifier_change(cause="WorkerCurrentVersion8AEC97EC" + "f" * 32)))
    assert any("don't move to the new version" in f for f in guard.change_set_problems(W, cs))


def test_change_set_qualifier_without_version_is_blocked():
    cs = change_set(W, [code_change("Worker11F36D0F"), qualifier_change()])
    assert any("without a new worker version" in f for f in guard.change_set_problems(W, cs))


def test_change_set_version_on_daily_stack_is_blocked():
    cs = change_set("PaperPilot", [version("Add", "WeeklyPaperTradeCurrentVersionABC")])
    assert guard.change_set_problems("PaperPilot", cs)


@pytest.mark.parametrize("rtype", ["AWS::SSM::Parameter", "AWS::SecretsManager::Secret", "AWS::Scheduler::Schedule",
                                   "AWS::IAM::Policy", "AWS::DynamoDB::Table"])
def test_change_set_other_resource_is_blocked(rtype):
    cs = change_set("PaperPilot", [{"Action": "Modify", "LogicalResourceId": "X", "ResourceType": rtype,
                                    "Replacement": "False", "Scope": ["Properties"], "Details": []}])
    assert guard.change_set_problems("PaperPilot", cs)


def test_change_set_replaced_lambda_is_blocked():
    c = code_change("WeeklyPaperTrade22736586")
    c["Replacement"] = "Conditional"
    assert guard.change_set_problems("PaperPilot", change_set("PaperPilot", [c]))


@pytest.mark.parametrize("bad", [
    None, [], {}, {"StackName": "PaperPilot"},
    {"StackName": "Other", "Status": "CREATE_COMPLETE", "ExecutionStatus": "AVAILABLE", "Changes": []},
    {"StackName": "PaperPilot", "Status": "FAILED", "ExecutionStatus": "UNAVAILABLE", "Changes": []},
    {"StackName": "PaperPilot", "Status": "CREATE_COMPLETE", "ExecutionStatus": "AVAILABLE", "Changes": []},
    {"StackName": "PaperPilot", "Status": "CREATE_COMPLETE", "ExecutionStatus": "AVAILABLE",
     "Changes": [{"Type": "Resource", "ResourceChange": {}}], "NextToken": "more"},
])
def test_change_set_malformed_is_blocked(bad):
    assert guard.change_set_problems("PaperPilot", bad)


def test_main_change_set_mode(tmp_path):
    import json
    ok = tmp_path / "cs.json"
    ok.write_text(json.dumps(change_set(W, worker_release())), encoding="utf-8")
    bad = tmp_path / "bad.json"
    bad.write_text("not json", encoding="utf-8")
    assert guard.main(["x", "--change-set", W, str(ok)]) == 0
    assert guard.main(["x", "--change-set", W, str(bad)]) == 1
