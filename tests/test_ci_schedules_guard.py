"""scripts/ci_schedules_guard.py: the intraday schedules may only follow the worker's new
version, each keeping its live ENABLED/DISABLED state."""
from __future__ import annotations

import copy
import importlib.util
import json
import re
from pathlib import Path

import pytest

import schedules_fixtures as fx

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("ci_schedules_guard", ROOT / "scripts" / "ci_schedules_guard.py")
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

ON = fx.states(enabled=fx.NAMES)                  # every schedule on
MIXED = fx.states()                               # only the scan on
OFF = fx.states(enabled=())                       # every schedule off


def check(state_map=MIXED, cs=None, tpl=None, prev_tpl=None, prev_stack=None, exp=None):
    return guard.change_set_problems(
        exp if exp is not None else fx.expected(state_map),
        cs if cs is not None else fx.change_set(state_map),
        tpl if tpl is not None else fx.template(),
        prev_tpl if prev_tpl is not None else fx.previous_template(),
        prev_stack if prev_stack is not None else fx.schedules_stack(),
        fx.ACCOUNT)


# --- the list of schedules matches the stack -------------------------------------

def test_schedule_names_and_parameters_match_the_cdk_stack():
    ts = (ROOT / "infra" / "lib" / "intraday-schedules-stack.ts").read_text()
    block = ts[ts.index("const SCHEDULES = ["):ts.index("] as const;")]
    ids = re.findall(r'\[\s*"([A-Za-z]+)",\s*"[^"]+",\s*"[a-z_]+"\s*\]', block)
    assert len(ids) == 9
    want = {"paperpilot-intraday-" + re.sub(r"([a-z])([A-Z])", r"\1-\2", i).lower(): f"{i}State" for i in ids}
    assert guard.SCHEDULES == want
    assert list(guard.SCHEDULES) == fx.NAMES
    assert guard.GROUP in ts


# --- plan ------------------------------------------------------------------------

def test_plan_reads_the_new_version_and_every_live_state():
    found, exp = guard.plan(fx.worker_stack("5"), fx.schedules_stack("3"), fx.worker_version("5"),
                            fx.live(MIXED), fx.ACCOUNT)
    assert found == []
    assert exp == fx.expected(MIXED)
    lines = guard.parameter_lines(exp)
    assert lines[0] == f"{fx.STACK}:PaperWorkerVersion=5"
    assert f"{fx.STACK}:ScanState=ENABLED" in lines and f"{fx.STACK}:MissedScanCheckState=DISABLED" in lines
    assert len(lines) == 10
    # The worker's name and the alert address are never passed: they stay as deployed.
    assert not any("PaperWorkerName" in line or "AlertEmail" in line for line in lines)


@pytest.mark.parametrize("state_map", [ON, OFF, MIXED])
def test_plan_keeps_states_as_they_are(state_map):
    _, exp = guard.plan(fx.worker_stack(), fx.schedules_stack(), fx.worker_version(), fx.live(state_map), fx.ACCOUNT)
    assert exp["states"] == state_map


def test_plan_allows_the_same_version_so_a_run_can_catch_up_states():
    found, exp = guard.plan(fx.worker_stack("3"), fx.schedules_stack("3"), fx.worker_version("3"),
                            fx.live(MIXED), fx.ACCOUNT)
    assert found == [] and exp["worker_version"] == "3"


@pytest.mark.parametrize("worker,schedules,version,live,message", [
    (fx.worker_stack("2"), fx.schedules_stack("3"), fx.worker_version("2"), fx.live(MIXED), "older"),
    (fx.worker_stack("5", name="paperpilot-intraday-paper-b"), fx.schedules_stack(),
     fx.worker_version("5", name="paperpilot-intraday-paper-b"), fx.live(MIXED), "worker's name"),
    (fx.worker_stack("5", name="PaperPilot-WeeklyPaperTrade"), fx.schedules_stack(),
     fx.worker_version("5"), fx.live(MIXED), "isn't the paper worker"),
    (fx.worker_stack("$LATEST"), fx.schedules_stack(), fx.worker_version("5"), fx.live(MIXED), "version number"),
    (fx.worker_stack("5", status="UPDATE_ROLLBACK_COMPLETE"), fx.schedules_stack(), fx.worker_version(),
     fx.live(MIXED), "can't be trusted"),
    (fx.worker_stack(), fx.schedules_stack(status="UPDATE_IN_PROGRESS"), fx.worker_version(), fx.live(MIXED),
     "fix it by hand"),
    (fx.worker_stack(), fx.schedules_stack(), {}, fx.live(MIXED), "isn't a published version"),
    (fx.worker_stack(), fx.schedules_stack(), fx.worker_version("4"), fx.live(MIXED), "isn't a published version"),
    (fx.worker_stack(), fx.schedules_stack(email=""), fx.worker_version(), fx.live(MIXED), "AlertEmail"),
])
def test_plan_stops(worker, schedules, version, live, message):
    found, exp = guard.plan(worker, schedules, version, live, fx.ACCOUNT)
    assert exp is None and any(message in p for p in found), found


