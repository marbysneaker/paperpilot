#!/usr/bin/env python3
"""Stop an automatic deploy when `cdk diff` shows a change that must be done by hand.

Usage: python scripts/ci_deploy_guard.py STACK_NAME DIFF_FILE

DIFF_FILE is the output of `cdk diff --no-color` for one stack. Exit 0 means the
diff is safe to deploy automatically; exit 1 prints why it isn't.

Blocked, because a redeploy could silently undo something set outside CDK or lose data:
- any change to an SSM parameter: the kill switches. CDK declares them "on", so an
  update would overwrite the value you set with `aws ssm put-parameter`.
- any change to a Secrets Manager secret: CDK declares placeholder Alpaca keys, so an
  update could put REPLACE_ME back over the real keys.
- any change to an EventBridge Scheduler schedule: CDK declares them DISABLED.
- any resource removal (for example the alert email subscription, or a table), except
  old Lambda versions, which the stacks retain on purpose.
- any replacement of an existing resource.
- a stack that doesn't exist yet: the workflow only updates stacks that were deployed
  by hand first, so wrong credentials can't create a second copy somewhere else.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

# A resource line in `cdk diff --no-color` output, e.g.
#   [~] AWS::SSM::Parameter KillSwitch KillSwitch1A2B3C4D
#   [-] AWS::SNS::Subscription Notifications/you@... NotificationsabcdEF12 destroy
RESOURCE_LINE = re.compile(r"^\[(?P<op>[+~-])\]\s+(?P<type>AWS::[A-Za-z0-9]+::[A-Za-z0-9]+)\s+(?P<rest>.*)$")

PROTECTED_TYPES = {
    "AWS::SSM::Parameter": "the kill switch parameter (a deploy would reset it to 'on' or drop your value)",
    "AWS::SecretsManager::Secret": "the Alpaca keys secret (a deploy could put placeholder keys back)",
    "AWS::Scheduler::Schedule": "a trading schedule (CDK declares schedules disabled)",
}
REMOVAL_ALLOWED = {"AWS::Lambda::Version"}  # retained on purpose; a new version replaces the old one
REPLACEMENT = re.compile(r"\b(requires replacement|may be replaced|may replace|replace)\b", re.IGNORECASE)


def problems(stack: str, diff: str) -> list[str]:
    out: list[str] = []
    if re.search(r"does not exist|doesn't exist|no stack named", diff, re.IGNORECASE):
        out.append(f"{stack}: the stack isn't deployed here yet; deploy it by hand the first time")
    for raw in diff.splitlines():
        line = raw.strip()
        m = RESOURCE_LINE.match(line)
        if not m:
            continue
        op, rtype, rest = m["op"], m["type"], m["rest"]
        if rtype in PROTECTED_TYPES:
            out.append(f"{stack}: change to {PROTECTED_TYPES[rtype]}: {line}")
        elif op == "-" and rtype not in REMOVAL_ALLOWED:
            out.append(f"{stack}: removes a resource: {line}")
        elif op == "~" and REPLACEMENT.search(rest):
            out.append(f"{stack}: replaces a resource: {line}")
    # Property lines under a modified resource carry the replacement marker too.
    for raw in diff.splitlines():
        if re.search(r"\(requires replacement\)|\(may cause replacement\)", raw):
            msg = f"{stack}: replaces a resource: {raw.strip()}"
            if msg not in out:
                out.append(msg)
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__.splitlines()[2], file=sys.stderr)
        return 2
    stack, path = argv[1], Path(argv[2])
    found = problems(stack, path.read_text(encoding="utf-8", errors="replace"))
    if found:
        print("Automatic deploy stopped. These changes need a reviewed deploy by hand:")
        for p in found:
            print(f"  - {p}")
        return 1
    print(f"{stack}: diff is safe to deploy automatically")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
