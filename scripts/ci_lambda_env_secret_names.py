#!/usr/bin/env python3
"""Print which Lambda environment variables Checkov's CKV_AWS_45 reads as secrets.

Usage: python scripts/ci_lambda_env_secret_names.py TEMPLATE.json [...]

Run with the Python that has Checkov installed. Prints variable names and the
kind of secret detected, never the values, so the CI log stays clean.
"""
from __future__ import annotations

import json
import sys

from checkov.common.util.secrets import AWS, GENERAL, get_secrets_from_string


def main(paths: list[str]) -> int:
    hits = 0
    for path in paths:
        with open(path, encoding="utf-8") as fh:
            resources = json.load(fh).get("Resources", {})
        for logical, res in resources.items():
            if res.get("Type") != "AWS::Lambda::Function":
                continue
            variables = ((res.get("Properties") or {}).get("Environment") or {}).get("Variables") or {}
            for name, value in variables.items():
                if isinstance(value, dict):
                    continue
                if get_secrets_from_string(str(value), AWS, GENERAL):
                    hits += 1
                    print(f"{path.rsplit('/', 1)[-1]}: {logical}: {name} looks like a secret "
                          f"(value length {len(str(value))})")
    if not hits:
        print("No Lambda environment variable looks like a secret.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
