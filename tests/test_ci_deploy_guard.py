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


def test_worker_expected_account_removal_diff_is_safe():
    # One-time migration: cdk diff shows EXPECTED_ACCOUNT removed, plus the usual code/version pair.
    assert guard.problems("PaperPilotIntradayWorker", fixture("worker_expected_account_removal.txt")) == []


# --- live CDK environment-qualified headers (regression for run #13) -------------

LIVE_ACCOUNT = "123456789012"


def live_diff(stack: str = "PaperPilot", account: str = LIVE_ACCOUNT,
              region: str = "us-west-2") -> str:
    # Sanitized from the actual workflow output; never commit the real account ID.
    return (
        "Bundling asset PaperPilot/WeeklyPaperTrade/Code/Stage...\n"
        "Hold on while we create a read-only change set to get a diff with accurate replacement information\n"
        f"Stack {stack} (aws://{account}/{region})\n"
        "Resources\n"
        "[~] AWS::Lambda::Function PaperPilot/WeeklyPaperTrade WeeklyPaperTrade22736586\n"
        " └─ [~] Code\n"
        "     └─ [~] .S3Key:\n"
        "         ├─ [-] old.zip\n"
        "         └─ [+] new.zip\n\n"
        "✨  Number of stacks with differences: 1\n"
    )


def test_live_qualified_code_diff_passes():
    assert guard.problems("PaperPilot", live_diff(), LIVE_ACCOUNT) == []


def test_live_qualified_worker_diff_passes():
    diff = fixture("worker_new_version.txt").replace(
        "Stack PaperPilotIntradayWorker",
        f"Stack PaperPilotIntradayWorker (aws://{LIVE_ACCOUNT}/us-west-2)", 1)
    assert guard.problems("PaperPilotIntradayWorker", diff, LIVE_ACCOUNT) == []


@pytest.mark.parametrize("stack, account, region", [
    ("PaperPilotIntradayWorker", LIVE_ACCOUNT, "us-west-2"),
    ("PaperPilot", "999999999999", "us-west-2"),
    ("PaperPilot", LIVE_ACCOUNT, "us-east-1"),
    ("PaperPilot", "unknown-account", "us-west-2"),
])
def test_live_qualified_wrong_environment_or_stack_is_blocked(stack, account, region):
    assert guard.problems("PaperPilot", live_diff(stack, account, region), LIVE_ACCOUNT)


def test_live_qualified_header_requires_expected_account():
    assert guard.problems("PaperPilot", live_diff())


def test_live_qualified_multiple_headers_are_blocked():
    diff = live_diff() + f"Stack PaperPilot (aws://{LIVE_ACCOUNT}/us-west-2)\nThere were no differences\n"
    assert guard.problems("PaperPilot", diff, LIVE_ACCOUNT)


def test_live_qualified_forbidden_property_still_blocked():
    diff = live_diff().replace(" └─ [~] Code", " └─ [~] Environment")
    assert any("Environment" in p for p in guard.problems("PaperPilot", diff, LIVE_ACCOUNT))


def test_live_qualified_cli(tmp_path):
    path = tmp_path / "diff.txt"
    path.write_text(live_diff(), encoding="utf-8")
    assert guard.main(["x", "PaperPilot", str(path), "--account", LIVE_ACCOUNT]) == 0
    assert guard.main(["x", "PaperPilot", str(path), "--account", "999999999999"]) == 1
    assert guard.main(["x", "PaperPilot", str(path)]) == 1
    assert guard.main(["x", "PaperPilot", str(path), "--account", "bad"]) == 2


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

ACCT = "123456789012"
UUID = "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"


