#!/usr/bin/env python3
"""Decide whether a deploy is safe to run without a person reviewing it.

Usage:
  python scripts/ci_deploy_guard.py STACK DIFF_FILE [--account ACCOUNT_ID]  # cdk diff --no-color output
  python scripts/ci_deploy_guard.py --change-set STACK CHANGE_SET_JSON TEMPLATE_JSON --account ACCOUNT_ID
      # CHANGE_SET_JSON: aws cloudformation describe-change-set, by the change set's ID
      # TEMPLATE_JSON: that change set's template (get-template --change-set-name ID)

Exit 0 means only allowlisted changes; exit 1 prints why not. Both checks fail
closed: anything they don't recognise needs a reviewed deploy by hand. The
change-set check is the one that authorises a deploy, because the workflow
executes exactly that change set.

Allowed automatically, and nothing else:
- No changes.
- A new copy of a known Lambda's code: `PaperPilot/WeeklyPaperTrade` or
  `PaperPilotIntradayWorker/Worker`, with only `Code` (and the asset `Metadata`)
  changing. Any other property, such as `Environment` (kill switch parameter,
  secret name, broker address, budget, loss limit, account),
  `ReservedConcurrentExecutions`, `Role`, `Timeout` or `Runtime`, is blocked.
- On `PaperPilotIntradayWorker` only, the worker's new published version as one
  matched pair: exactly one new `Worker/CurrentVersion` added and exactly one old
  one removed and retained (`orphan`, or `PolicyAction: Retain` in a change set,
  never `destroy`). With that pair, the worker's `EventInvokeConfig` may be replaced
  only because its `Qualifier` moves from the old version to the new one, and the
  `PaperWorkerVersion` output may follow the new version.

Blocked, among everything else: any kill switch parameter, the Alpaca keys secret,
any schedule, any IAM change, versions on the daily stack, an unpaired or deleted
version, any other added, removed or replaced resource, an empty section, and an
empty, unreadable, truncated or mismatched diff or change set.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
RESOURCE_LINE = re.compile(
    r"^\[(?P<op>[+~-])\] (?P<type>AWS::[A-Za-z0-9]+::[A-Za-z0-9]+) (?P<path>\S+) (?P<logical>\S+)(?: (?P<flag>.+))?$")
# First-level property under a resource, e.g. " ├─ [~] Code" or " └─ [~] Qualifier (requires replacement)".
TOP_PROPERTY = re.compile(r"^ [├└]─ \[(?P<op>[+~-])\] (?P<name>[A-Za-z0-9]+)(?P<rest>.*)$")
DEEPER = re.compile(r"^ +\S")  # nested property lines and their values are indented
OUTPUT_LINE = re.compile(r"^\[(?P<op>[+~-])\] Output (?P<name>\S+)(?P<rest>.*)$")
NO_DIFF = "There were no differences"
KNOWN_SECTIONS = {
    "Resources", "Outputs", "Parameters", "Conditions", "Mappings", "Other Changes",
    "IAM Statement Changes", "IAM Policy Changes", "Security Group Changes",
}
REVIEW_SECTIONS = KNOWN_SECTIONS - {"Resources", "Outputs"}
NOISE = re.compile(
    r"^(✨\s+Number of stacks with differences: \d+"
    r"|Hold on while we create a read-only change set.*"
    r"|Creating a change set.*"
    r"|Could not create a change set.*"
    r"|Bundling asset .*"
    r"|AI agent detected"
    r"|WARNING: .*"
    r"|.*feature flags are not configured.*"
    r")$")
PROTECTED_TYPES = {
    "AWS::SSM::Parameter": "a kill switch parameter",
    "AWS::SecretsManager::Secret": "the Alpaca keys secret",
    "AWS::Scheduler::Schedule": "a trading schedule",
    "AWS::Scheduler::ScheduleGroup": "the schedule group",
}
REGION = "us-west-2"
REPLACE_FLAG = re.compile(r"\b(replace|may replace|requires replacement|may be replaced)\b", re.IGNORECASE)

# What each stack may change automatically. Logical IDs come from the synthesized templates.
STACKS = {
    "PaperPilot": {
        "functions": {"PaperPilot/WeeklyPaperTrade": "WeeklyPaperTrade22736586"},
    },
    "PaperPilotIntradayWorker": {
        "functions": {"PaperPilotIntradayWorker/Worker": "Worker11F36D0F"},
        "version_path": "PaperPilotIntradayWorker/Worker/CurrentVersion",
        "version_id": re.compile(r"^WorkerCurrentVersion8AEC97EC[0-9a-f]{32}$"),
        "config_path": "PaperPilotIntradayWorker/Worker/CurrentVersion/EventInvokeConfig",
        "config_id": "WorkerCurrentVersionEventInvokeConfig213850B8",
        "version_output": "PaperWorkerVersion",
    },
}
CODE_PROPERTIES = {"Code", "Metadata"}


def _version_pair(stack: str, rules: dict, added: list[dict], removed: list[dict],
                  retained) -> tuple[list[str], tuple[str, str] | None]:
    """The worker's version change must be none, or exactly one new and one kept old version."""
    if not added and not removed:
        return [], None
    if "version_id" not in rules:
        return [f"{stack}: has a Lambda version change, which this stack never makes"], None
    found: list[str] = []
    for v in added + removed:
        if not rules["version_id"].match(v["logical"]) or v.get("path", rules["version_path"]) != rules["version_path"]:
            found.append(f"{stack}: a Lambda version that isn't the worker's current version: {v['line']}")
    for v in removed:
        if not retained(v):
            found.append(f"{stack}: deletes a worker version instead of keeping it (schedules may use it): {v['line']}")
    if len(added) != 1 or len(removed) != 1:
        found.append(f"{stack}: worker versions must change as one new version and one kept old version "
                     f"(got {len(added)} added, {len(removed)} removed)")
    if found:
        return found, None
    return [], (removed[0]["logical"], added[0]["logical"])