def test_plan_stops_on_a_missing_or_odd_schedule():
    live = fx.live(MIXED)
    del live["paperpilot-intraday-scan"]
    found, exp = guard.plan(fx.worker_stack(), fx.schedules_stack(), fx.worker_version(), live, fx.ACCOUNT)
    assert exp is None and "nine intraday schedules" in found[0]
    live = fx.live(MIXED)
    live["paperpilot-intraday-scan"]["State"] = "PAUSED"
    found, exp = guard.plan(fx.worker_stack(), fx.schedules_stack(), fx.worker_version(), live, fx.ACCOUNT)
    assert exp is None and "PAUSED" in found[0]
    live = fx.live(MIXED)
    live["paperpilot-intraday-scan"]["GroupName"] = "default"
    found, exp = guard.plan(fx.worker_stack(), fx.schedules_stack(), fx.worker_version(), live, fx.ACCOUNT)
    assert exp is None


def _retarget(live, versions):
    """Point each schedule at its own target (a version number or a whole ARN)."""
    for n, v in zip(fx.NAMES, versions):
        live[n]["Target"]["Arn"] = v if v.startswith("arn:") else (
            f"arn:aws:lambda:{fx.REGION}:{fx.ACCOUNT}:function:{fx.WORKER}:{v}")
    return live


@pytest.mark.parametrize("targets,message", [
    (["7"] * 9, "someone moved them by hand"),                     # newer than the stack says (Dot's case)
    (["3"] * 8 + ["2"], "someone moved them by hand"),             # mixed
    (["3"] * 8 + ["prod"], "numbered version"),                    # an alias
    (["3"] * 8 + ["$LATEST"], "numbered version"),
    (["3"] * 8 + [f"arn:aws:lambda:{fx.REGION}:{fx.ACCOUNT}:function:PaperPilot-WeeklyPaperTrade:3"],
     "numbered version"),                                          # another function
    (["3"] * 8 + [f"arn:aws:lambda:{fx.REGION}:210987654321:function:{fx.WORKER}:3"], "numbered version"),
    (["3"] * 8 + [f"arn:aws:lambda:us-east-1:{fx.ACCOUNT}:function:{fx.WORKER}:3"], "numbered version"),
])
def test_plan_stops_when_live_targets_dont_match_the_stack(targets, message):
    live = _retarget(fx.live(MIXED), targets)
    found, exp = guard.plan(fx.worker_stack("5"), fx.schedules_stack("3"), fx.worker_version("5"), live, fx.ACCOUNT)
    assert exp is None and any(message in p for p in found), found


@pytest.mark.parametrize("edit", [
    lambda s: s.__setitem__("ScheduleExpression", "cron(0 9 ? * MON-FRI *)"),
    lambda s: s.__setitem__("ScheduleExpressionTimezone", "UTC"),
    lambda s: s.__setitem__("FlexibleTimeWindow", {"Mode": "FLEXIBLE", "MaximumWindowInMinutes": 15}),
    lambda s: s.__setitem__("EndDate", "2027-01-01T00:00:00Z"),
    lambda s: s["Target"].__setitem__("Input", s["Target"]["Input"].replace('"scan"', '"exit"')),
    lambda s: s["Target"].__setitem__("RetryPolicy", {"MaximumEventAgeInSeconds": 3600, "MaximumRetryAttempts": 5}),
    lambda s: s["Target"].pop("DeadLetterConfig"),
    lambda s: s["Target"].__setitem__("RoleArn", f"arn:aws:iam::{fx.ACCOUNT}:role/Admin"),
    lambda s: s["Target"].__setitem__("EcsParameters", {}),
])
def test_plan_stops_on_a_schedule_changed_by_hand(edit):
    live = fx.live(MIXED)
    edit(live["paperpilot-intraday-scan"])
    found, exp = guard.plan(fx.worker_stack(), fx.schedules_stack(), fx.worker_version(), live, fx.ACCOUNT)
    assert exp is None and found, found


