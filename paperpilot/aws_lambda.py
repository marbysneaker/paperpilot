"""AWS Lambda entry point: the scheduled paper trade with no human step.

The ``CADENCE`` environment variable picks the signal cadence: ``daily`` (the
default) or ``weekly``. The handler acts only inside the signal window: the
next session's 09:30 New York open after the latest completed session must
not have passed, and for ``weekly`` that session must also be the last of its
ISO week. A session counts as completed from 16:15 New York, which is after
both the regular 16:00 close and the 13:00 early closes.

Scheduled invocations (see infra/):
- ``{"mode": "trade"}`` weekdays 17:15 New York, after every session's close.
  On an exchange holiday (e.g. Thanksgiving) the latest completed session is
  the day before, whose run is already done, so the run is a quiet no-op.
- ``{"mode": "trade"}`` every day 07:15 New York: a retry before the next
  open. Like any run it skips if the signal run is already done (a DAYDONE
  record for daily, WEEKDONE for weekly), so a success is never repeated.
- ``{"mode": "check"}`` weekdays 08:00 New York: if the latest signal targets
  today's open (New York date), that open hasn't passed and no done record
  exists, it emits
  ``SignalRunMissing`` and emails an alert (no trading).

Inside the window a trade run refreshes SPY data from Yahoo only (no silent
fallback to another source), then runs the same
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
import re
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from paperpilot import paper
from paperpilot.failure_alerts import FailureAlerts, TABLE_NAME as FAILURE_TABLE_NAME, exception_category
from paperpilot.alpaca import (
    BASE_URL_VAR, KEY_ID_VAR, SECRET_VAR, AlpacaError, AlpacaPaperClient, PaperOnlyError,
    credentials_from_env,
)
from paperpilot.data import DataError, load_csv

METRIC_NAMESPACE = "PaperPilot"
DATA_SOURCE = "yahoo"  # the only source the automatic run trusts (same as the backtest)
# Outcomes that count as "this signal's run is done" (no retry needed).
# "blocked" means a kill switch value of something other than "off" was actually
# read; an unreadable kill switch becomes "kill_switch_unreadable" (not done).
DONE_STATUSES = {"submitted", "no_order", "blocked"}
PLACEHOLDER = "REPLACE_ME"
KILL_OFF_VALUE = "off"
# JSON key in paperpilot/alpaca-paper for the Alpaca paper account number (PA...).
# The daily bot and the intraday worker both require it, from the same secret fetch as the keys.
EXPECTED_ACCOUNT_VAR = "EXPECTED_ACCOUNT"
PAPER_ACCOUNT_RE = re.compile(r"PA[A-Z0-9]+")
# Done-record partition key per cadence.
DONE_PK = {"daily": "DAYDONE", "weekly": "WEEKDONE"}


class ConfigError(RuntimeError):
    pass


# --------------------------------------------------------------------------- adapters

class SsmKillSwitch:
    """Kill switch stored in an SSM String parameter.

    Only the exact value ``off`` lets orders through. Any other value, a
    missing parameter or a read error blocks submission (fails closed).
    ``last_read_failed`` tells a deliberate stop (a value was read) apart from
    a failed read, which is a problem to alert on and retry later.
    """

    def __init__(self, ssm, name: str):
        self.ssm, self.name = ssm, name
        self.last_read_failed = False

    def __call__(self) -> str | None:
        try:
            value = self.ssm.get_parameter(Name=self.name)["Parameter"]["Value"]
        except Exception as exc:  # noqa: BLE001 - any failure must block
            self.last_read_failed = True
            return f"kill switch {self.name} unreadable ({type(exc).__name__}); failing closed"
        self.last_read_failed = False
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

    - ``AUDIT#<run date>`` / ``<ts>#<run id>#<seq>#<event>``: every event of every run
    - ``SIGNAL`` / ``<signal date>#<run id>``: each signal, per run
    - ``ORDER`` / ``<client order id>``: each submitted order
    - ``DAYDONE`` (daily) or ``WEEKDONE`` (weekly) / ``<signal date>``: the
      signal's run finished (see DONE_STATUSES)

    The run ID is in every key, and puts are conditional on the key being new,
    so concurrent runs can never overwrite each other's records.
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
        self._put(f"AUDIT#{ts[:10]}", f"{ts}#{self.run_id}#{self.seq:03d}#{event}", record)
        if event == "signal":
            self._put("SIGNAL", f"{data['signal_date']}#{self.run_id}", record)
        elif event == "order_submitted":
            self._put("ORDER", data["client_order_id"], record)

    def _put(self, pk: str, sk: str, record: dict) -> None:
        self.table.put_item(Item={"pk": pk, "sk": sk, **record},
                            ConditionExpression="attribute_not_exists(pk)")

    def mark_done(self, signal_date: date, status: str, cadence: str = "daily") -> None:
        try:
            self._put(DONE_PK[cadence], str(signal_date), {"status": status, "run_id": self.run_id,
                                                     "ts": self.clock().astimezone(timezone.utc).isoformat()})
        except Exception as exc:  # noqa: BLE001
            if "ConditionalCheckFailed" not in type(exc).__name__ + str(exc):
                raise  # an earlier run already marked it: fine


def signal_done(table, signal_date: date, cadence: str = "daily") -> dict | None:
    """The done record for this signal date, under either cadence.

    The rule and the order ID are the same for both cadences, so a signal date
    finished under one cadence is finished under the other. This matters at a
    cutover: a weekly run that ended ``blocked`` (kill switch) or ``no_order``
    wrote WEEKDONE and placed no order at the broker, so without this a daily
    run before the same next open would re-decide it and could place the order
    the kill switch stopped.
    """
    for pk in [DONE_PK[cadence]] + [v for k, v in DONE_PK.items() if k != cadence]:
        item = table.get_item(Key={"pk": pk, "sk": str(signal_date)}).get("Item")
        if item is not None:
            return item
    return None


def lambda_cadence(env: dict[str, str]) -> str:
    cadence = env.get("CADENCE", paper.DEFAULT_CADENCE).strip().lower()
    if cadence not in DONE_PK:
        raise ConfigError(f"CADENCE must be daily or weekly, not {cadence!r}")
    return cadence


def load_secret_values(secrets, secret_id: str) -> dict:
    """One Secrets Manager fetch. Never include the payload or values in errors."""
    raw = secrets.get_secret_value(SecretId=secret_id)["SecretString"]
    try:
        values = json.loads(raw)
    except json.JSONDecodeError:
        raise ConfigError(f"secret {secret_id} is not JSON") from None
    if not isinstance(values, dict):
        raise ConfigError(f"secret {secret_id} is not a JSON object")
    return values


def credentials_from_secret_values(values: dict, secret_id: str, base_url: str | None):
    """Alpaca paper keys from an already-fetched secret object."""
    key, secret = values.get(KEY_ID_VAR, ""), values.get(SECRET_VAR, "")
    if not isinstance(key, str) or not isinstance(secret, str) or not key or not secret or PLACEHOLDER in (key, secret):
        raise ConfigError(f"secret {secret_id} still has placeholder keys; put your Alpaca PAPER keys in it")
    env = {KEY_ID_VAR: key, SECRET_VAR: secret}
    if base_url is not None:
        env[BASE_URL_VAR] = base_url
    return credentials_from_env(env, dotenv_path="/nonexistent/.env")


def expected_account_from_secret_values(values: dict, secret_id: str) -> str:
    """Paper account number from the same secret object as the keys. Fail closed."""
    if EXPECTED_ACCOUNT_VAR not in values:
        raise ConfigError(f"secret {secret_id} is missing {EXPECTED_ACCOUNT_VAR}")
    account = values.get(EXPECTED_ACCOUNT_VAR)
    if not isinstance(account, str) or not account:
        raise ConfigError(f"secret {secret_id} has an empty or invalid {EXPECTED_ACCOUNT_VAR}")
    if not PAPER_ACCOUNT_RE.fullmatch(account):
        raise ConfigError(
            f"secret {secret_id} {EXPECTED_ACCOUNT_VAR} is not an Alpaca paper account number (PA...)"
        )
    return account


def read_paper_secret(secrets, secret_id: str, base_url: str | None):
    """Keys and expected paper account from one secret version / one fetch."""
    values = load_secret_values(secrets, secret_id)
    creds = credentials_from_secret_values(values, secret_id, base_url)
    account = expected_account_from_secret_values(values, secret_id)
    return creds, account


def read_credentials(secrets, secret_id: str, base_url: str | None):
    """Alpaca paper keys from Secrets Manager; the base URL must be the paper one.

    Also requires EXPECTED_ACCOUNT in the same secret object. Callers that trade
    must still check that Alpaca reports that account number.
    """
    creds, _account = read_paper_secret(secrets, secret_id, base_url)
    return creds


# Worker and daily bot share this one-fetch reader.
read_worker_paper_secret = read_paper_secret


# --------------------------------------------------------------------------- window

def in_signal_window(now: datetime, extra_closures=(), cadence: str = "daily") -> tuple[bool, date, date]:
    """(inside the window?, latest completed session, the session after it)."""
    last = paper.latest_completed_session(now, extra_closures)
    nxt = paper._next_session(last, extra_closures)
    is_signal_session = cadence == "daily" or nxt.isocalendar()[:2] != last.isocalendar()[:2]
    try:
        paper.check_before_open(nxt, now)
        before_open = True
    except paper.StaleDataError:
        before_open = False
    return is_signal_session and before_open, last, nxt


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
    failure_alerts: FailureAlerts | None = None  # injected only; production always supplies it


def _build_failure_alerts(env, clock=None, context=None):
    time_left = (lambda: context.get_remaining_time_in_millis() / 1000.0) if (
        context is not None and hasattr(context, "get_remaining_time_in_millis")) else None
    try:
        import boto3
        from botocore.config import Config
        one_shot = Config(retries={"total_max_attempts": 1}, connect_timeout=1, read_timeout=1)
        sns = boto3.client("sns", config=one_shot)
        table = boto3.resource("dynamodb", config=one_shot).Table(FAILURE_TABLE_NAME)
        cw = boto3.client("cloudwatch", config=one_shot)
        return FailureAlerts(table, lambda subject, message: sns.publish(
            TopicArn=env["TOPIC_ARN"], Subject=subject, Message=message),
            lambda name: cw.put_metric_data(Namespace=METRIC_NAMESPACE,
                MetricData=[{"MetricName": name, "Value": 1.0, "Unit": "Count"}]), clock, time_left=time_left)
    except Exception:
        # Added notification-only services must never stop trading or exits.
        return FailureAlerts(None, lambda *_: None, lambda *_: None, clock, time_left=time_left)


def build_deps(context=None) -> Deps:  # pragma: no cover - needs boto3 + AWS
    import boto3

    deps = Deps(
        ssm=boto3.client("ssm"),
        secrets=boto3.client("secretsmanager"),
        table=boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"]),
        sns=boto3.client("sns"),
        cloudwatch=boto3.client("cloudwatch"),
        env=dict(os.environ),
    )
    deps.failure_alerts = _build_failure_alerts(deps.env, deps.clock, context)
    return deps


def _metric(deps: Deps, name: str) -> None:
    deps.cloudwatch.put_metric_data(
        Namespace=METRIC_NAMESPACE, MetricData=[{"MetricName": name, "Value": 1.0, "Unit": "Count"}]
    )


def _notify(deps: Deps, subject: str, lines: list[str]) -> None:
    deps.sns.publish(TopicArn=deps.env["TOPIC_ARN"], Subject=subject[:100], Message="\n".join(lines))


def _failure(deps: Deps, mode: str, category: str, subject: str, lines: list[str], *, critical=False):
    if deps.failure_alerts is not None:
        deps.failure_alerts.report("daily", mode, category, critical=critical)
    else:  # explicit injected legacy test deps, never the production builder
        _notify(deps, subject, lines)


def _recover(deps: Deps, mode: str):
    if deps.failure_alerts is not None:
        deps.failure_alerts.recover("daily", mode)


def run_signal(deps: Deps) -> dict:
    env = deps.env
    now = deps.clock()
    cadence = lambda_cadence(env)
    run_id = uuid.uuid4().hex[:12]
    log = DynamoLog(deps.table, run_id, deps.clock)
    lines: list[str] = []
    say = lines.append
    kill: SsmKillSwitch | None = None

    require_real_new_york_tz()
    inside, last, nxt = in_signal_window(now, cadence=cadence)
    if not inside:
        _metric(deps, "RunCompleted")
        return {"status": "not_signal_window", "latest_session": str(last), "next_session": str(nxt)}
    if (done := signal_done(deps.table, last, cadence)) is not None:
        # A retry (pre-open, holiday, or async retry) after this signal's run already finished.
        _metric(deps, "RunCompleted")
        return {"status": "already_done", "signal_date": str(last), "previous": done.get("status")}

    log.write("start", mode="scheduled", cadence=cadence, base_url=env.get(BASE_URL_VAR))
    expected_account = None
    config_category = None
    try:
        budget = paper.positive_budget(env.get("BUDGET", str(paper.DEFAULT_BUDGET)))
        creds, expected_account = read_paper_secret(deps.secrets, env["SECRET_ID"], env.get(BASE_URL_VAR))
    except (ConfigError, PaperOnlyError, AlpacaError, argparse.ArgumentTypeError) as exc:
        config_category = exception_category(exc) if isinstance(exc, (ConfigError, PaperOnlyError, AlpacaError)) else "config"
        log.write("refused_config", reason=str(exc))
        say(f"error: {exc}")
        outcome = paper.Outcome(paper.EXIT_CONFIG, "config", str(exc))
    else:
        csv_path = str(Path(tempfile.gettempdir()) / "spy_daily.csv")
        fetch = deps.fetch_data or (lambda path: paper._refresh_data(path, source=DATA_SOURCE))
        data = None
        if fetch(csv_path) != 0:
            log.write("stale", reason="data refresh failed")
            say("not trading: data refresh failed")
            outcome = paper.Outcome(paper.EXIT_STALE, "stale", "data refresh failed")
        else:
            try:
                data = load_csv(csv_path)
                if not (data.has_dividend_column and any("yahoo" in c.lower() for c in data.comments)):
                    raise DataError("downloaded data is not from Yahoo (the only source the automatic run uses)")
            except (OSError, DataError) as exc:
                data = None
                log.write("stale", reason=str(exc))
                say(f"not trading: {exc}")
                outcome = paper.Outcome(paper.EXIT_STALE, "stale", str(exc))
        if data is not None:
            kill = SsmKillSwitch(deps.ssm, env["KILL_SWITCH_PARAM"])
            outcome = paper.execute(
                data, creds=creds, client_factory=deps.client_factory, clock=deps.clock, log=log,
                kill_switch=kill, approve=lambda order, round_no: True, say=say, budget=budget,
                approval_mode="auto", cadence=cadence, expected_account=expected_account,
            )

    if outcome.status == "blocked" and kill is not None and kill.last_read_failed:
        # Failed closed on an unreadable kill switch: alert, and let a later
        # retry proceed if a fresh read (and every other check) passes.
        log.write("kill_switch_unreadable", reason=outcome.message)
        outcome.status = "kill_switch_unreadable"
    ok = outcome.status in {"submitted", "no_order"}
    if outcome.status in DONE_STATUSES:
        log.mark_done(last, outcome.status, cadence)
    _metric(deps, "RunCompleted")
    _metric(deps, "SignalRunCompleted")
    if not ok:
        _metric(deps, "RunProblem")
    sig = outcome.signal
    subject = (f"PaperPilot {outcome.status.replace('_', ' ')}"
               + (f" for {cadence} signal {sig.signal_date}" if sig else ""))
    notification_lines = [
        f"Run {run_id} at {now.astimezone(paper.NEW_YORK):%Y-%m-%d %H:%M} New York "
        f"(Alpaca PAPER, automatic mode, {cadence} signal)",
        "",
        *lines,
        "",
        f"Result: {outcome.status}" + ("" if ok else "  <-- needs attention"),
    ]
    if ok:
        _recover(deps, "trade")
        _notify(deps, subject, notification_lines)
    else:
        category = config_category or outcome.status
        _failure(deps, "trade", category, subject, notification_lines,
                 critical=outcome.status in {"refused", "kill_switch_unreadable"})
    return {
        "status": outcome.status,
        "run_id": run_id,
        "signal_date": str(sig.signal_date) if sig else None,
        "target": sig.target if sig else None,
        "order": outcome.order,
        "order_id": (outcome.result or {}).get("id"),
    }


def check_signal(deps: Deps) -> dict:
    """Pre-open check: alert if the latest signal's run has not finished."""
    require_real_new_york_tz()
    cadence = lambda_cadence(deps.env)
    now = deps.clock()
    inside, last, nxt = in_signal_window(now, cadence=cadence)
    if not inside:
        return {"status": "not_signal_window", "latest_session": str(last), "next_session": str(nxt)}
    if nxt != now.astimezone(paper.NEW_YORK).date():
        # The targeted open is on a later day (e.g. the check runs on Thanksgiving
        # or Christmas): the 07:15 retry on the targeted day can still act, and that
        # day's check decides whether to alert. Alerting now would be early.
        return {"status": "not_due", "signal_date": str(last), "next_session": str(nxt)}
    if signal_done(deps.table, last, cadence) is not None:
        _recover(deps, "check")
        return {"status": "ok", "signal_date": str(last)}
    _metric(deps, "SignalRunMissing")
    _failure(deps, "check", "missed_signal", f"PaperPilot MISSED {cadence} run for signal {last}", [
        f"No completed signal run is recorded for the session of {last}.",
        f"The order it would place targets the {nxt} 09:30 New York open.",
        "Check the earlier emails and the function's logs. To run it now, invoke the",
        "function with no payload before that open (reruns cannot duplicate an order).",
    ], critical=True)
    return {"status": "missing", "signal_date": str(last), "next_session": str(nxt)}


def handler(event, context, deps: Deps | None = None):  # Lambda entry point
    mode = (event or {}).get("mode", "trade") if isinstance(event, dict) else "trade"
    try:
        deps = deps or build_deps(context)
        if mode == "check":
            return check_signal(deps)
        if mode != "trade":
            raise ConfigError(f"unknown mode {mode!r}")
        return run_signal(deps)
    except Exception as exc:
        # Unexpected failure: email it, count it, and re-raise so the Lambda
        # Errors alarm fires too. New failure emails use controlled categories.
        try:
            _metric(deps, "RunProblem")
        except Exception:  # noqa: BLE001 - never mask the original failure
            pass
        try:
            if deps is None:
                _build_failure_alerts(dict(os.environ), context=context).report(
                    "daily", mode, exception_category(exc), critical=mode == "check")
            else:
                _failure(deps, mode, exception_category(exc), "PaperPilot run FAILED", [f"{type(exc).__name__}: {exc}"], critical=mode == "check")
        except Exception:  # noqa: BLE001 - never mask the original failure
            pass
        raise


# Earlier names, kept for compatibility.
run_weekly = run_signal
check_weekly = check_signal