# ---------------------------------------------------------------- cdk diff text

def _clean(text: str) -> list[str]:
    return [ANSI.sub("", line).rstrip() for line in text.splitlines()]


def _resources(lines: list[str]) -> list[dict]:
    """Group the Resources section into entries with their properties and nested lines."""
    out: list[dict] = []
    for line in lines:
        m = RESOURCE_LINE.match(line)
        if m:
            out.append({**m.groupdict(), "flag": m["flag"] or "", "line": line,
                        "props": [], "body": [], "unparsed": []})
            continue
        if not out:
            out.append({"type": None, "line": line})
            continue
        p = TOP_PROPERTY.match(line)
        if p:
            out[-1]["props"].append((p["op"], p["name"], p["rest"].strip()))
            out[-1]["body"].append(line)
        elif DEEPER.match(line):
            out[-1]["body"].append(line)
        else:
            out[-1]["unparsed"].append(line)
    return out


def _diff_problems(stack: str, rules: dict, sections: dict[str, list[str]]) -> list[str]:
    found: list[str] = []
    versions_added: list[dict] = []
    versions_removed: list[dict] = []
    configs: list[dict] = []
    for r in _resources(sections.get("Resources", [])):
        if r["type"] is None:
            found.append(f"{stack}: unrecognised line in Resources: {r['line']}")
            continue
        if r["unparsed"]:
            found.append(f"{stack}: unrecognised diff line under {r['line']}: {r['unparsed'][0]}")
            continue
        rtype, op, line = r["type"], r["op"], r["line"]
        names = {name for _, name, _ in r["props"]}
        if rtype in PROTECTED_TYPES:
            found.append(f"{stack}: changes {PROTECTED_TYPES[rtype]}: {line}")
        elif rtype == "AWS::Lambda::Version" and op in "+-":
            (versions_added if op == "+" else versions_removed).append(r)
        elif rtype == "AWS::Lambda::EventInvokeConfig" and op == "~":
            configs.append(r)
        elif rtype == "AWS::Lambda::Function" and op == "~":
            if rules["functions"].get(r["path"]) != r["logical"]:
                found.append(f"{stack}: changes a Lambda that isn't on the allowlist: {line}")
            elif REPLACE_FLAG.search(r["flag"]) or any(REPLACE_FLAG.search(rest) for _, _, rest in r["props"]):
                found.append(f"{stack}: replaces a Lambda function: {line}")
            elif not names:
                found.append(f"{stack}: Lambda change with no properties shown: {line}")
            elif names - CODE_PROPERTIES:
                found.append(f"{stack}: changes Lambda settings {', '.join(sorted(names - CODE_PROPERTIES))}, "
                             f"not just its code: {line}")
        else:
            verb = {"+": "adds", "-": "removes", "~": "changes"}[op]
            found.append(f"{stack}: {verb} a resource that isn't on the allowlist: {line}")

    version_found, pair = _version_pair(stack, rules, versions_added, versions_removed,
                                        retained=lambda v: v["flag"] == "orphan")
    found.extend(version_found)
    for c in configs:
        line = c["line"]
        names = {name for _, name, _ in c["props"]}
        body = "\n".join(c["body"])
        if c["path"] != rules.get("config_path") or c["logical"] != rules.get("config_id"):
            found.append(f"{stack}: changes a Lambda retry setting that isn't the worker's: {line}")
        elif names != {"Qualifier"}:
            found.append(f"{stack}: changes the worker's retry or failure settings: {line}")
        elif pair is None:
            found.append(f"{stack}: moves the worker's retry settings without a new worker version: {line}")
        else:
            old, new = pair
            if not (re.search(rf"\[-\].*\b{re.escape(old)}\b", body)
                    and re.search(rf"\[\+\].*\b{re.escape(new)}\b", body)):
                found.append(f"{stack}: the worker's retry settings don't move to the new version: {line}")

    for line in sections.get("Outputs", []):
        m = OUTPUT_LINE.match(line)
        if m is None:
            if not DEEPER.match(line):
                found.append(f"{stack}: unrecognised line in Outputs: {line}")
            continue
        if m["name"] != rules.get("version_output") or m["op"] != "~" or pair is None:
            found.append(f"{stack}: changes an output that isn't on the allowlist: {line}")
        elif pair[1] not in m["rest"].split(" to ", 1)[-1]:
            found.append(f"{stack}: the version output doesn't point to the new version: {line}")
    return found


