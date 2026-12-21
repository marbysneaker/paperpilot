"""AWS Lambda entry point: the weekly paper trade with no human step.

EventBridge Scheduler invokes ``handler`` every weekday at 17:15 New York time.
The handler acts only inside the weekly signal window: the latest completed
session must be the last session of its ISO week (Friday, or Thursday in a
holiday-shortened week such as the one ending Thu 2026-12-24), and the next
session's 09:30 open must not have passed. Other weekdays are quiet no-ops
that still emit a heartbeat metric.

Inside the window it refreshes SPY data, then runs the same
``paperpilot.paper.execute`` core as the CLI with the typed "yes" replaced by
automatic approval. Every other safety check is unchanged: paper URL and
paper account only, $500 pilot budget cap, deterministic client order ID and
duplicate checks, stale-data and next-open checks, revalidation before
submitting, and a kill switch (SSM parameter) checked before approval, after
revalidation and immediately before submission.

Keys come from Secrets Manager at runtime. Audit events, signals and orders
go to DynamoDB. Each signal-window run (and every failure) is emailed via SNS.

AWS clients are injected through ``Deps`` so tests run without boto3 or AWS.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from paperpilot import paper
from paperpilot.alpaca import (
    BASE_URL_VAR, KEY_ID_VAR, SECRET_VAR, AlpacaError, AlpacaPaperClient, PaperOnlyError,
    credentials_from_env,
)
from paperpilot.data import DataError, load_csv

METRIC_NAMESPACE = "PaperPilot"
PLACEHOLDER = "REPLACE_ME"
KILL_OFF_VALUE = "off"


class ConfigError(RuntimeError):
    pass


# --------------------------------------------------------------------------- adapters

class SsmKillSwitch:
    """Kill switch stored in an SSM String parameter.

    Only the exact value ``off`` lets orders through. Any other value, a
    missing parameter or a read error blocks submission (fails closed).
    """

    def __init__(self, ssm, name: str):
        self.ssm, self.name = ssm, name

    def __call__(self) -> str | None:
        try:
            value = self.ssm.get_parameter(Name=self.name)["Parameter"]["Value"]
        except Exception as exc:  # noqa: BLE001 - any failure must block
            return f"kill switch {self.name} unreadable ({type(exc).__name__}); failing closed"
        if value.strip().lower() == KILL_OFF_VALUE:
            return None
        return f"kill switch {self.name} is {value.strip()!r} (set it to 'off' to allow orders)"


def _clean(value: Any) -> Any:
    """Make a value DynamoDB-safe (floats -> Decimal, dates -> str)."""
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items() if v is not None}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value


class DynamoLog:
    """Audit log in DynamoDB (pk/sk table). Items are only ever put, never updated.

    - ``AUDIT#<run date>`` / ``<ts>#<seq>#<event>``: every event of every run
    - ``SIGNAL`` / ``<signal date>``: each weekly signal
    - ``ORDER`` / ``<client order id>``: each submitted order
    """

    def __init__(self, table, run_id: str, clock: Callable[[], datetime]):
        self.table, self.run_id, self.clock = table, run_id, clock
        self.seq = 0
        self.events: list[dict] = []

    def write(self, event: str, **data) -> None:
        self.seq += 1
        ts = self.clock().astimezone(timezone.utc).isoformat(timespec="seconds")
        record = {"event": event, "ts": ts, "run_id": self.run_id, **_clean(data)}
        self.events.append(record)
        self.table.put_item(Item={"pk": f"AUDIT#{ts[:10]}", "sk": f"{ts}#{self.seq:03d}#{event}", **record})
        if event == "signal":
            self.table.put_item(Item={"pk": "SIGNAL", "sk": str(data["signal_date"]), **record})
        elif event == "order_submitted":
            self.table.put_item(Item={"pk": "ORDER", "sk": data["client_order_id"], **record})


def read_credentials(secrets, secret_id: str, base_url: str | None):
    """Alpaca paper keys from Secrets Manager; the base URL must be the paper one."""
    raw = secrets.get_secret_value(SecretId=secret_id)["SecretString"]
    try:
        values = json.loads(raw)
    except json.JSONDecodeError:
        raise ConfigError(f"secret {secret_id} is not JSON") from None
    key, secret = values.get(KEY_ID_VAR, ""), values.get(SECRET_VAR, "")
    if not key or not secret or PLACEHOLDER in (key, secret):
        raise ConfigError(f"secret {secret_id} still has placeholder keys; put your Alpaca PAPER keys in it")
    env = {KEY_ID_VAR: key, SECRET_VAR: secret}
    if base_url is not None:
        env[BASE_URL_VAR] = base_url
    return credentials_from_env(env, dotenv_path="/nonexistent/.env")


# --------------------------------------------------------------------------- window

def in_signal_window(now: datetime, extra_closures=()) -> tuple[bool, date, date]:
    """(inside the window?, latest completed session, the session after it)."""
    last = paper.latest_completed_session(now, extra_closures)
    nxt = paper._next_session(last, extra_closures)
    week_end = nxt.isocalendar()[:2] != last.isocalendar()[:2]
    try:
        paper.check_before_open(nxt, now)
        before_open = True
    except paper.StaleDataError:
        before_open = False
    return week_end and before_open, last, nxt


def require_real_new_york_tz() -> None:
    """Refuse to run on the fixed-offset fallback: it is wrong during daylight time."""
    if type(paper.NEW_YORK).__name__ != "ZoneInfo":
        raise ConfigError("America/New_York time zone data unavailable (tzdata missing from the package)")


# --------------------------------------------------------------------------- handler

@dataclass
class Deps:
    ssm: Any
    secrets: Any
    table: Any
    sns: Any
    cloudwatch: Any
    env: dict[str, str]
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))
    client_factory: Callable = AlpacaPaperClient
    fetch_data: Callable[[str], int] | None = None  # writes CSV to the path; returns 0 on success


def build_deps() -> Deps:  # pragma: no cover - needs boto3 + AWS
    import boto3

    return Deps(
        ssm=boto3.client("ssm"),
        secrets=boto3.client("secretsmanager"),
        table=boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"]),
        sns=boto3.client("sns"),
        cloudwatch=boto3.client("cloudwatch"),
        env=dict(os.environ),
    )


def _metric(deps: Deps, name: str) -> None:
    deps.cloudwatch.put_metric_data(
        Namespace=METRIC_NAMESPACE, MetricData=[{"MetricName": name, "Value": 1.0, "Unit": "Count"}]
    )


def _notify(deps: Deps, subject: str, lines: list[str]) -> None:
    deps.sns.publish(TopicArn=deps.env["TOPIC_ARN"], Subject=subject[:100], Message="\n".join(lines))


def run_weekly(deps: Deps) -> dict:
    env = deps.env
    now = deps.clock()
    run_id = uuid.uuid4().hex[:12]
    log = DynamoLog(deps.table, run_id, deps.clock)
    lines: list[str] = []
    say = lines.append

    require_real_new_york_tz()
    inside, last, nxt = in_signal_window(now)
    if not inside:
        _metric(deps, "RunCompleted")
        return {"status": "not_signal_window", "latest_session": str(last), "next_session": str(nxt)}

    log.write("start", mode="scheduled", base_url=env.get(BASE_URL_VAR))
    try:
        budget = paper.positive_budget(env.get("BUDGET", str(paper.DEFAULT_BUDGET)))
        creds = read_credentials(deps.secrets, env["SECRET_ID"], env.get(BASE_URL_VAR))
    except (ConfigError, PaperOnlyError, AlpacaError, argparse.ArgumentTypeError) as exc:
        log.write("refused_config", reason=str(exc))
        say(f"error: {exc}")
        outcome = paper.Outcome(paper.EXIT_CONFIG, "config", str(exc))
    else:
        csv_path = str(Path(tempfile.gettempdir()) / "spy_daily.csv")
        fetch = deps.fetch_data or paper._refresh_data
        data = None
        if fetch(csv_path) != 0:
            log.write("stale", reason="data refresh failed")
            say("not trading: data refresh failed")
            outcome = paper.Outcome(paper.EXIT_STALE, "stale", "data refresh failed")
        else:
            try:
                data = load_csv(csv_path)
            except (OSError, DataError) as exc:
                log.write("stale", reason=str(exc))
                say(f"not trading: {exc}")
                outcome = paper.Outcome(paper.EXIT_STALE, "stale", str(exc))
        if data is not None:
            kill = SsmKillSwitch(deps.ssm, env["KILL_SWITCH_PARAM"])
            outcome = paper.execute(
                data, creds=creds, client_factory=deps.client_factory, clock=deps.clock, log=log,
                kill_switch=kill, approve=lambda order, round_no: True, say=say, budget=budget,
                approval_mode="auto",
            )

    ok = outcome.status in {"submitted", "no_order"}
    _metric(deps, "RunCompleted")
    _metric(deps, "SignalRunCompleted")
    if not ok:
        _metric(deps, "RunProblem")
    sig = outcome.signal
    subject = f"PaperPilot {outcome.status.replace('_', ' ')}" + (f" for week ending {sig.signal_date}" if sig else "")
    _notify(deps, subject, [
        f"Run {run_id} at {now.astimezone(paper.NEW_YORK):%Y-%m-%d %H:%M} New York (Alpaca PAPER, automatic mode)",
        "",
        *lines,
        "",
        f"Result: {outcome.status}" + ("" if ok else "  <-- needs attention"),
    ])
    return {
        "status": outcome.status,
        "run_id": run_id,
        "signal_date": str(sig.signal_date) if sig else None,
        "target": sig.target if sig else None,
        "order": outcome.order,
        "order_id": (outcome.result or {}).get("id"),
    }


def handler(event, context, deps: Deps | None = None):  # Lambda entry point
    deps = deps or build_deps()
    try:
        return run_weekly(deps)
    except Exception as exc:
        # Unexpected failure: email it, count it, and re-raise so the Lambda
        # Errors alarm fires too. Only the exception type/message is sent.
        try:
            _metric(deps, "RunProblem")
            _notify(deps, "PaperPilot run FAILED", [f"{type(exc).__name__}: {exc}"])
        except Exception:  # noqa: BLE001 - never mask the original failure
            pass
        raise
