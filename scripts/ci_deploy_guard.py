#!/usr/bin/env python3
"""Decide whether a `cdk diff` is safe to deploy without a person reviewing it.

Usage: python scripts/ci_deploy_guard.py STACK_NAME DIFF_FILE

DIFF_FILE is the output of `cdk diff STACK_NAME --no-color` for one stack. Exit 0
means the diff holds only changes on the allowlist below. Exit 1 prints why not.

It fails closed: anything it doesn't recognise needs a reviewed deploy by hand.

Allowed automatically (nothing else is):
- "There were no differences".
- A new copy of the Lambda code: an `AWS::Lambda::Function` change whose only
  properties are `Code` and `Metadata` (the asset path). Any other property, such as
  `Environment` (kill switch parameter, secret name, broker address, budget, loss
  limit, account), `ReservedConcurrentExecutions`, `Role`, `Timeout` or `Runtime`,
  is blocked.
- The intraday worker's new published version: an added `AWS::Lambda::Version`, the
  old one removed (the stack retains it), and its `AWS::Lambda::EventInvokeConfig`
  replaced only because its `Qualifier` (the version number) changed.
- Changes to stack outputs.

Blocked, among everything else: any kill switch parameter, the Alpaca keys secret,
any schedule (the daily stack's are enabled, the intraday ones disabled), any IAM
policy or role change, any added, removed or replaced resource not listed above,
an empty or unreadable diff, and a diff for a different or missing stack.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
RESOURCE_LINE = re.compile(
    r"^\[(?P<op>[+~-])\] (?P<type>AWS::[A-Za-z0-9]+::[A-Za-z0-9]+) (?P<path>\S+) (?P<logical>\S+)(?: (?P<flag>.+))?$")
# First-level property under a resource, e.g. " ├─ [~] Code" or " └─ [~] Qualifier (requires replacement)".
TOP_PROPERTY = re.compile(r"^ [├└]─ \[(?P<op>[+~-])\] (?P<name>[A-Za-z0-9]+)(?P<rest>.*)$")
DEEPER = re.compile(r"^ +\S")  # nested property lines and their values are indented
OUTPUT_LINE = re.compile(r"^\[[+~-]\] Output \S+")
NO_DIFF = "There were no differences"
KNOWN_SECTIONS = {
    "Resources", "Outputs", "Parameters", "Conditions", "Mappings", "Other Changes",
    "IAM Statement Changes", "IAM Policy Changes", "Security Group Changes",
}
# Sections where every change needs a person to look at it.
REVIEW_SECTIONS = KNOWN_SECTIONS - {"Resources", "Outputs"}
# Top-level lines that cdk (and the Python bundling step) print around the diff.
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
LAMBDA_CODE_ONLY = {"Code", "Metadata"}
REPLACE_FLAG = re.compile(r"\b(replace|may replace|requires replacement|may be replaced)\b", re.IGNORECASE)


def _clean(text: str) -> list[str]:
    return [ANSI.sub("", line).rstrip() for line in text.splitlines()]


def _resources(lines: list[str]) -> list[dict]:
    """Group the Resources section into entries with their first-level properties."""
    out: list[dict] = []
    for line in lines:
        m = RESOURCE_LINE.match(line)
        if m:
            out.append({**m.groupdict(), "line": line, "props": [], "unparsed": []})
            continue
        if not out:
            out.append({"type": None, "line": line})
            continue
        p = TOP_PROPERTY.match(line)
        if p:
            out[-1]["props"].append((p["op"], p["name"], p["rest"].strip()))
        elif not DEEPER.match(line):
            out[-1]["unparsed"].append(line)
    return out


def _check_resource(stack: str, r: dict) -> list[str]:
    rtype, op, line = r["type"], r["op"], r["line"]
    flag = r.get("flag") or ""
    names = {name for _, name, _ in r["props"]}
    if r["unparsed"]:
        return [f"{stack}: unrecognised diff line under {line}: {r['unparsed'][0]}"]
    if rtype in PROTECTED_TYPES:
        return [f"{stack}: changes {PROTECTED_TYPES[rtype]}: {line}"]
    if rtype == "AWS::Lambda::Version" and op in "+-":
        return []  # new published version; the stack retains the old one
    if rtype == "AWS::Lambda::Function" and op == "~":
        if REPLACE_FLAG.search(flag) or any(REPLACE_FLAG.search(rest) for _, _, rest in r["props"]):
            return [f"{stack}: replaces a Lambda function: {line}"]
        if not names:
            return [f"{stack}: Lambda change with no properties shown: {line}"]
        extra = sorted(names - LAMBDA_CODE_ONLY)
        if extra:
            return [f"{stack}: changes Lambda settings {', '.join(extra)}, not just its code: {line}"]
        return []
    if rtype == "AWS::Lambda::EventInvokeConfig" and op == "~":
        if names == {"Qualifier"}:
            return []  # follows the new version number
        return [f"{stack}: changes the Lambda retry or failure settings: {line}"]
    verb = {"+": "adds", "-": "removes", "~": "changes"}[op]
    return [f"{stack}: {verb} a resource that isn't on the allowlist: {line}"]


def problems(stack: str, diff: str) -> list[str]:
    lines = _clean(diff)
    if not any(line.strip() for line in lines):
        return [f"{stack}: the diff is empty, so it can't be checked"]
    if any(re.search(r"does not exist|doesn't exist|no stack named", line, re.IGNORECASE) for line in lines):
        return [f"{stack}: the stack isn't deployed here yet; deploy it by hand the first time"]
    headers = [i for i, line in enumerate(lines) if line.startswith("Stack ")]
    if len(headers) != 1 or lines[headers[0]] != f"Stack {stack}":
        return [f"{stack}: the diff isn't cdk diff output for this one stack"]

    sections: dict[str, list[str]] = {}
    current: str | None = None
    found: list[str] = []
    saw_no_diff = False
    # Lines before the "Stack" header are build output (bundling, pip, construct
    # warnings); cdk lists every change after the header.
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
    for line in sections.get("Outputs", []):
        if not (OUTPUT_LINE.match(line) or DEEPER.match(line)):
            found.append(f"{stack}: unrecognised line in Outputs: {line}")
    for r in _resources(sections.get("Resources", [])):
        if r["type"] is None:
            found.append(f"{stack}: unrecognised line in Resources: {r['line']}")
        else:
            found.extend(_check_resource(stack, r))
    return found


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: ci_deploy_guard.py STACK_NAME DIFF_FILE", file=sys.stderr)
        return 2
    stack, path = argv[1], Path(argv[2])
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"Automatic deploy stopped: can't read the diff file ({exc}).")
        return 1
    found = problems(stack, text)
    if found:
        print("Automatic deploy stopped. These changes need a reviewed deploy by hand:")
        for p in found:
            print(f"  - {p}")
        return 1
    print(f"{stack}: only allowlisted changes (code update, new version, outputs); safe to deploy automatically")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