def problems(stack: str, diff: str, account: str | None = None) -> list[str]:
    """Check `cdk diff --no-color` output for one stack."""
    rules = STACKS.get(stack)
    if rules is None:
        return [f"{stack}: not a stack this workflow may deploy"]
    lines = _clean(diff)
    if not any(line.strip() for line in lines):
        return [f"{stack}: the diff is empty, so it can't be checked"]
    if any(re.search(r"does not exist|doesn't exist|no stack named", line, re.IGNORECASE) for line in lines):
        return [f"{stack}: the stack isn't deployed here yet; deploy it by hand the first time"]
    headers = [i for i, line in enumerate(lines) if line.startswith("Stack ")]
    expected_headers = {f"Stack {stack}"}
    # Live CDK diff includes the target environment; fixtures and template-only
    # diffs may omit it. Never accept a qualified header without an exact account.
    if account and re.fullmatch(r"\d{12}", account):
        expected_headers.add(f"Stack {stack} (aws://{account}/{REGION})")
    if len(headers) != 1 or lines[headers[0]] not in expected_headers:
        return [f"{stack}: the diff isn't cdk diff output for this one stack"]

    # Lines before the "Stack" header are build output (bundling, pip, construct
    # warnings); cdk lists every change after the header.
    sections: dict[str, list[str]] = {}
    current: str | None = None
    found: list[str] = []
    saw_no_diff = False
    for line in lines[headers[0] + 1:]:
        if not line.strip():
            current = None
        elif line == NO_DIFF:
            saw_no_diff, current = True, None
        elif line in KNOWN_SECTIONS:
            current = line
            sections.setdefault(current, [])
        elif current is not None:
            sections[current].append(line)
        elif not NOISE.match(line):
            found.append(f"{stack}: unrecognised diff line: {line}")

    if saw_no_diff and sections:
        found.append(f"{stack}: the diff says 'no differences' and also lists changes")
    if not saw_no_diff and not sections:
        found.append(f"{stack}: the diff shows neither changes nor 'There were no differences'")
    for name in sorted(sections):
        if name in REVIEW_SECTIONS:
            found.append(f"{stack}: the diff has {name}, which need a reviewed deploy")
        elif not sections[name]:
            found.append(f"{stack}: the {name} section is empty, so the diff looks cut off")
    found.extend(_diff_problems(stack, rules, sections))
    return found


# ---------------------------------------------------------------- change set JSON

def _targets(details: list) -> tuple[set, set, set]:
    attrs, names, causes = set(), set(), set()
    for d in details:
        target = (d.get("Target") or {}) if isinstance(d, dict) else {}
        attrs.add(target.get("Attribute"))
        if target.get("Attribute") == "Properties":
            names.add(target.get("Name"))
        if isinstance(d, dict) and d.get("CausingEntity"):
            causes.add(str(d["CausingEntity"]))
    return attrs, names, causes