def test_plan_snapshots_every_setting_but_state_and_version():
    _, exp = guard.plan(fx.worker_stack(), fx.schedules_stack(), fx.worker_version(), fx.live(MIXED), fx.ACCOUNT)
    assert exp["settings"] == fx.settings(MIXED)
    scan = exp["settings"]["paperpilot-intraday-scan"]
    assert "State" not in scan and "Arn" not in scan["Target"] and scan["Target"]["RoleArn"] == fx.LIVE_ROLE


def test_plan_stops_in_another_account():
    found, exp = guard.plan(fx.worker_stack(), fx.schedules_stack(), fx.worker_version(), fx.live(MIXED),
                            "210987654321")
    assert exp is None


# --- change set: allowed ---------------------------------------------------------

@pytest.mark.parametrize("state_map", [ON, OFF, MIXED])
def test_first_move_from_the_hand_deployed_template_passes(state_map):
    assert check(state_map) == []


def test_later_move_changes_only_target_and_passes():
    prev_stack = fx.schedules_stack("5")
    prev_stack["Parameters"] = fx.stack_parameters("5", with_states=MIXED)
    cs = fx.change_set(MIXED, version="6", first=False)
    for c in cs["Changes"]:
        c["ResourceChange"]["Details"] = c["ResourceChange"]["Details"][:1]   # only Target moves
    assert check(cs=cs, prev_tpl=fx.template(), prev_stack=prev_stack, exp=fx.expected(MIXED, "6", "5")) == []


# --- change set: blocked ---------------------------------------------------------

def test_a_state_other_than_the_live_one_is_blocked():
    cs = fx.change_set(MIXED)
    for p in cs["Parameters"]:
        if p["ParameterKey"] == "MonitorOpenState":
            p["ParameterValue"] = "ENABLED"
    assert any("MonitorOpenState isn't the planned value" in p for p in check(cs=cs))


def test_another_version_than_planned_is_blocked():
    assert any("PaperWorkerVersion isn't the planned value" in p for p in check(cs=fx.change_set(MIXED, "4")))


@pytest.mark.parametrize("key,value", [("AlertEmail", "someone@else.example"),
                                       ("PaperWorkerName", "paperpilot-intraday-paper-b")])
def test_changing_name_or_alert_address_is_blocked(key, value):
    cs = fx.change_set(MIXED)
    for p in cs["Parameters"]:
        if p["ParameterKey"] == key:
            p["ParameterValue"] = value
    assert any(key in p for p in check(cs=cs))


def test_an_extra_or_missing_parameter_is_blocked():
    cs = fx.change_set(MIXED)
    cs["Parameters"].append({"ParameterKey": "Extra", "ParameterValue": "x"})
    assert check(cs=cs)
    cs = fx.change_set(MIXED)
    cs["Parameters"] = [p for p in cs["Parameters"] if p["ParameterKey"] != "ScanState"]
    assert check(cs=cs)


def test_a_fixed_state_in_the_template_is_blocked():
    tpl = fx.template()
    tpl["Resources"]["Scan"]["Properties"]["State"] = "ENABLED"
    assert any("Scan" in p and "parameter" in p for p in check(tpl=tpl))


def test_a_state_parameter_with_another_default_is_blocked():
    tpl = fx.template()
    tpl["Parameters"]["ScanState"]["Default"] = "ENABLED"
    assert any("ScanState" in p for p in check(tpl=tpl))


@pytest.mark.parametrize("change", [
    lambda t: t["Resources"]["Scan"]["Properties"].__setitem__("ScheduleExpression", "cron(0 9 ? * MON-FRI *)"),
    lambda t: t["Resources"]["Scan"]["Properties"]["Target"].__setitem__("Input", '{"mode":"monitor"}'),
    lambda t: t["Resources"]["Scan"]["Properties"]["Target"]["RetryPolicy"].__setitem__("MaximumRetryAttempts", 3),
    lambda t: t["Resources"][fx.QUEUE]["Properties"].__setitem__("MessageRetentionPeriod", 60),
    lambda t: t["Resources"][fx.POLICY]["Properties"]["PolicyDocument"]["Statement"].append(
        {"Action": "ssm:PutParameter", "Effect": "Allow", "Resource": "*"}),
    lambda t: t["Resources"][fx.ROLE]["Properties"]["AssumeRolePolicyDocument"]["Statement"][0].__setitem__(
        "Principal", {"AWS": "*"}),
    lambda t: t["Resources"].__setitem__("Extra", {"Type": "AWS::SNS::Topic", "Properties": {}}),
    lambda t: t["Outputs"].__setitem__("More", {"Value": "x"}),
])
def test_any_other_template_change_is_blocked(change):
    tpl = fx.template()
    change(tpl)
    assert check(tpl=tpl), "should be blocked"