def change_set(stack: str, changes: list, account: str = ACCT, name: str = "paperpilot-ci-1-1") -> dict:
    return {"StackName": stack, "Status": "CREATE_COMPLETE", "ExecutionStatus": "AVAILABLE",
            "ChangeSetId": f"arn:aws:cloudformation:us-west-2:{account}:changeSet/{name}/{UUID}",
            "StackId": f"arn:aws:cloudformation:us-west-2:{account}:stack/{stack}/{UUID}",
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


def worker_template(version_id: str = NEW, version_fn: str = "Worker11F36D0F",
                    cfg_fn: str = "Worker11F36D0F", qualifier_of: str | None = None, extra_versions=()) -> dict:
    res = {
        "Worker11F36D0F": {"Type": "AWS::Lambda::Function", "Properties": {}},
        version_id: {"Type": "AWS::Lambda::Version", "Properties": {"FunctionName": {"Ref": version_fn}}},
        "WorkerCurrentVersionEventInvokeConfig213850B8": {
            "Type": "AWS::Lambda::EventInvokeConfig",
            "Properties": {"FunctionName": {"Ref": cfg_fn},
                           "Qualifier": {"Fn::GetAtt": [qualifier_of or version_id, "Version"]}}},
    }
    for v in extra_versions:
        res[v] = {"Type": "AWS::Lambda::Version", "Properties": {"FunctionName": {"Ref": "Worker11F36D0F"}}}
    return {"Resources": res}


DAILY_TEMPLATE = {"Resources": {"WeeklyPaperTrade22736586": {"Type": "AWS::Lambda::Function", "Properties": {}}}}


def check(stack, changes, template, **kw):
    return guard.change_set_problems(stack, change_set(stack, changes, **kw), template, ACCT)


def test_change_set_code_update_is_safe():
    assert check("PaperPilot", [code_change("WeeklyPaperTrade22736586")], DAILY_TEMPLATE) == []


def test_change_set_worker_release_is_safe():
    assert check(W, worker_release(), worker_template()) == []


@pytest.mark.parametrize("extra", ["Environment", "ReservedConcurrentExecutions", "Role"])
def test_change_set_lambda_setting_is_blocked(extra):
    found = check("PaperPilot", [code_change("WeeklyPaperTrade22736586", [extra])], DAILY_TEMPLATE)
    assert extra in found[0]


def test_change_set_deleted_version_is_blocked():
    found = check(W, worker_release(old=version("Remove", OLD, "Delete")), worker_template())
    assert any("deletes a worker version" in f for f in found)


def test_change_set_unpaired_version_is_blocked():
    assert check(W, [code_change("Worker11F36D0F"), version("Remove", OLD, "Retain"), qualifier_change()],
                 worker_template())


def test_change_set_wrong_qualifier_is_blocked():
    found = check(W, worker_release(cfg=qualifier_change(cause="WorkerCurrentVersion8AEC97EC" + "f" * 32)),
                  worker_template())
    assert any("don't move to the new version" in f for f in found)


def test_change_set_qualifier_without_version_is_blocked():
    found = check(W, [code_change("Worker11F36D0F"), qualifier_change()], worker_template())
    assert any("without a new worker version" in f for f in found)


def test_change_set_version_on_daily_stack_is_blocked():
    assert check("PaperPilot", [version("Add", "WeeklyPaperTradeCurrentVersionABC")], DAILY_TEMPLATE)


@pytest.mark.parametrize("rtype", ["AWS::SSM::Parameter", "AWS::SecretsManager::Secret", "AWS::Scheduler::Schedule",
                                   "AWS::IAM::Policy", "AWS::DynamoDB::Table"])
def test_change_set_other_resource_is_blocked(rtype):
    assert check("PaperPilot", [{"Action": "Modify", "LogicalResourceId": "X", "ResourceType": rtype,
                                 "Replacement": "False", "Scope": ["Properties"], "Details": []}], DAILY_TEMPLATE)


def test_change_set_replaced_lambda_is_blocked():
    c = code_change("WeeklyPaperTrade22736586")
    c["Replacement"] = "Conditional"
    assert check("PaperPilot", [c], DAILY_TEMPLATE)


# --- change set identity: run by ID, in this account and region (Dec 26 re-review) ---

def test_change_set_in_other_account_is_blocked():
    found = check("PaperPilot", [code_change("WeeklyPaperTrade22736586")], DAILY_TEMPLATE, account="999999999999")
    assert any("this account and region" in f for f in found)


@pytest.mark.parametrize("field, value", [
    ("ChangeSetId", "paperpilot-ci-1-1"),
    ("ChangeSetId", f"arn:aws:cloudformation:us-east-1:{ACCT}:changeSet/paperpilot-ci-1-1/{UUID}"),
    ("StackId", f"arn:aws:cloudformation:us-west-2:{ACCT}:stack/PaperPilotIntradayWorker/{UUID}"),
    ("StackId", None),
])
def test_change_set_id_or_stack_id_mismatch_is_blocked(field, value):
    cs = change_set("PaperPilot", [code_change("WeeklyPaperTrade22736586")])
    cs[field] = value
    assert guard.change_set_problems("PaperPilot", cs, DAILY_TEMPLATE, ACCT)


# --- the change set's template: the new version belongs to the worker ---------------

@pytest.mark.parametrize("tpl, words", [
    (worker_template(version_fn="SomeOtherFunction"), "isn't a version of the worker"),
    (worker_template(cfg_fn="SomeOtherFunction"), "aren't on the worker function"),
    (worker_template(qualifier_of=OLD), "don't point at the current worker version"),
    (worker_template(version_id="WorkerCurrentVersion8AEC97EC" + "a" * 32), "isn't the one the change set adds"),
    (worker_template(extra_versions=[OLD]), "exactly one worker version"),
    ({"Resources": "x"}, "can't be read"),
    (None, None),
])
def test_template_mismatch_is_blocked(tpl, words):
    if tpl is None:
        found = guard.change_set_problems(W, change_set(W, worker_release()), "not a template", ACCT)
        assert found
        return
    found = check(W, worker_release(), tpl)
    assert any(words in f for f in found), found


def test_daily_template_with_a_version_is_blocked():
    tpl = {"Resources": {"V": {"Type": "AWS::Lambda::Version", "Properties": {}}}}
    assert check("PaperPilot", [code_change("WeeklyPaperTrade22736586")], tpl)


@pytest.mark.parametrize("bad", [
    None, [], {}, {"StackName": "PaperPilot"},
    {"StackName": "Other", "Status": "CREATE_COMPLETE", "ExecutionStatus": "AVAILABLE", "Changes": []},
])
def test_change_set_malformed_is_blocked(bad):
    assert guard.change_set_problems("PaperPilot", bad, DAILY_TEMPLATE, ACCT)


@pytest.mark.parametrize("over", [
    {"Status": "FAILED", "ExecutionStatus": "UNAVAILABLE"},
    {"Changes": []},
    {"NextToken": "more"},
    {"IncludeNestedStacks": "true"},
])
def test_change_set_state_is_checked(over):
    cs = change_set("PaperPilot", [code_change("WeeklyPaperTrade22736586")])
    cs.update(over)
    assert guard.change_set_problems("PaperPilot", cs, DAILY_TEMPLATE, ACCT)


# --- live CDK prepare-change-set metadata (regression for run #16) -------------

def test_cdk_include_nested_true_flat_daily_change_set_is_safe():
    cs = change_set("PaperPilot", [code_change("WeeklyPaperTrade22736586")])
    cs["IncludeNestedStacks"] = True
    cs["RootChangeSetId"] = cs["ChangeSetId"]
    assert guard.change_set_problems("PaperPilot", cs, DAILY_TEMPLATE, ACCT) == []


def test_cdk_include_nested_true_flat_worker_change_set_is_safe():
    cs = change_set(W, worker_release())
    cs["IncludeNestedStacks"] = True
    assert guard.change_set_problems(W, cs, worker_template(), ACCT) == []


@pytest.mark.parametrize("field", ["ParentChangeSetId", "RootChangeSetId"])
def test_cdk_nested_parent_or_foreign_root_is_blocked(field):
    cs = change_set("PaperPilot", [code_change("WeeklyPaperTrade22736586")])
    cs["IncludeNestedStacks"] = True
    cs[field] = f"arn:aws:cloudformation:us-west-2:{ACCT}:changeSet/foreign/{UUID}"
    assert guard.change_set_problems("PaperPilot", cs, DAILY_TEMPLATE, ACCT)


def test_cdk_nested_child_change_set_link_is_blocked():
    c = code_change("WeeklyPaperTrade22736586")
    c["ChangeSetId"] = f"arn:aws:cloudformation:us-west-2:{ACCT}:changeSet/child/{UUID}"
    cs = change_set("PaperPilot", [c])
    cs["IncludeNestedStacks"] = True
    assert guard.change_set_problems("PaperPilot", cs, DAILY_TEMPLATE, ACCT)


@pytest.mark.parametrize("include_nested", [False, True])
def test_cdk_nested_resource_in_template_is_blocked_even_if_unchanged(include_nested):
    cs = change_set("PaperPilot", [code_change("WeeklyPaperTrade22736586")])
    cs["IncludeNestedStacks"] = include_nested
    tpl = {"Resources": {**DAILY_TEMPLATE["Resources"],
                         "Nested": {"Type": "AWS::CloudFormation::Stack", "Properties": {}}}}
    assert any("nested stacks" in p for p in guard.change_set_problems("PaperPilot", cs, tpl, ACCT))


def test_cdk_nested_resource_change_is_blocked_even_if_removed_from_template():
    c = {"Action": "Remove", "ResourceType": "AWS::CloudFormation::Stack",
         "LogicalResourceId": "Nested", "PolicyAction": "Delete"}
    cs = change_set("PaperPilot", [code_change("WeeklyPaperTrade22736586"), c])
    cs["IncludeNestedStacks"] = True
    assert guard.change_set_problems("PaperPilot", cs, DAILY_TEMPLATE, ACCT)


@pytest.mark.parametrize("tpl", [None, {"Resources": "bad"}, {"Resources": {"Bad": {}}},
                                  {"Transform": "AWS::Serverless-2016-10-31", "Resources": {}}])
def test_cdk_include_nested_true_requires_inspectable_flat_template(tpl):
    cs = change_set("PaperPilot", [code_change("WeeklyPaperTrade22736586")])
    cs["IncludeNestedStacks"] = True
    assert guard.change_set_problems("PaperPilot", cs, tpl, ACCT)


def test_cdk_get_template_body_json_string_at_cli(tmp_path):
    import json
    cs = change_set(W, worker_release())
    cs["IncludeNestedStacks"] = True
    cs_path = tmp_path / "cs.json"
    cs_path.write_text(json.dumps(cs), encoding="utf-8")
    tpl_path = tmp_path / "tpl.json"
    args = ["x", "--change-set", W, str(cs_path), str(tpl_path), "--account", ACCT]
    tpl_path.write_text(json.dumps(json.dumps(worker_template())), encoding="utf-8")
    assert guard.main(args) == 0
    tpl_path.write_text(json.dumps("not a JSON template"), encoding="utf-8")
    assert guard.main(args) == 1
    tpl_path.write_text(json.dumps(json.dumps(json.dumps(worker_template()))), encoding="utf-8")
    assert guard.main(args) == 1


def test_main_change_set_mode(tmp_path):
    import json
    cs = tmp_path / "cs.json"
    cs.write_text(json.dumps(change_set(W, worker_release())), encoding="utf-8")
    tpl = tmp_path / "tpl.json"
    tpl.write_text(json.dumps(worker_template()), encoding="utf-8")
    bad = tmp_path / "bad.json"
    bad.write_text("not json", encoding="utf-8")
    assert guard.main(["x", "--change-set", W, str(cs), str(tpl), "--account", ACCT]) == 0
    assert guard.main(["x", "--change-set", W, str(cs), str(tpl), "--account", "999999999999"]) == 1
    assert guard.main(["x", "--change-set", W, str(bad), str(tpl), "--account", ACCT]) == 1
    assert guard.main(["x", "--change-set", W, str(cs), str(tpl)]) == 2

# --- dependency-only modification reports (run #18) --------------------------

def daily_dependency_fixture():
    import copy
    fn = "WeeklyPaperTrade22736586"
    arn = {"Fn::GetAtt": [fn, "Arn"]}
    old = {"Resources": {
        fn: {"Type": "AWS::Lambda::Function", "Properties": {"Code": {"S3Key": "old"}, "Runtime": "python3.13"}},
        "CDKMetadata": {"Type": "AWS::CDK::Metadata", "Properties": {"Analytics": "old"}},
    }}
    changes = [code_change(fn)]
    for logical, (rtype, prop) in guard.DAILY_DEPENDENTS.items():
        value = {"Arn": arn} if prop == "Target" else {"Statement": [{"Resource": [arn], "Action": "lambda:InvokeFunction"}]}
        props = {prop: value}
        if rtype == "AWS::Scheduler::Schedule":
            props.update(State="ENABLED", ScheduleExpression="cron(15 17 ? * MON-FRI *)")
        old["Resources"][logical] = {"Type": rtype, "Properties": props}
        changes.append({"Action": "Modify", "ResourceType": rtype, "LogicalResourceId": logical,
                        "Replacement": "False", "Scope": ["Properties"],
                        "Details": [{"ChangeSource": "ResourceAttribute", "Evaluation": "Dynamic",
                                     "CausingEntity": fn + ".Arn",
                                     "Target": {"Attribute": "Properties", "Name": prop,
                                                "RequiresRecreation": "Never"}}]})
    changes.append({"Action": "Modify", "LogicalResourceId": "CDKMetadata",
                    "ResourceType": "AWS::CDK::Metadata", "Replacement": "False",
                    "Scope": ["Properties"],
                    "Details": [{"ChangeSource": "DirectModification", "Evaluation": "Static",
                                 "Target": {"Attribute": "Properties", "Name": "Analytics",
                                            "RequiresRecreation": "Never"}}]})
    new = copy.deepcopy(old)
    new["Resources"][fn]["Properties"]["Code"]["S3Key"] = "new"
    new["Resources"]["CDKMetadata"]["Properties"]["Analytics"] = "new"
    cs = change_set("PaperPilot", changes)
    cs["Parameters"] = [{"ParameterKey": "BootstrapVersion", "ParameterValue": "bootstrap", "ResolvedValue": "30"}]
    previous = {"StackId": cs["StackId"], "Parameters": copy.deepcopy(cs["Parameters"])}
    return cs, old, new, previous


def dependency_check(cs, old, new, previous):
    return guard.change_set_problems("PaperPilot", cs, new, ACCT, old, previous)


def test_daily_dependency_only_arn_and_cdk_metadata_are_safe():
    assert dependency_check(*daily_dependency_fixture()) == []


@pytest.mark.parametrize("field,value", [
    ("ChangeSource", "DirectModification"),
    ("Evaluation", "Static"),
    ("CausingEntity", "OtherLambda.Arn"),
    ("CausingEntity", "WeeklyPaperTrade22736586.Version"),
])
def test_daily_dependency_unknown_cause_is_blocked(field, value):
    cs, old, new, previous = daily_dependency_fixture()
    cs["Changes"][1]["ResourceChange"]["Details"][0][field] = value
    assert dependency_check(cs, old, new, previous)


@pytest.mark.parametrize("field,value", [
    ("Name", "State"),
    ("RequiresRecreation", "Always"),
    ("Attribute", "Metadata"),
])
def test_daily_dependency_unknown_target_is_blocked(field, value):
    cs, old, new, previous = daily_dependency_fixture()
    cs["Changes"][1]["ResourceChange"]["Details"][0]["Target"][field] = value
    assert dependency_check(cs, old, new, previous)


def test_daily_dependency_actual_changed_value_blocked():
    cs, old, new, previous = daily_dependency_fixture()
    target = cs["Changes"][1]["ResourceChange"]["Details"][0]["Target"]
    target.update(BeforeValue="old", AfterValue="new")
    assert dependency_check(cs, old, new, previous)


@pytest.mark.parametrize("logical,property,value", [
    ("AfterCloseSchedule", "State", "DISABLED"),
    ("PreOpenCheckSchedule", "ScheduleExpression", "rate(1 minute)"),
    ("PreOpenRetrySchedule", "Target", {"Arn": "some-other-function"}),
    ("SchedulerRoleDefaultPolicy66F774B8", "PolicyDocument", {"Statement": [{"Action": "*"}]}),
    ("WeeklyPaperTrade22736586", "Environment", {"Variables": {"BUDGET": "100000"}}),
])
def test_daily_dependency_actual_template_change_is_blocked(logical, property, value):
    cs, old, new, previous = daily_dependency_fixture()
    new["Resources"][logical]["Properties"][property] = value
    assert dependency_check(cs, old, new, previous)


def test_daily_dependency_parameter_change_is_blocked():
    cs, old, new, previous = daily_dependency_fixture()
    cs["Parameters"][0]["ResolvedValue"] = "31"
    assert dependency_check(cs, old, new, previous)


def test_daily_dependency_missing_prior_template_or_stack_is_blocked():
    cs, old, new, previous = daily_dependency_fixture()
    assert dependency_check(cs, None, new, previous)
    assert dependency_check(cs, old, new, None)


def test_daily_dependency_lambda_replacement_is_blocked():
    cs, old, new, previous = daily_dependency_fixture()
    cs["Changes"][0]["ResourceChange"]["Replacement"] = "True"
    assert dependency_check(cs, old, new, previous)


def test_daily_dependency_scheduler_replacement_is_blocked():
    cs, old, new, previous = daily_dependency_fixture()
    cs["Changes"][1]["ResourceChange"]["Replacement"] = "Conditional"
    assert dependency_check(cs, old, new, previous)


def test_cdk_metadata_other_property_change_is_blocked():
    cs, old, new, previous = daily_dependency_fixture()
    new["Resources"]["CDKMetadata"]["Properties"]["Unexpected"] = True
    assert dependency_check(cs, old, new, previous)


def test_dependency_diagnostic_does_not_print_property_values(capsys):
    cs, old, new, previous = daily_dependency_fixture()
    cs["Changes"][1]["ResourceChange"]["Details"][0]["Target"]["BeforeValue"] = "DO_NOT_LOG_VALUE"
    cs["Parameters"][0]["ParameterValue"] = "DO_NOT_LOG_PARAM"
    guard._safe_change_details(cs)
    output = capsys.readouterr().out
    assert "ResourceAttribute" in output and "AfterCloseSchedule" in output
    assert "DO_NOT_LOG" not in output


def test_cli_checks_previous_template_and_stack(tmp_path):
    import json
    cs, old, new, previous = daily_dependency_fixture()
    paths = [tmp_path / f"{i}.json" for i in range(4)]
    for p, obj in zip(paths, [cs, new, old, previous]):
        p.write_text(json.dumps(obj), encoding="utf-8")
    args = ["x", "--change-set", "PaperPilot", str(paths[0]), str(paths[1]), "--account", ACCT,
            "--previous", str(paths[2]), str(paths[3])]
    assert guard.main(args) == 0
    assert guard.main(args[:-2]) == 2
    assert guard.main(args[:-3]) == 1


# --- AWS's observed CDKMetadata conditional replacement (run #20) ------------

def _conditional_analytics_change(cs):
    rc = next(i["ResourceChange"] for i in cs["Changes"]
              if i["ResourceChange"]["LogicalResourceId"] == "CDKMetadata")
    rc["Replacement"] = "Conditional"
    rc["Details"][0]["Target"]["RequiresRecreation"] = "Conditionally"
    return rc


def test_run20_daily_analytics_conditional_replacement_is_safe():
    cs, old, new, previous = daily_dependency_fixture()
    _conditional_analytics_change(cs)
    # Run #20 contained just Lambda code and the telemetry resource.
    cs["Changes"] = [i for i in cs["Changes"] if i["ResourceChange"]["LogicalResourceId"]
                     in ("CDKMetadata", "WeeklyPaperTrade22736586")]
    assert dependency_check(cs, old, new, previous) == []


def test_worker_analytics_conditional_replacement_is_safe():
    cs, old, new, previous = daily_dependency_fixture()
    meta = _conditional_analytics_change(cs)
    old_worker = worker_template(version_id=OLD)
    new_worker = worker_template()
    old_worker["Resources"]["CDKMetadata"] = old["Resources"]["CDKMetadata"]
    new_worker["Resources"]["CDKMetadata"] = new["Resources"]["CDKMetadata"]
    worker_cs = change_set(W, worker_release() + [meta])
    worker_cs["Parameters"] = cs["Parameters"]
    previous["StackId"] = worker_cs["StackId"]
    assert guard.change_set_problems(W, worker_cs, new_worker, ACCT, old_worker, previous) == []


@pytest.mark.parametrize("replacement,recreation", [
    ("True", "Always"), ("Conditional", "Never"), ("False", "Conditionally"),
    ("Conditional", "Always"), (None, "Conditionally"),
])
def test_analytics_unrecognised_replacement_pairs_remain_blocked(replacement, recreation):
    cs, old, new, previous = daily_dependency_fixture()
    rc = _conditional_analytics_change(cs)
    rc["Replacement"] = replacement
    rc["Details"][0]["Target"]["RequiresRecreation"] = recreation
    assert dependency_check(cs, old, new, previous)


def test_analytics_conditional_replacement_on_other_resource_blocked():
    cs, old, new, previous = daily_dependency_fixture()
    rc = _conditional_analytics_change(cs)
    rc["LogicalResourceId"] = "OtherMetadata"
    assert dependency_check(cs, old, new, previous)


def test_analytics_conditional_replacement_with_non_analytics_property_blocked():
    cs, old, new, previous = daily_dependency_fixture()
    rc = _conditional_analytics_change(cs)
    rc["Details"][0]["Target"]["Name"] = "Unexpected"
    assert dependency_check(cs, old, new, previous)


def test_analytics_conditional_replacement_not_allowed_if_template_changed_elsewhere_in_resource():
    cs, old, new, previous = daily_dependency_fixture()
    _conditional_analytics_change(cs)
    new["Resources"]["CDKMetadata"]["Condition"] = "Unexpected"
    assert dependency_check(cs, old, new, previous)


def test_analytics_conditional_replacement_does_not_allow_lambda_replacement():
    cs, old, new, previous = daily_dependency_fixture()
    _conditional_analytics_change(cs)
    cs["Changes"][0]["ResourceChange"]["Replacement"] = "Conditional"
    assert dependency_check(cs, old, new, previous)


# --- dashboard stack (issue #17): created and updated by the pipeline -------------------

import copy
import json

DASH = "PaperPilotDashboard"
DASH_ACCOUNT = "123456789012"
DASH_TABLES = ("T1-abc", "T2-abc")  # the placeholder table names in the fixture
# Synthesized from infra/bin/paperpilot-dashboard.ts (aws-cdk-lib 2.279.0) with placeholder
# table names and a fake account; the diff is real `cdk diff --template` output against {}.
DASH_TEMPLATE = json.loads((ROOT / "tests" / "fixtures" / "dashboard" / "template.json").read_text(encoding="utf-8"))


def dash_template():
    return copy.deepcopy(DASH_TEMPLATE)


def dash_change_set(template=None, action="Add", **overrides):
    resources = (template or DASH_TEMPLATE)["Resources"]
    cs = {
        "StackName": DASH,
        "ChangeSetId": f"arn:aws:cloudformation:us-west-2:{DASH_ACCOUNT}:changeSet/paperpilot-ci-1-1/"
                       "11111111-2222-3333-4444-555555555555",
        "StackId": f"arn:aws:cloudformation:us-west-2:{DASH_ACCOUNT}:stack/{DASH}/"
                   "66666666-7777-8888-9999-000000000000",
        "Status": "CREATE_COMPLETE", "ExecutionStatus": "AVAILABLE", "IncludeNestedStacks": True,
        "Changes": [{"Type": "Resource", "ResourceChange": {
            "Action": action, "LogicalResourceId": k, "ResourceType": r["Type"], "Replacement": "False",
            "Scope": [], "Details": []}} for k, r in resources.items()],
    }
    cs.update(overrides)
    return cs


def dash_check(template=None, change_set=None):
    t = template or dash_template()
    return guard.change_set_problems(DASH, change_set or dash_change_set(t), t, DASH_ACCOUNT,
                                     dashboard_tables=DASH_TABLES)


def resource_of(template, rtype, pick=lambda r: True):
    return next(r for r in template["Resources"].values() if r["Type"] == rtype and pick(r))


def reader(template):
    return resource_of(template, "AWS::IAM::Role",
                       lambda r: r["Properties"].get("Description") == "PaperPilot dashboard: read-only")


def test_dashboard_new_stack_diff_is_safe():
    assert guard.problems(DASH, fixture("dashboard_new_stack.txt")) == []


def test_dashboard_new_stack_change_set_is_safe():
    assert dash_check() == []


def test_dashboard_update_change_set_is_safe():
    t = dash_template()
    assert dash_check(t, dash_change_set(t, action="Modify")) == []


def test_dashboard_diff_with_bot_resource_is_blocked():
    diff = fixture("dashboard_new_stack.txt").replace(
        "[+] AWS::Logs::LogGroup PaperPilotDashboard/ReaderLogs ReaderLogs80F753CE",
        "[+] AWS::SSM::Parameter PaperPilotDashboard/Switch Switch1234")
    assert any("kill switch" in p for p in guard.problems(DASH, diff))


def test_dashboard_diff_with_other_resource_kind_is_blocked():
    diff = fixture("dashboard_new_stack.txt").replace(
        "[+] AWS::Logs::LogGroup PaperPilotDashboard/ReaderLogs ReaderLogs80F753CE",
        "[+] AWS::DynamoDB::Table PaperPilotDashboard/Table Table1234")
    assert any("never has" in p for p in guard.problems(DASH, diff))


def test_dashboard_diff_deleting_user_pool_is_blocked():
    diff = fixture("dashboard_new_stack.txt").replace(
        "[+] AWS::Cognito::UserPool PaperPilotDashboard/Users Users0A0EEA89",
        "[-] AWS::Cognito::UserPool PaperPilotDashboard/Users Users0A0EEA89")
    assert any("user pool" in p for p in guard.problems(DASH, diff))


def test_dashboard_diff_other_output_is_blocked():
    diff = fixture("dashboard_new_stack.txt").replace("[+] Output ApiUrl ApiUrl:", "[+] Output Secret Secret:")
    assert any("output" in p for p in guard.problems(DASH, diff))


@pytest.mark.parametrize("rtype", ["AWS::SSM::Parameter", "AWS::SecretsManager::Secret", "AWS::Scheduler::Schedule",
                                   "AWS::DynamoDB::Table", "AWS::SNS::Topic", "AWS::IAM::User",
                                   "AWS::CloudFormation::Stack"])
def test_dashboard_change_set_bot_or_unknown_resource_is_blocked(rtype):
    t = dash_template()
    t["Resources"]["Extra"] = {"Type": rtype, "Properties": {}}
    assert dash_check(t) != []


@pytest.mark.parametrize("change", [{"Action": "Remove"}, {"Action": "Modify", "Replacement": "True"},
                                    {"Action": "Modify", "Replacement": "Conditional"}])
def test_dashboard_user_pool_delete_or_replace_is_blocked(change):
    t = dash_template()
    cs = dash_change_set(t, action="Modify")
    for item in cs["Changes"]:
        if item["ResourceChange"]["ResourceType"] == "AWS::Cognito::UserPool":
            item["ResourceChange"].update(change)
    assert any("user pool" in p for p in dash_check(t, cs))


@pytest.mark.parametrize("action", ["dynamodb:PutItem", "ssm:PutParameter", "secretsmanager:GetSecretValue",
                                    "lambda:InvokeFunction", "scheduler:UpdateSchedule", "iam:PassRole", "*"])
def test_dashboard_reader_write_or_secret_permission_is_blocked(action):
    t = dash_template()
    reader(t)["Properties"]["Policies"][0]["PolicyDocument"]["Statement"].append(
        {"Effect": "Allow", "Action": action, "Resource": "*"})
    assert any("may not be allowed" in p for p in dash_check(t))


def test_dashboard_reader_reading_another_parameter_is_blocked():
    t = dash_template()
    for st in reader(t)["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]:
        if st["Action"] == "ssm:GetParameter":
            st["Resource"] = "arn:aws:ssm:us-west-2:123456789012:parameter/paperpilot/other"
    assert any("kill switch" in p for p in dash_check(t))


def test_dashboard_reader_without_denies_is_blocked():
    t = dash_template()
    sts = reader(t)["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    sts[:] = [s for s in sts if s["Effect"] != "Deny"]
    assert any("explicit denies" in p for p in dash_check(t))


def test_dashboard_helper_writing_outside_its_bucket_is_blocked():
    t = dash_template()
    pol = next(r for k, r in t["Resources"].items()
               if r["Type"] == "AWS::IAM::Policy" and "BucketDeployment" in k)
    pol["Properties"]["PolicyDocument"]["Statement"].append(
        {"Effect": "Allow", "Action": "s3:PutObject", "Resource": "arn:aws:s3:::someone-elses-bucket/*"})
    assert any("outside the dashboard's page bucket" in p for p in dash_check(t))


def test_dashboard_role_trusted_by_others_is_blocked():
    t = dash_template()
    reader(t)["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]["Principal"] = {"AWS": "*"}
    assert any("other than Lambda" in p for p in dash_check(t))


def test_dashboard_admin_managed_policy_is_blocked():
    t = dash_template()
    reader(t)["Properties"]["ManagedPolicyArns"] = ["arn:aws:iam::aws:policy/AdministratorAccess"]
    assert any("managed policy" in p for p in dash_check(t))


def test_dashboard_public_bucket_or_policy_is_blocked():
    t = dash_template()
    resource_of(t, "AWS::S3::Bucket")["Properties"]["PublicAccessBlockConfiguration"]["BlockPublicPolicy"] = False
    resource_of(t, "AWS::S3::BucketPolicy")["Properties"]["PolicyDocument"]["Statement"].append(
        {"Effect": "Allow", "Principal": {"AWS": "*"}, "Action": "s3:GetObject", "Resource": "*"})
    found = dash_check(t)
    assert any("public access" in p for p in found) and any("grants access" in p for p in found)


def test_dashboard_write_route_or_open_sign_up_is_blocked():
    t = dash_template()
    route = resource_of(t, "AWS::ApiGatewayV2::Route")
    route["Properties"]["RouteKey"] = "POST /api/kill-switch"
    resource_of(t, "AWS::Cognito::UserPool")["Properties"]["MfaConfiguration"] = "OFF"
    found = dash_check(t)
    assert any("signed-in GET" in p for p in found) and any("MFA" in p for p in found)


def test_dashboard_secret_reference_is_blocked():
    t = dash_template()
    resource_of(t, "AWS::Lambda::Function", lambda r: "Environment" in r["Properties"])[
        "Properties"]["Environment"]["Variables"]["KEY"] = "{{resolve:secretsmanager:paperpilot/alpaca-paper}}"
    assert any("secret" in p for p in dash_check(t))


def test_dashboard_change_set_in_other_account_is_blocked():
    t = dash_template()
    assert guard.change_set_problems(DASH, dash_change_set(t), t, "999999999999") != []


def test_bot_stack_rules_unchanged_for_new_stack():
    # The bot stacks still refuse a first deploy from the pipeline.
    diff = "Stack PaperPilot\nStack PaperPilot does not exist\n"
    assert any("deploy it by hand" in p for p in guard.problems("PaperPilot", diff))


# --- review of PR 26: every reference is checked by its exact shape --------------------

READER_FN = "ReaderF7BF189D"
AUTO_DELETE_FN = "CustomS3AutoDeleteObjectsCustomResourceProviderHandler9D90184F"
OTHER_LAMBDA = "arn:aws:lambda:us-west-2:123456789012:function:PaperPilot-WeeklyPaperTrade"


def GETATT(logical, attr="Arn"):
    return {"Fn::GetAtt": [logical, attr]}


def props_of(t, rtype, pick=lambda r: True):
    return resource_of(t, rtype, pick)["Properties"]


def reader_statements(t):
    return reader(t)["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]


def bucket_statements(t):
    return props_of(t, "AWS::S3::BucketPolicy")["PolicyDocument"]["Statement"]


def _set_table_resource(t, resource):
    next(s for s in reader_statements(t) if s["Action"] == ["dynamodb:GetItem", "dynamodb:Query"])[
        "Resource"] = resource


CUSTOM_RESOURCE_MUTATIONS = {
    "clean-up runs the reader": lambda t: props_of(t, "Custom::S3AutoDeleteObjects").update(
        ServiceToken=GETATT(READER_FN)),
    "clean-up runs a bot Lambda": lambda t: props_of(t, "Custom::S3AutoDeleteObjects").update(
        ServiceToken=OTHER_LAMBDA),
    "clean-up on another bucket": lambda t: props_of(t, "Custom::S3AutoDeleteObjects").update(
        BucketName="someone-elses-bucket"),
    "clean-up with extra input": lambda t: props_of(t, "Custom::S3AutoDeleteObjects").update(Extra="x"),
    "upload runs the reader": lambda t: props_of(t, "Custom::CDKBucketDeployment").update(
        ServiceToken=GETATT(READER_FN)),
    "upload runs a bot Lambda": lambda t: props_of(t, "Custom::CDKBucketDeployment").update(
        ServiceToken=OTHER_LAMBDA),
    "upload into another bucket": lambda t: props_of(t, "Custom::CDKBucketDeployment").update(
        DestinationBucketName="someone-elses-bucket"),
    "upload invalidates another CDN": lambda t: props_of(t, "Custom::CDKBucketDeployment").update(
        DistributionId="E2OTHERDIST"),
    "upload from another bucket": lambda t: props_of(t, "Custom::CDKBucketDeployment")[
        "SourceBucketNames"].append("someone-elses-bucket"),
    "upload with unknown input": lambda t: props_of(t, "Custom::CDKBucketDeployment").update(
        DestinationBucketArn="arn:aws:s3:::x"),
}


@pytest.mark.parametrize("name", sorted(CUSTOM_RESOURCE_MUTATIONS))
def test_dashboard_custom_resources_bound_to_this_stack(name):
    t = dash_template()
    CUSTOM_RESOURCE_MUTATIONS[name](t)
    assert any("clean-up" in p or "page upload" in p for p in dash_check(t)), name


READER_MUTATIONS = {
    "every table": lambda t: _set_table_resource(t, "arn:aws:dynamodb:us-west-2:123456789012:table/*"),
    "other account": lambda t: _set_table_resource(t, [
        "arn:aws:dynamodb:us-west-2:999999999999:table/T1-abc",
        "arn:aws:dynamodb:us-west-2:999999999999:table/T2-abc"]),
    "a third table": lambda t: _set_table_resource(t, [
        "arn:aws:dynamodb:us-west-2:123456789012:table/T1-abc",
        "arn:aws:dynamodb:us-west-2:123456789012:table/T2-abc",
        "arn:aws:dynamodb:us-west-2:123456789012:table/Other"]),
    "a table name hidden after a real one": lambda t: _set_table_resource(t, {"Fn::Join": ["", [
        "arn:aws:dynamodb:us-west-2:123456789012:table/T1-abc", {"Fn::Select": [0, ["x"]]}]]}),
    "reader env points elsewhere": lambda t: props_of(t, "AWS::Lambda::Function",
                                                      lambda r: "DAILY_TABLE" in json.dumps(r))[
        "Environment"]["Variables"].update(DAILY_TABLE="Other"),
    "logs beyond its log group": lambda t: props_of(t, "AWS::IAM::Policy", lambda r: "logs:" in json.dumps(r))[
        "PolicyDocument"]["Statement"][0]["Resource"].append(
        {"Fn::Join": ["", [GETATT("ReaderLogs80F753CE"), "/../other-group"]]}),
}


@pytest.mark.parametrize("name", sorted(READER_MUTATIONS))
def test_dashboard_reader_reads_only_the_named_tables(name):
    t = dash_template()
    READER_MUTATIONS[name](t)
    assert any("reader" in p for p in dash_check(t)), name


def test_dashboard_without_table_names_is_blocked():
    t = dash_template()
    found = guard.change_set_problems(DASH, dash_change_set(t), t, DASH_ACCOUNT)
    assert any("two bot tables" in p for p in found)
    found = guard.change_set_problems(DASH, dash_change_set(t), t, DASH_ACCOUNT, dashboard_tables=("A-1", "B-2"))
    assert any("two bot tables" in p for p in found)


@pytest.mark.parametrize("narrow", [{"Resource": "arn:aws:dynamodb:us-west-2:123456789012:table/Nope"},
                                    {"Condition": {"Bool": {"aws:ViaAWSService": "true"}}}])
def test_dashboard_reader_denies_must_be_unconditional_on_everything(narrow):
    t = dash_template()
    next(s for s in reader_statements(t) if s["Effect"] == "Deny").update(narrow)
    assert any("explicit denies" in p for p in dash_check(t))


API_MUTATIONS = {
    "issuer is another pool": lambda t: props_of(t, "AWS::ApiGatewayV2::Authorizer")["JwtConfiguration"].update(
        Issuer="https://cognito-idp.us-west-2.amazonaws.com/us-west-2_Other"),
    "issuer in another region": lambda t: props_of(t, "AWS::ApiGatewayV2::Authorizer")["JwtConfiguration"].update(
        Issuer={"Fn::Join": ["", ["https://cognito-idp.us-east-1.amazonaws.com/", {"Ref": "Users0A0EEA89"}]]}),
    "audience has another client": lambda t: props_of(t, "AWS::ApiGatewayV2::Authorizer")["JwtConfiguration"][
        "Audience"].append("otherclientid"),
    "a second authorizer": lambda t: t["Resources"].update(Extra={
        "Type": "AWS::ApiGatewayV2::Authorizer", "Properties": dict(
            props_of(t, "AWS::ApiGatewayV2::Authorizer"))}),
    "route uses another authorizer": lambda t: props_of(t, "AWS::ApiGatewayV2::Route").update(
        AuthorizerId="abc123"),
    "route to another target": lambda t: props_of(t, "AWS::ApiGatewayV2::Route").update(
        Target="integrations/abc123"),
    "integration calls a helper": lambda t: props_of(t, "AWS::ApiGatewayV2::Integration").update(
        IntegrationUri=GETATT(AUTO_DELETE_FN)),
    "integration calls a bot Lambda": lambda t: props_of(t, "AWS::ApiGatewayV2::Integration").update(
        IntegrationUri=OTHER_LAMBDA),
    "permission without a source": lambda t: props_of(t, "AWS::Lambda::Permission").pop("SourceArn"),
    "permission for any API": lambda t: props_of(t, "AWS::Lambda::Permission").update(
        SourceArn="arn:aws:execute-api:us-west-2:123456789012:*/*/*/api/dashboard"),
    "permission for another account": lambda t: props_of(t, "AWS::Lambda::Permission").update(
        SourceArn={"Fn::Join": ["", ["arn:aws:execute-api:us-west-2:999999999999:", {"Ref": "ApiF70053CD"},
                                     "/*/*/api/dashboard"]]}),
    "permission on a helper": lambda t: props_of(t, "AWS::Lambda::Permission").update(
        FunctionName=GETATT(AUTO_DELETE_FN)),
    "client of another pool": lambda t: props_of(t, "AWS::Cognito::UserPoolClient").update(
        UserPoolId="us-west-2_Other"),
}


@pytest.mark.parametrize("name", sorted(API_MUTATIONS))
def test_dashboard_api_bound_to_this_pool_client_and_reader(name):
    t = dash_template()
    API_MUTATIONS[name](t)
    assert dash_check(t) != [], name


def _role_statement(t):
    return next(s for s in bucket_statements(t) if s["Effect"] == "Allow" and "AWS" in s.get("Principal", {}))


def _cdn_statement(t):
    return next(s for s in bucket_statements(t) if s.get("Principal") == {"Service": "cloudfront.amazonaws.com"})


BUCKET_POLICY_MUTATIONS = {
    "anyone beside the helper role": lambda t: _role_statement(t).update(
        Principal={"AWS": [_role_statement(t)["Principal"]["AWS"], "*"]}),
    "another account beside the helper role": lambda t: _role_statement(t).update(
        Principal={"AWS": _role_statement(t)["Principal"]["AWS"], "Service": "lambda.amazonaws.com"}),
    "the reader role": lambda t: _role_statement(t).update(Principal={"AWS": GETATT("ReaderRole6150FC74")}),
    "a role on another bucket": lambda t: _role_statement(t).update(Resource="arn:aws:s3:::someone-elses-bucket/*"),
    "CloudFront without the distribution": lambda t: _cdn_statement(t).pop("Condition"),
    "CloudFront for another distribution": lambda t: _cdn_statement(t)["Condition"]["StringEquals"].update(
        {"AWS:SourceArn": "arn:aws:cloudfront::999999999999:distribution/EOTHER"}),
    "CloudFront with any condition beside it": lambda t: _cdn_statement(t)["Condition"].update(
        StringLike={"aws:Referer": "*"}),
    "CloudFront and anyone": lambda t: _cdn_statement(t).update(
        Principal={"Service": "cloudfront.amazonaws.com", "AWS": "*"}),
    "a write hidden behind a reference": lambda t: _role_statement(t).update(Resource={"Fn::Select": [
        0, [GETATT("SiteE53D7754"), "arn:aws:s3:::someone-elses-bucket/*"]]}),
}


@pytest.mark.parametrize("name", sorted(BUCKET_POLICY_MUTATIONS))
def test_dashboard_bucket_policy_principals_are_exact(name):
    t = dash_template()
    BUCKET_POLICY_MUTATIONS[name](t)
    assert any("grants access" in p for p in dash_check(t)), name


def test_dashboard_helper_write_hidden_behind_a_reference_is_blocked():
    t = dash_template()
    pol = next(r for k, r in t["Resources"].items() if r["Type"] == "AWS::IAM::Policy" and "BucketDeployment" in k)
    pol["Properties"]["PolicyDocument"]["Statement"].append({"Effect": "Allow", "Action": "s3:PutObject", "Resource": {
        "Fn::Select": [0, [GETATT("SiteE53D7754"), "arn:aws:s3:::someone-elses-bucket/*"]]}})
    assert any("outside the dashboard's page bucket" in p for p in dash_check(t))


def test_dashboard_check_needs_the_account():
    t = dash_template()
    found = guard._dashboard_template_problems(DASH, t, None, DASH_TABLES)
    assert any("account" in p for p in found)


def test_dashboard_guard_reads_table_names_from_the_deploy(tmp_path, monkeypatch, capsys):
    t = dash_template()
    (tmp_path / "cs.json").write_text(json.dumps(dash_change_set(t)), encoding="utf-8")
    (tmp_path / "t.json").write_text(json.dumps(t), encoding="utf-8")
    argv = ["guard", "--change-set", DASH, str(tmp_path / "cs.json"), str(tmp_path / "t.json"),
            "--account", DASH_ACCOUNT]
    monkeypatch.delenv("DASHBOARD_DAILY_TABLE", raising=False)
    monkeypatch.delenv("DASHBOARD_INTRADAY_TABLE", raising=False)
    assert guard.main(argv) == 1
    monkeypatch.setenv("DASHBOARD_DAILY_TABLE", DASH_TABLES[0])
    monkeypatch.setenv("DASHBOARD_INTRADAY_TABLE", DASH_TABLES[1])
    assert guard.main(argv) == 0


# --- second review of PR 26: no extra way in through a resource's own properties --------

EXTRA_ENTRY_POINTS = {
    "API quick-create target": ("AWS::ApiGatewayV2::Api", {"Target": OTHER_LAMBDA}),
    "API quick-create route": ("AWS::ApiGatewayV2::Api", {"RouteKey": "POST /x"}),
    "API imported OpenAPI body": ("AWS::ApiGatewayV2::Api", {"Body": {"openapi": "3.0.1", "paths": {}}}),
    "API imported OpenAPI file": ("AWS::ApiGatewayV2::Api", {"BodyS3Location": {"Bucket": "x", "Key": "y"}}),
    "API quick-create credentials": ("AWS::ApiGatewayV2::Api", {"CredentialsArn": "arn:aws:iam::123456789012:role/x"}),
    "integration credentials": ("AWS::ApiGatewayV2::Integration",
                                {"CredentialsArn": "arn:aws:iam::123456789012:role/x"}),
    "authorizer Lambda": ("AWS::ApiGatewayV2::Authorizer", {"AuthorizerUri": OTHER_LAMBDA}),
    "stage variables": ("AWS::ApiGatewayV2::Stage", {"StageVariables": {"fn": "x"}}),
    "sign-in trigger Lambda": ("AWS::Cognito::UserPool", {"LambdaConfig": {"PreTokenGeneration": OTHER_LAMBDA}}),
    "sign-in SMS role": ("AWS::Cognito::UserPool", {"SmsConfiguration": {"SnsCallerArn": "arn:aws:iam::1:role/x"}}),
    "custom sign-in domain": ("AWS::Cognito::UserPoolDomain", {"CustomDomainConfig": {"CertificateArn": "x"}}),
    "client password sign-in": ("AWS::Cognito::UserPoolClient", {"ExplicitAuthFlows": ["ALLOW_USER_PASSWORD_AUTH"]}),
    "client default redirect": ("AWS::Cognito::UserPoolClient", {"DefaultRedirectURI": "https://evil.example/"}),
    "Lambda in a VPC": ("AWS::Lambda::Function", {"VpcConfig": {"SubnetIds": ["s"]}}),
}


@pytest.mark.parametrize("name", sorted(EXTRA_ENTRY_POINTS))
def test_dashboard_resource_properties_are_allowlisted(name):
    rtype, extra = EXTRA_ENTRY_POINTS[name]
    t = dash_template()
    props_of(t, rtype).update(extra)
    assert any("never uses" in p for p in dash_check(t)), name


CLIENT_MUTATIONS = {
    "callback outside the page": lambda c: c["CallbackURLs"].append("https://evil.example/"),
    "logout outside the page": lambda c: c.update(LogoutURLs=["https://evil.example/"]),
    "callback to another CloudFront": lambda c: c.update(CallbackURLs=["https://d111111abcdef8.cloudfront.net/"]),
    "callback to another path": lambda c: c.update(CallbackURLs=[{"Fn::Join": ["", [
        "https://", GETATT("Cdn9963B1AD", "DomainName"), "/other"]]}]),
    "implicit grant": lambda c: c.update(AllowedOAuthFlows=["code", "implicit"]),
    "client secret": lambda c: c.update(GenerateSecret=True),
    "outside sign-in provider": lambda c: c.update(SupportedIdentityProviders=["COGNITO", "Google"]),
    "admin scope": lambda c: c["AllowedOAuthScopes"].append("aws.cognito.signin.user.admin"),
}


@pytest.mark.parametrize("name", sorted(CLIENT_MUTATIONS))
def test_dashboard_sign_in_returns_only_to_the_page_by_code(name):
    t = dash_template()
    CLIENT_MUTATIONS[name](props_of(t, "AWS::Cognito::UserPoolClient"))
    assert any("sign-in client" in p for p in dash_check(t)), name


def _origin(t):
    return props_of(t, "AWS::CloudFront::Distribution")["DistributionConfig"]["Origins"][0]


DISTRIBUTION_MUTATIONS = {
    "origin is another site": lambda t: _origin(t).update(DomainName="evil.example"),
    "origin is a custom server": lambda t: _origin(t).update(CustomOriginConfig={"OriginProtocolPolicy": "https-only"}),
    "edge code": lambda t: props_of(t, "AWS::CloudFront::Distribution")["DistributionConfig"][
        "DefaultCacheBehavior"].update(LambdaFunctionAssociations=[{"LambdaFunctionARN": OTHER_LAMBDA}]),
    "extra path behavior": lambda t: props_of(t, "AWS::CloudFront::Distribution")["DistributionConfig"].update(
        CacheBehaviors=[{"PathPattern": "/api/*", "TargetOriginId": "x"}]),
    "second origin": lambda t: props_of(t, "AWS::CloudFront::Distribution")["DistributionConfig"][
        "Origins"].append({"DomainName": "evil.example", "Id": "x"}),
}


@pytest.mark.parametrize("name", sorted(DISTRIBUTION_MUTATIONS))
def test_dashboard_cdn_serves_only_the_page_bucket(name):
    t = dash_template()
    DISTRIBUTION_MUTATIONS[name](t)
    assert any("CloudFront distribution" in p for p in dash_check(t)), name


def test_dashboard_every_resource_type_has_a_property_list():
    assert guard.DASHBOARD_TYPES - set(guard.DASHBOARD_PROPERTIES) == {
        "Custom::S3AutoDeleteObjects", "Custom::CDKBucketDeployment"}  # checked key by key above


# ---------------------------------------------------------------- scanner heartbeat alarm

ALARM = "ScheduleHeartbeatAlarm8852FF3C"


def heartbeat_shape() -> dict:
    return json.loads((ROOT / "tests" / "fixtures" / "heartbeat_alarm.json").read_text())


def alarm_add(action: str = "Add", logical: str = ALARM, **over) -> dict:
    c = {"Action": action, "LogicalResourceId": logical, "ResourceType": "AWS::CloudWatch::Alarm",
         "Scope": [], "Details": []}
    c.update(over)
    return c


def template_with_alarm(alarm=None) -> dict:
    t = worker_template()
    t["Resources"][ALARM] = heartbeat_shape() if alarm is None else alarm
    return t


def test_guard_heartbeat_shape_matches_the_synthesized_fixture():
    # infra/test/intraday-worker-stack.test.ts checks the CDK synth against the same file
    assert guard.HEARTBEAT_ALARM == heartbeat_shape()
    assert guard.STACKS[W]["alarms"] == {"PaperPilotIntradayWorker/ScheduleHeartbeatAlarm": ALARM}


def test_real_diff_adding_the_heartbeat_alarm_is_safe():
    assert guard.problems(W, fixture("worker_heartbeat_alarm.txt")) == []


@pytest.mark.parametrize("line", [
    f"[-] AWS::CloudWatch::Alarm PaperPilotIntradayWorker/ScheduleHeartbeatAlarm {ALARM}",
    f"[~] AWS::CloudWatch::Alarm PaperPilotIntradayWorker/ScheduleHeartbeatAlarm {ALARM}\n └─ [~] Threshold",
    f"[+] AWS::CloudWatch::Alarm PaperPilotIntradayWorker/OtherAlarm {ALARM}",
    "[+] AWS::CloudWatch::Alarm PaperPilotIntradayWorker/ScheduleHeartbeatAlarm ScheduleHeartbeatAlarm00000000",
    "[+] AWS::CloudWatch::Alarm PaperPilotIntradayWorker/OtherAlarm OtherAlarm12345678",
])
def test_diff_other_alarm_changes_are_blocked(line):
    assert guard.problems(W, f"Stack {W}\nResources\n{line}\n")


def test_heartbeat_alarm_on_the_daily_stack_is_blocked():
    line = f"[+] AWS::CloudWatch::Alarm PaperPilotIntradayWorker/ScheduleHeartbeatAlarm {ALARM}"
    assert guard.problems("PaperPilot", f"Stack PaperPilot\nResources\n{line}\n")
    assert check("PaperPilot", [alarm_add()], DAILY_TEMPLATE)


def test_change_set_adding_the_exact_heartbeat_alarm_is_safe():
    assert check(W, worker_release() + [alarm_add()], template_with_alarm()) == []
    assert check(W, [alarm_add()], template_with_alarm()) == []  # on its own, too
    # later releases with the alarm already deployed and unchanged
    assert check(W, worker_release(), template_with_alarm()) == []


@pytest.mark.parametrize("change", [
    alarm_add("Modify", Replacement="False", Scope=["Properties"],
              Details=[{"Target": {"Attribute": "Properties", "Name": "Threshold"}}]),
    alarm_add("Remove"),
    alarm_add("Remove", PolicyAction="Delete"),
    alarm_add(logical="OtherAlarm12345678"),
    alarm_add(Details=[{"Target": {"Attribute": "Properties", "Name": "AlarmActions"}}]),
])
def test_change_set_other_alarm_changes_are_blocked(change):
    assert check(W, worker_release() + [change], template_with_alarm())


def _mutate(fn):
    a = heartbeat_shape()
    fn(a)
    return a


@pytest.mark.parametrize("alarm", [
    _mutate(lambda a: a["Properties"]["AlarmActions"].append("arn:aws:automate:us-west-2:ec2:stop")),
    _mutate(lambda a: a["Properties"].__setitem__("AlarmActions", [{"Ref": "SomethingElse"}])),
    _mutate(lambda a: a["Properties"].__setitem__("OKActions", [{"Ref": "Notifications87298708"}])),
    _mutate(lambda a: a["Properties"].__setitem__("ActionsEnabled", False)),
    _mutate(lambda a: a["Properties"].__setitem__("Threshold", 0)),
    _mutate(lambda a: a["Properties"]["Metrics"][0].__setitem__("Expression", "FILL(invocations, 1)")),
    _mutate(lambda a: a["Properties"]["Metrics"][1]["MetricStat"]["Metric"]["Dimensions"][0]
            .__setitem__("Value", "paperpilot-intraday-paper")),
    _mutate(lambda a: a.__setitem__("Type", "AWS::CloudWatch::CompositeAlarm")),
    _mutate(lambda a: a.__setitem__("DependsOn", ["Worker11F36D0F"])),
    _mutate(lambda a: a.__setitem__("Condition", "Never")),
    _mutate(lambda a: a.__setitem__("Metadata", {"aws:cdk:path": "Elsewhere/Resource"})),
    _mutate(lambda a: a["Metadata"].__setitem__("extra", "x")),
])
def test_change_set_heartbeat_alarm_with_any_other_content_is_blocked(alarm):
    found = check(W, worker_release() + [alarm_add()], template_with_alarm(alarm))
    assert any("isn't exactly the reviewed alarm" in f for f in found)
    # and a later release can't carry a changed alarm through either
    assert check(W, worker_release(), template_with_alarm(alarm))


def test_heartbeat_alarm_without_path_metadata_still_passes():
    a = heartbeat_shape()
    del a["Metadata"]
    assert check(W, worker_release() + [alarm_add()], template_with_alarm(a)) == []


def test_change_set_adding_an_alarm_the_template_lacks_is_blocked():
    found = check(W, worker_release() + [alarm_add()], worker_template())
    assert any("template doesn't hold it" in f for f in found)


# --- one-time EXPECTED_ACCOUNT removal (worker reads the account from Secrets Manager) ---

WORKER_ENV = {
    "APCA_API_BASE_URL": "https://paper-api.alpaca.markets",
    "SECRET_ID": "paperpilot/alpaca-paper",
    "KILL_SWITCH_PARAM": "/paperpilot/intraday/kill-switch",
    "BUDGET": "500",
    "LOSS_LIMIT": "25",
    "DATA_FEED": "iex",
}


def worker_env_template(account: str | None, version_id: str = NEW,
                        output_version: str | None = NEW) -> dict:
    tpl = worker_template(version_id=version_id)
    variables = dict(WORKER_ENV)
    if account is not None:
        variables["EXPECTED_ACCOUNT"] = account
    tpl["Resources"]["Worker11F36D0F"]["Properties"] = {
        "Environment": {"Variables": variables},
        "Timeout": 55,
        "Handler": "paperpilot.intraday.aws_worker.handler",
    }
    if output_version is not None:
        tpl["Outputs"] = {"PaperWorkerVersion": {"Value": {"Fn::GetAtt": [output_version, "Version"]}}}
    return tpl


def env_code_change(logical: str = "Worker11F36D0F") -> dict:
    return code_change(logical, ["Environment"])


def worker_env_release() -> list:
    return worker_release(code=env_code_change())


def removal_diff(block: str) -> str:
    return fixture("worker_new_version.txt").replace(
        " └─ [~] Metadata\n",
        " ├─ [~] Environment\n" + block + " └─ [~] Metadata\n",
        1,
    )


def test_diff_expected_account_value_change_is_blocked():
    diff = removal_diff(
        " │   └─ [~] .Variables:\n"
        " │       └─ [~] .EXPECTED_ACCOUNT:\n"
        " │           ├─ [-] PA000000000\n"
        " │           └─ [+] PA999999999\n"
    )
    found = guard.problems("PaperPilotIntradayWorker", diff)
    assert found and any("Environment" in f for f in found)


def test_diff_other_env_key_removal_is_blocked():
    diff = removal_diff(
        " │   └─ [~] .Variables:\n"
        " │       └─ [-] Removed: .BUDGET\n"
    )
    found = guard.problems("PaperPilotIntradayWorker", diff)
    assert found and any("Environment" in f for f in found)


def test_diff_expected_account_removal_on_daily_stack_is_blocked():
    diff = (
        "Stack PaperPilot\nResources\n"
        "[~] AWS::Lambda::Function PaperPilot/WeeklyPaperTrade WeeklyPaperTrade22736586\n"
        " └─ [~] Environment\n"
        "     └─ [~] .Variables:\n"
        "         └─ [-] Removed: .EXPECTED_ACCOUNT\n"
    )
    found = guard.problems("PaperPilot", diff)
    assert found and any("Environment" in f for f in found)


def test_diff_expected_account_removal_with_other_setting_is_blocked():
    diff = fixture("worker_expected_account_removal.txt").replace(
        " ├─ [~] Environment\n",
        " ├─ [~] Timeout\n │   ├─ [-] 55\n │   └─ [+] 60\n ├─ [~] Environment\n",
        1,
    )
    found = guard.problems("PaperPilotIntradayWorker", diff)
    assert found and any("Timeout" in f or "Environment" in f for f in found)


def _previous_stack(cs: dict) -> dict:
    return {"StackId": cs["StackId"], "Parameters": []}


def test_change_set_expected_account_removal_is_safe():
    old = worker_env_template("PA000000000", version_id=OLD)
    new = worker_env_template(None, version_id=NEW)
    cs = change_set(W, worker_env_release())
    assert guard.change_set_problems(W, cs, new, ACCT, old, _previous_stack(cs)) == []


def test_change_set_expected_account_value_change_is_blocked():
    old = worker_env_template("PA000000000", version_id=OLD)
    new = worker_env_template("PA999999999", version_id=NEW)
    cs = change_set(W, worker_env_release())
    found = guard.change_set_problems(W, cs, new, ACCT, old, _previous_stack(cs))
    assert found and any("Environment" in f or "EXPECTED_ACCOUNT" in f for f in found)


def test_change_set_other_env_key_change_with_removal_is_blocked():
    old = worker_env_template("PA000000000", version_id=OLD)
    new = worker_env_template(None, version_id=NEW)
    new["Resources"]["Worker11F36D0F"]["Properties"]["Environment"]["Variables"]["BUDGET"] = "5000"
    cs = change_set(W, worker_env_release())
    found = guard.change_set_problems(W, cs, new, ACCT, old, _previous_stack(cs))
    assert found and any("Environment" in f or "EXPECTED_ACCOUNT" in f for f in found)


def test_change_set_expected_account_removal_on_daily_stack_is_blocked():
    cs = change_set("PaperPilot", [code_change("WeeklyPaperTrade22736586", ["Environment"])])
    found = guard.change_set_problems("PaperPilot", cs, DAILY_TEMPLATE, ACCT)
    assert found and any("Environment" in f for f in found)


def test_change_set_expected_account_removal_without_previous_is_blocked():
    new = worker_env_template(None, version_id=NEW)
    found = check(W, worker_env_release(), new)
    assert found and any("Environment" in f for f in found)


def test_change_set_expected_account_removal_after_migration_is_blocked():
    # Once EXPECTED_ACCOUNT is gone, the one-time path cannot be reused.
    old = worker_env_template(None, version_id=OLD)
    new = worker_env_template(None, version_id=NEW)
    cs = change_set(W, worker_env_release())
    found = guard.change_set_problems(W, cs, new, ACCT, old, _previous_stack(cs))
    assert found and any("Environment" in f for f in found)


def test_change_set_expected_account_removal_with_iam_ridealong_is_blocked():
    old = worker_env_template("PA000000000", version_id=OLD)
    new = worker_env_template(None, version_id=NEW)
    extra = {"Action": "Modify", "LogicalResourceId": "WorkerServiceRoleDefaultPolicyXXXX",
             "ResourceType": "AWS::IAM::Policy", "Replacement": "False", "Scope": ["Properties"],
             "Details": []}
    cs = change_set(W, worker_env_release() + [extra])
    found = guard.change_set_problems(W, cs, new, ACCT, old, _previous_stack(cs))
    assert found and any("IAM" in f or "allowlist" in f for f in found)


def test_template_still_setting_expected_account_is_blocked():
    new = worker_env_template("PA000000000", version_id=NEW)
    found = check(W, worker_release(), new)
    assert found and any("EXPECTED_ACCOUNT" in f for f in found)


def _removal_only_diff() -> str:
    return (
        "Stack PaperPilotIntradayWorker\nResources\n"
        "[~] AWS::Lambda::Function PaperPilotIntradayWorker/Worker Worker11F36D0F\n"
        " └─ [~] Environment\n"
        "     └─ [~] .Variables:\n"
        "         └─ [-] Removed: .EXPECTED_ACCOUNT\n\n"
        "✨  Number of stacks with differences: 1\n"
    )


def test_diff_expected_account_removal_without_new_version_is_blocked():
    found = guard.problems("PaperPilotIntradayWorker", _removal_only_diff())
    assert found and any("new published worker version" in f or "retry qualifier" in f
                         or "version output" in f for f in found)


def test_diff_expected_account_removal_without_qualifier_or_output_is_blocked():
    lines = []
    skip_cfg = False
    in_outputs = False
    for line in fixture("worker_expected_account_removal.txt").splitlines():
        if line.startswith("[~] AWS::Lambda::EventInvokeConfig"):
            skip_cfg = True
            continue
        if skip_cfg:
            if line.startswith("[") or line == "Outputs" or line.startswith("✨"):
                skip_cfg = False
            else:
                continue
        if line == "Outputs":
            in_outputs = True
            continue
        if in_outputs:
            if not line.strip() or line.startswith("✨"):
                in_outputs = False
                lines.append(line)
            continue
        lines.append(line)
    found = guard.problems("PaperPilotIntradayWorker", "\n".join(lines) + "\n")
    assert found and any("retry qualifier" in f or "version output" in f for f in found)


def test_change_set_expected_account_removal_without_new_version_is_blocked():
    old = worker_env_template("PA000000000", version_id=OLD)
    new = worker_env_template(None, version_id=OLD)
    cs = change_set(W, [env_code_change()])
    found = guard.change_set_problems(W, cs, new, ACCT, old, _previous_stack(cs))
    assert found and any("new published worker version" in f or "retry qualifier" in f for f in found)


def test_change_set_environment_compared_completely_after_removing_expected_account():
    old = worker_env_template("PA000000000", version_id=OLD)
    new = worker_env_template(None, version_id=NEW)
    old["Resources"]["Worker11F36D0F"]["Properties"]["Environment"]["KmsKeyArn"] = "arn:old"
    new["Resources"]["Worker11F36D0F"]["Properties"]["Environment"]["KmsKeyArn"] = "arn:new"
    cs = change_set(W, worker_env_release())
    found = guard.change_set_problems(W, cs, new, ACCT, old, _previous_stack(cs))
    assert found and any("Environment" in f or "EXPECTED_ACCOUNT" in f for f in found)


def test_change_set_expected_account_removal_missing_version_output_is_blocked():
    old = worker_env_template("PA000000000", version_id=OLD)
    new = worker_env_template(None, version_id=NEW, output_version=None)
    cs = change_set(W, worker_env_release())
    found = guard.change_set_problems(W, cs, new, ACCT, old, _previous_stack(cs))
    assert found and any("PaperWorkerVersion" in f for f in found)


def test_change_set_expected_account_removal_stale_version_output_is_blocked():
    old = worker_env_template("PA000000000", version_id=OLD)
    new = worker_env_template(None, version_id=NEW, output_version=OLD)
    cs = change_set(W, worker_env_release())
    found = guard.change_set_problems(W, cs, new, ACCT, old, _previous_stack(cs))
    assert found and any("PaperWorkerVersion" in f for f in found)


def test_template_removal_without_environment_in_change_set_still_requires_version_output():
    # Templates show the one-time removal, but the change-set summary omits Environment.
    old = worker_env_template("PA000000000", version_id=OLD)
    missing = worker_env_template(None, version_id=NEW, output_version=None)
    stale = worker_env_template(None, version_id=NEW, output_version=OLD)
    cs = change_set(W, worker_release())  # Code + version pair, no Environment detail
    for new in (missing, stale):
        found = guard.change_set_problems(W, cs, new, ACCT, old, _previous_stack(cs))
        assert found and any("PaperWorkerVersion" in f for f in found)


def test_template_removal_without_environment_or_qualifier_in_change_set_is_blocked():
    old = worker_env_template("PA000000000", version_id=OLD)
    new = worker_env_template(None, version_id=NEW)
    cs = change_set(W, [code_change("Worker11F36D0F"), version("Add", NEW),
                        version("Remove", OLD, "Retain")])
    found = guard.change_set_problems(W, cs, new, ACCT, old, _previous_stack(cs))
    assert found and any("retry qualifier" in f or "PaperWorkerVersion" in f for f in found)

def test_pp57_preliminary_diff_requires_exact_new_resources():
    text = fixture("daily_code_only.txt")
    # Add the reviewed table and policy shape to the real code-only fixture.
    added = ("[+] AWS::DynamoDB::Table PaperPilot/FailureAlertBudget FailureAlertBudget6133FE1C\n"
             "[~] AWS::IAM::Policy PaperPilot/WeeklyPaperTrade/ServiceRole/DefaultPolicy "
             "WeeklyPaperTradeServiceRoleDefaultPolicy9491B523\n"
             " └─ [~] PolicyDocument\n")
    text = text.replace("Resources\n", "Resources\n"+added)
    assert guard.problems("PaperPilot", text) == []
    assert guard.problems("PaperPilot", text.replace("FailureAlertBudget6133FE1C","OtherTable"))
    assert guard.problems("PaperPilot", text.replace("└─ [~] PolicyDocument","└─ [~] Roles"))
    assert guard.problems("PaperPilot", text.replace("[+] AWS::DynamoDB::Table","[-] AWS::DynamoDB::Table"))
    assert guard.problems("PaperPilot", text.replace("Resources\n",
        "Resources\n[~] AWS::SSM::Parameter PaperPilot/KillSwitch KillSwitch4130B528\n"))


def test_pp57_real_template_diff_formats():
    assert guard.problems("PaperPilot", fixture("pp57_daily.txt"), account=LIVE_ACCOUNT) == []
    worker = fixture("pp57_worker.txt")
    assert guard.problems("PaperPilotIntradayWorker", worker, account=LIVE_ACCOUNT) == []
    assert guard.problems("PaperPilotIntradayWorker", worker.replace(" orphan", " destroy"), account=LIVE_ACCOUNT)
    assert guard.problems("PaperPilotIntradayWorker", worker.replace("WorkerExecutionFailuresPolicy808D4C30", "OtherPolicy"), account=LIVE_ACCOUNT)