def change_set_problems(stack: str, change_set: object, template: object = None,
                        account: str | None = None) -> list[str]:
    """Check `aws cloudformation describe-change-set` output: the change set that will run.

    With `template` (the change set's own template) and `account`, also check that the
    change set ID and stack ID are in that account and region, and that the new worker
    version and its retry setting point at the worker function and that version.
    """
    rules = STACKS.get(stack)
    if rules is None:
        return [f"{stack}: not a stack this workflow may deploy"]
    if not isinstance(change_set, dict):
        return [f"{stack}: the change set isn't a JSON object"]
    if change_set.get("StackName") != stack:
        return [f"{stack}: the change set is for stack {change_set.get('StackName')!r}"]
    acct = re.escape(account) if account else r"\d{12}"
    cs_id = str(change_set.get("ChangeSetId") or "")
    stack_id = str(change_set.get("StackId") or "")
    if not re.fullmatch(rf"arn:aws:cloudformation:{REGION}:{acct}:changeSet/[A-Za-z0-9-]+/[0-9a-f-]{{36}}", cs_id):
        return [f"{stack}: the change set ID isn't one in this account and region"]
    if not re.fullmatch(rf"arn:aws:cloudformation:{REGION}:{acct}:stack/{re.escape(stack)}/[0-9a-f-]{{36}}", stack_id):
        return [f"{stack}: the change set's stack isn't {stack} in this account and region"]
    if change_set.get("Status") != "CREATE_COMPLETE" or change_set.get("ExecutionStatus") != "AVAILABLE":
        return [f"{stack}: the change set isn't ready to run "
                f"(status {change_set.get('Status')}, execution {change_set.get('ExecutionStatus')})"]
    if change_set.get("NextToken"):
        return [f"{stack}: the change set has more pages than were checked"]
    # CDK prepares ordinary UPDATE change sets with IncludeNestedStacks=True.
    # That request option is not evidence of a nested resource. Reject actual
    # nested/child change-set links and require a flat, fully checked template.
    include_nested = change_set.get("IncludeNestedStacks")
    if include_nested is not None and not isinstance(include_nested, bool):
        return [f"{stack}: malformed IncludeNestedStacks metadata"]
    if change_set.get("ParentChangeSetId") or change_set.get("RootChangeSetId") not in (None, "", cs_id):
        return [f"{stack}: nested stacks aren't allowed"]
    if include_nested and template is None:
        return [f"{stack}: the change set's template is required to rule out nested stacks"]
    changes = change_set.get("Changes")
    if not isinstance(changes, list) or not changes:
        return [f"{stack}: the change set lists no changes"]

    found: list[str] = []
    added: list[dict] = []
    removed: list[dict] = []
    configs: list[tuple[dict, str]] = []
    for item in changes:
        rc = item.get("ResourceChange") if isinstance(item, dict) else None
        if not isinstance(item, dict) or item.get("Type") != "Resource" or not isinstance(rc, dict):
            found.append(f"{stack}: unrecognised change set entry"[:300])
            continue
        if rc.get("ChangeSetId") or item.get("ChangeSetId"):
            found.append(f"{stack}: nested child change-set links are not allowed")
            continue
        action, rtype, logical = rc.get("Action"), rc.get("ResourceType"), rc.get("LogicalResourceId")
        label = f"{action} {rtype} {logical}"
        details = rc.get("Details") or []
        scope = set(rc.get("Scope") or [])
        if rtype in PROTECTED_TYPES:
            found.append(f"{stack}: changes {PROTECTED_TYPES[rtype]}: {label}")
        elif rtype == "AWS::Lambda::Version" and action in ("Add", "Remove"):
            entry = {"logical": logical or "", "line": label, "policy": rc.get("PolicyAction")}
            (added if action == "Add" else removed).append(entry)
        elif rtype == "AWS::Lambda::EventInvokeConfig" and action == "Modify":
            configs.append((rc, label))
        elif rtype == "AWS::Lambda::Function" and action == "Modify":
            attrs, names, _ = _targets(details)
            if logical not in rules["functions"].values():
                found.append(f"{stack}: changes a Lambda that isn't on the allowlist: {label}")
            elif rc.get("Replacement") != "False":
                found.append(f"{stack}: may replace a Lambda function: {label}")
            elif not scope or scope - {"Properties", "Metadata"}:
                found.append(f"{stack}: changes Lambda parts {sorted(scope)}: {label}")
            elif not details or attrs - {"Properties", "Metadata"} or names - {"Code"}:
                found.append(f"{stack}: changes Lambda settings {sorted(n for n in names if n)}, "
                             f"not just its code: {label}")
        else:
            found.append(f"{stack}: {str(action).lower()} on a resource that isn't on the allowlist: {label}")

    version_found, pair = _version_pair(stack, rules, added, removed,
                                        retained=lambda v: v["policy"] == "Retain")
    found.extend(version_found)
    for rc, label in configs:
        attrs, names, causes = _targets(rc.get("Details") or [])
        if rc.get("LogicalResourceId") != rules.get("config_id"):
            found.append(f"{stack}: changes a Lambda retry setting that isn't the worker's: {label}")
        elif attrs != {"Properties"} or names != {"Qualifier"}:
            found.append(f"{stack}: changes the worker's retry or failure settings: {label}")
        elif pair is None:
            found.append(f"{stack}: moves the worker's retry settings without a new worker version: {label}")
        elif not any(c.split(".")[0] == pair[1] for c in causes):
            found.append(f"{stack}: the worker's retry settings don't move to the new version: {label}")
    if template is not None:
        found.extend(template_problems(stack, rules, template, pair))
    return found