def test_a_broader_invoke_permission_is_blocked():
    tpl = fx.template()
    tpl["Resources"][fx.POLICY]["Properties"]["PolicyDocument"]["Statement"][0]["Resource"] = "*"
    assert any("invoke permission" in p for p in check(tpl=tpl))
    tpl = fx.template()
    tpl["Resources"][fx.POLICY]["Properties"]["PolicyDocument"]["Statement"][0]["Resource"] = {
        "Fn::Join": ["", [*fx.ARN_HEAD[:-1], "*"]]}   # any function in the account
    assert check(tpl=tpl)


def test_a_target_other_than_the_pinned_worker_is_blocked():
    tpl = fx.template()
    for sid in fx.IDS:
        tpl["Resources"][sid]["Properties"]["Target"]["Arn"] = {"Fn::Join": ["", [*fx.ARN_HEAD, ":$LATEST"]]}
    assert any("pinned" in p for p in check(tpl=tpl))


@pytest.mark.parametrize("edit,message", [
    (lambda rc: rc.__setitem__("Replacement", "True"), "in-place"),
    (lambda rc: rc.__setitem__("Action", "Remove"), "in-place"),
    (lambda rc: rc.__setitem__("Scope", ["Properties", "Tags"]), "more than properties"),
    (lambda rc: rc["Details"][0]["Target"].__setitem__("Name", "ScheduleExpression"), "ScheduleExpression"),
    (lambda rc: rc["Details"][0]["Target"].__setitem__("RequiresRecreation", "Always"), "None"),
    (lambda rc: rc.__setitem__("LogicalResourceId", "Other"), "allowlist"),
])
def test_change_set_entries_outside_the_rule_are_blocked(edit, message):
    cs = fx.change_set(MIXED)
    edit(cs["Changes"][0]["ResourceChange"])
    found = check(cs=cs)
    assert any(message in p for p in found), found


def test_other_resource_types_in_the_change_set_are_blocked():
    cs = fx.change_set(MIXED)
    cs["Changes"].append({"Type": "Resource", "ResourceChange": {
        "Action": "Modify", "LogicalResourceId": fx.ROLE, "ResourceType": "AWS::IAM::Role",
        "Replacement": "False", "Scope": ["Properties"], "Details": [
            {"Target": {"Attribute": "Properties", "Name": "AssumeRolePolicyDocument",
                        "RequiresRecreation": "Never"}}]}})
    assert any("allowlist" in p for p in check(cs=cs))


@pytest.mark.parametrize("edit", [
    lambda cs: cs.__setitem__("StackName", "PaperPilotIntradayWorker"),
    lambda cs: cs.__setitem__("ChangeSetId", fx.CS_ID.replace(fx.ACCOUNT, "210987654321")),
    lambda cs: cs.__setitem__("StackId", fx.STACK_ID.replace("us-west-2", "us-east-1")),
    lambda cs: cs.__setitem__("Status", "FAILED"),
    lambda cs: cs.__setitem__("NextToken", "more"),
    lambda cs: cs.__setitem__("ParentChangeSetId", fx.CS_ID),
    lambda cs: cs.__setitem__("Changes", []),
])
def test_malformed_or_foreign_change_sets_are_blocked(edit):
    cs = fx.change_set(MIXED)
    edit(cs)
    assert check(cs=cs)


def test_a_plan_for_another_account_is_blocked():
    exp = fx.expected(MIXED)
    exp["account"] = "210987654321"
    assert check(exp=exp)


def test_a_deployed_stack_newer_than_the_plan_is_blocked():
    # Dot's case: the stack moved to 7 after the plan read 3; planned 5 must not run.
    prev_stack = fx.schedules_stack("7")
    assert any("not the 3 the plan read" in p for p in check(prev_stack=prev_stack))


# --- live schedules --------------------------------------------------------------

def test_live_check_before_the_run_only_compares_states():
    assert guard.live_problems(fx.expected(MIXED), fx.live(MIXED, version="3"), fx.ACCOUNT, pinned=False) == []
    switched = fx.live(MIXED)
    switched["paperpilot-intraday-monitor-open"]["State"] = "ENABLED"
    found = guard.live_problems(fx.expected(MIXED), switched, fx.ACCOUNT, pinned=False)
    assert found and "monitor-open is ENABLED" in found[0]