def template_problems(stack: str, rules: dict, template: object, pair: tuple[str, str] | None) -> list[str]:
    """Check the change set's template: the new version and its retry setting belong to the worker."""
    if not isinstance(template, dict) or not isinstance(template.get("Resources"), dict):
        return [f"{stack}: the change set's template can't be read"]
    resources = template["Resources"]
    if template.get("Transform") or any(not isinstance(r, dict) or not isinstance(r.get("Type"), str)
                                        for r in resources.values()):
        return [f"{stack}: the change set template contains a transform or unreadable resource"]
    if any(r["Type"] == "AWS::CloudFormation::Stack" for r in resources.values()):
        return [f"{stack}: nested stacks aren't allowed in the change set template"]
    versions = [k for k, r in resources.items() if isinstance(r, dict) and r.get("Type") == "AWS::Lambda::Version"]
    if "version_id" not in rules:
        return [f"{stack}: the template has a Lambda version, which this stack never has"] if versions else []
    worker = next(iter(rules["functions"].values()))
    found: list[str] = []
    if len(versions) != 1:
        return [f"{stack}: the template should hold exactly one worker version, not {len(versions)}"]
    current = versions[0]
    if pair is not None and current != pair[1]:
        found.append(f"{stack}: the template's worker version isn't the one the change set adds")
    if (resources[current].get("Properties") or {}).get("FunctionName") != {"Ref": worker}:
        found.append(f"{stack}: the new version isn't a version of the worker function")
    config = (resources.get(rules["config_id"]) or {}).get("Properties") or {}
    if config.get("FunctionName") != {"Ref": worker}:
        found.append(f"{stack}: the worker's retry settings aren't on the worker function")
    if config.get("Qualifier") != {"Fn::GetAtt": [current, "Version"]}:
        found.append(f"{stack}: the worker's retry settings don't point at the current worker version")
    return found


def main(argv: list[str]) -> int:
    args = argv[1:]
    if args and args[0] == "--change-set":
        rest = args[1:]
        account = None
        if "--account" in rest:
            i = rest.index("--account")
            account = rest[i + 1] if i + 1 < len(rest) else ""
            rest = rest[:i] + rest[i + 2:]
        if len(rest) != 3 or not account or not re.fullmatch(r"\d{12}", account):
            print("usage: ci_deploy_guard.py --change-set STACK CHANGE_SET_JSON TEMPLATE_JSON "
                  "--account ACCOUNT_ID", file=sys.stderr)
            return 2
        stack, cs_path, tpl_path = rest
        try:
            change_set = json.loads(Path(cs_path).read_text(encoding="utf-8"))
            template = json.loads(Path(tpl_path).read_text(encoding="utf-8"))
            # GetTemplate TemplateBody is a string; AWS CLI --output json may
            # serialize that string before we read it. Unwrap JSON at most once.
            if isinstance(template, str):
                template = json.loads(template)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"Automatic deploy stopped: can't read the change set or its template ({exc}).")
            return 1
        found = change_set_problems(stack, change_set, template, account)
        what = "change set"
    else:
        account = None
        if len(args) == 4 and args[2] == "--account" and re.fullmatch(r"\d{12}", args[3]):
            account = args[3]
            args = args[:2]
        if len(args) != 2:
            print("usage: ci_deploy_guard.py STACK DIFF_FILE [--account ACCOUNT_ID]", file=sys.stderr)
            return 2
        stack, path = args
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(f"Automatic deploy stopped: can't read the diff ({exc}).")
            return 1
        found = problems(stack, text, account)
        what = "diff"
    if found:
        print("Automatic deploy stopped. These changes need a reviewed deploy by hand:")
        for p in found:
            print(f"  - {p}")
        return 1
    print(f"{stack}: the {what} has only allowlisted changes; safe to deploy automatically")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