@pytest.mark.parametrize("edit", [
    lambda s: s["Target"].__setitem__("Input", s["Target"]["Input"].replace('"scan"', '"exit"')),
    lambda s: s.__setitem__("ScheduleExpression", "cron(55 15 ? * MON-FRI *)"),
    lambda s: s.__setitem__("Description", "changed"),
])
def test_live_check_after_the_run_catches_any_changed_setting(edit):
    # Dot's case: the scan's event became an exit and its cron moved; that must fail.
    live = fx.live(MIXED, version="5")
    edit(live["paperpilot-intraday-scan"])
    assert guard.live_problems(fx.expected(MIXED), live, fx.ACCOUNT, pinned=True)


def test_preflight_catches_another_deploy_or_a_change():
    exp = fx.expected(MIXED)
    ok = guard.preflight_problems(exp, fx.live(MIXED), fx.worker_stack("5"), fx.schedules_stack("3"), fx.ACCOUNT)
    assert ok == []
    found = guard.preflight_problems(exp, fx.live(MIXED), fx.worker_stack("6"), fx.schedules_stack("3"), fx.ACCOUNT)
    assert any("worker stack changed" in p for p in found)
    found = guard.preflight_problems(exp, fx.live(MIXED, version="4"), fx.worker_stack("5"),
                                     fx.schedules_stack("4"), fx.ACCOUNT)
    assert any("schedules stack changed" in p for p in found) and any("version 3" in p for p in found)
    found = guard.preflight_problems(exp, fx.live(MIXED), fx.worker_stack("5"),
                                     fx.schedules_stack("3", status="UPDATE_IN_PROGRESS"), fx.ACCOUNT)
    assert any("schedules stack changed" in p for p in found)


def test_live_check_after_the_run_needs_the_new_version_and_the_same_states():
    assert guard.live_problems(fx.expected(MIXED), fx.live(MIXED, version="5"), fx.ACCOUNT, pinned=True) == []
    found = guard.live_problems(fx.expected(MIXED), fx.live(MIXED, version="3"), fx.ACCOUNT, pinned=True)
    assert len(found) == 9 and "doesn't call worker version 5" in found[0]
    flipped = fx.live(OFF, version="5")
    found = guard.live_problems(fx.expected(MIXED), flipped, fx.ACCOUNT, pinned=True)
    assert found == [f"{fx.STACK}: schedule paperpilot-intraday-scan is DISABLED, but it was ENABLED "
                     "when this deploy started"]


# --- command line ----------------------------------------------------------------

def _write(path: Path, data) -> str:
    path.write_text(json.dumps(data))
    return str(path)


def test_command_line_plan_check_and_live(tmp_path, capsys):
    live = tmp_path / "live"
    live.mkdir()
    for name, s in fx.live(MIXED).items():
        _write(live / f"{name}.json", s)
    args = ["g", "plan", str(tmp_path), _write(tmp_path / "w.json", fx.worker_stack()),
            _write(tmp_path / "s.json", fx.schedules_stack()), _write(tmp_path / "v.json", fx.worker_version()),
            str(live), "--account", fx.ACCOUNT]
    assert guard.main(args) == 0
    assert "from worker version 3 to 5" in capsys.readouterr().out
    exp = str(tmp_path / "expected.json")
    assert (tmp_path / "parameters.txt").read_text().splitlines()[0] == f"{fx.STACK}:PaperWorkerVersion=5"
    # TemplateBody arrives as a JSON string, as from `get-template --output json`.
    args = ["g", "check", exp, _write(tmp_path / "cs.json", fx.change_set(MIXED)),
            _write(tmp_path / "t.json", json.dumps(fx.template())),
            _write(tmp_path / "pt.json", json.dumps(fx.previous_template())),
            _write(tmp_path / "ps.json", fx.schedules_stack()), "--account", fx.ACCOUNT]
    assert guard.main(args) == 0
    assert guard.main(["g", "live", exp, str(live), "--account", fx.ACCOUNT]) == 0
    assert guard.main(["g", "live", exp, str(live), "--account", fx.ACCOUNT, "--pinned"]) == 1
    assert guard.main(["g", "check", exp, "--account", fx.ACCOUNT]) == 2
    assert guard.main(["g", "live", exp, str(live)]) == 2


def test_command_line_unreadable_input_fails_closed(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert guard.main(["g", "live", str(bad), str(tmp_path), "--account", fx.ACCOUNT]) == 1
