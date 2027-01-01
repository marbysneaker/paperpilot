"""AWS Lambda entry point for the PP-5 intraday paper worker (``paperpilot-intraday-paper``).

Invoked only by the PP-6 schedules (all deployed DISABLED). See
``paperpilot.intraday.live`` for the modes and the safety rules.

Environment:
- ``APCA_API_BASE_URL`` must be Alpaca's paper URL (anything else refuses to start).
- ``SECRET_ID``: Secrets Manager JSON with ``APCA_API_KEY_ID`` / ``APCA_API_SECRET_KEY``
  (paper keys) and ``EXPECTED_ACCOUNT`` (the $500 Alpaca paper account number). Keys
  and the expected account are read from one fetch of one secret version.
- ``KILL_SWITCH_PARAM``: SSM String; only ``off`` allows new entries. Deployed ``on``.
- ``TABLE_NAME``: DynamoDB pk/sk table for state, lock and audit.
- ``TOPIC_ARN``: SNS topic for run results and failure alerts.
- ``BUDGET`` (500), ``LOSS_LIMIT`` (25), ``WATCHLIST``, ``DATA_FEED`` (iex).
- ``FALLBACK_PICK``: ``on`` takes the looser fallback pick on days the strict scan
  finds nothing (tagged ``pick_type`` "fallback"); ``off`` is strict only. Unset means
  ``PAPER_FALLBACK_DEFAULT`` (``on`` since Dec 29, 2026).

DynamoDB items (partition ``INTRA#<session date>``):
- ``STATE``: the day's state, JSON, written with an optimistic version check
  (includes ``pick_type``, "strict" or "fallback", on days with a pick)
- ``LOCK``: the session lock (owner + expiry), conditional put/delete
- ``AUDIT#<ts>#<run id>#<seq>#<event>``: every event, put-only
- partition ``INTRAORDER`` / ``<client order id>``: each submitted order, with its ``pick_type``
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from paperpilot.alpaca import AlpacaPaperClient, PaperOnlyError, ReadRetryBudget, require_paper_url
from paperpilot.aws_lambda import (
    ConfigError, SsmKillSwitch, _clean, read_worker_paper_secret, require_real_new_york_tz,
)
from paperpilot.intraday import live
from paperpilot.failure_alerts import FailureAlerts, TABLE_NAME as FAILURE_TABLE_NAME, exception_category, mode_name
from paperpilot.intraday.market_data import AlpacaDataClient

METRIC_NAMESPACE = "PaperPilotIntraday"

# The deployed paper worker takes the fallback pick unless FALLBACK_PICK says "off".
# Turned on Dec 29, 2026 by marby (owner) after Grok Bot's matched IEX backtest, where
# scanner+fallback beat strict-only in both periods at base and doubled costs. This is
# a code setting, so turning it on or off is a reviewed code change that auto-deploys.
# live.WorkerConfig itself stays strict-only by default. Paper only: build_deps refuses
# any non-paper broker URL.
PAPER_FALLBACK_DEFAULT = "on"


def _conditional_failed(exc: Exception) -> bool:
    return "ConditionalCheckFailed" in type(exc).__name__ + str(exc)


class DynamoStore:
    def __init__(self, table, clock):
        self.table, self.clock = table, clock
        self.seq = 0

    def get_state(self, day: date) -> dict | None:
        item = self.table.get_item(Key={"pk": f"INTRA#{day}", "sk": "STATE"}, ConsistentRead=True).get("Item")
        return json.loads(item["state"]) if item else None

    def put_state(self, day: date, state: dict, expected_version: int) -> None:
        item = {"pk": f"INTRA#{day}", "sk": "STATE", "version": int(state["version"]),
                "state": json.dumps(state, default=str)}
        if expected_version == 0:
            cond = {"ConditionExpression": "attribute_not_exists(pk)"}
        else:
            cond = {"ConditionExpression": "version = :v", "ExpressionAttributeValues": {":v": expected_version}}
        self.table.put_item(Item=item, **cond)

    def audit(self, day: date, run_id: str, event: str, **data) -> None:
        self.seq += 1
        ts = self.clock().astimezone(timezone.utc).isoformat(timespec="milliseconds")
        record = {"event": event, "ts": ts, "run_id": run_id, **_clean(json.loads(json.dumps(data, default=str)))}
        self.table.put_item(Item={"pk": f"INTRA#{day}", "sk": f"AUDIT#{ts}#{run_id}#{self.seq:03d}#{event}",
                                  **record}, ConditionExpression="attribute_not_exists(pk)")
        if event == "order_submitted":
            try:
                self.table.put_item(Item={"pk": "INTRAORDER", "sk": data["client_order_id"], **record},
                                    ConditionExpression="attribute_not_exists(pk)")
            except Exception as exc:  # noqa: BLE001
                if not _conditional_failed(exc):
                    raise

    def acquire_lock(self, day: date, owner: str, now: datetime, ttl: timedelta) -> bool:
        try:
            self.table.put_item(
                Item={"pk": f"INTRA#{day}", "sk": "LOCK", "owner": owner, "expires": int((now + ttl).timestamp())},
                ConditionExpression="attribute_not_exists(pk) OR expires < :now OR #o = :me",
                ExpressionAttributeNames={"#o": "owner"},
                ExpressionAttributeValues={":now": int(now.timestamp()), ":me": owner},
            )
            return True
        except Exception as exc:  # noqa: BLE001
            if _conditional_failed(exc):
                return False
            raise

    def release_lock(self, day: date, owner: str) -> None:
        try:
            self.table.delete_item(Key={"pk": f"INTRA#{day}", "sk": "LOCK"},
                                   ConditionExpression="#o = :me",
                                   ExpressionAttributeNames={"#o": "owner"},
                                   ExpressionAttributeValues={":me": owner})
        except Exception as exc:  # noqa: BLE001
            if not _conditional_failed(exc):
                raise


def config_from_env(env: dict[str, str], expected_account: str) -> live.WorkerConfig:
    def num(name: str, default: float) -> float:
        try:
            return float(env.get(name, default))
        except ValueError:
            raise ConfigError(f"{name} must be a number") from None

    kw: dict[str, Any] = {"budget": num("BUDGET", 500.0), "loss_limit": num("LOSS_LIMIT", 25.0)}
    if env.get("WATCHLIST"):
        kw["watchlist"] = tuple(s.strip().upper() for s in env["WATCHLIST"].split(",") if s.strip())
    kw["expected_account"] = expected_account
    fallback = env.get("FALLBACK_PICK", PAPER_FALLBACK_DEFAULT).strip().lower()
    if fallback not in ("on", "off"):
        raise ConfigError("FALLBACK_PICK must be 'on' or 'off'")
    kw["fallback_pick"] = fallback == "on"
    try:
        return live.WorkerConfig(**kw)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None


RETRY_RESERVE_SECONDS = 15.0


def remaining_seconds(context) -> Callable[[], float] | None:
    """Seconds the Lambda invocation has left, from its context (None without one)."""
    if context is None or not hasattr(context, "get_remaining_time_in_millis"):
        return None
    return lambda: context.get_remaining_time_in_millis() / 1000.0


def _failure_alerts(env, aws, clock=None, context=None):
    # Independent of credentials and broker config. Missing table fails closed.
    def metric(name):
        aws.get("failure_cloudwatch", aws["cloudwatch"]).put_metric_data(Namespace=METRIC_NAMESPACE,
                                          MetricData=[{"MetricName": name, "Value": 1.0, "Unit": "Count"}])
    return FailureAlerts(aws.get("failure_table"),
                         lambda subject, message: aws["failure_sns"].publish(
                             TopicArn=env["TOPIC_ARN"], Subject=subject, Message=message),
                         metric, clock, time_left=remaining_seconds(context))


def build_deps(env: dict[str, str], aws: dict[str, Any], clock=None, sleep=None, *, context=None) -> live.Deps:
    """``aws``: boto3 clients/resources ``ssm``, ``secrets``, ``table``, ``sns``, ``cloudwatch``.

    ``context``: the Lambda context. When given, Alpaca read retries never start
    unless the invocation has more than ``RETRY_RESERVE_SECONDS`` left after them.
    """
    import time as _time

    require_real_new_york_tz()
    require_paper_url(env.get("APCA_API_BASE_URL"))
    clock = clock or (lambda: datetime.now(timezone.utc))
    creds, expected_account = read_worker_paper_secret(
        aws["secrets"], env["SECRET_ID"], env.get("APCA_API_BASE_URL"))
    # One retry budget for the whole invocation, shared by the trading and market-data clients:
    # read retries add at most READ_RETRY_BUDGET seconds to this run, however many reads fail,
    # and none starts unless the invocation keeps RETRY_RESERVE_SECONDS for state writes and alerts.
    retry_budget = ReadRetryBudget(time_left=remaining_seconds(context), reserve=RETRY_RESERVE_SECONDS)
    broker = AlpacaPaperClient(creds, retry_budget=retry_budget)
    if broker.base_url != "https://paper-api.alpaca.markets":  # belt and braces
        raise PaperOnlyError("refusing: broker client is not on the paper endpoint")

    def notify(subject: str, lines: list[str]) -> None:
        aws["sns"].publish(TopicArn=env["TOPIC_ARN"], Subject=subject[:100], Message="\n".join(lines))

    def metric(name: str) -> None:
        aws["cloudwatch"].put_metric_data(Namespace=METRIC_NAMESPACE,
                                          MetricData=[{"MetricName": name, "Value": 1.0, "Unit": "Count"}])

    alerts = _failure_alerts(env, aws, clock, context)
    return live.Deps(
        broker=broker,
        data=AlpacaDataClient(creds, env.get("DATA_FEED", "iex"), retry_budget=retry_budget),
        store=DynamoStore(aws["table"], clock),
        kill_switch=SsmKillSwitch(aws["ssm"], env["KILL_SWITCH_PARAM"]),
        notify=notify, metric=metric, clock=clock, sleep=sleep or _time.sleep,
        config=config_from_env(env, expected_account),
        failure_report=lambda mode, category, critical: alerts.report("intraday", mode, category, critical=critical),
        failure_recover=lambda mode: alerts.recover("intraday", mode),
    )


def _boto() -> dict[str, Any]:  # pragma: no cover - needs boto3 + AWS
    import boto3

    aws = {"ssm": boto3.client("ssm"), "secrets": boto3.client("secretsmanager"),
           "table": boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"]),
           "sns": boto3.client("sns"), "cloudwatch": boto3.client("cloudwatch")}
    try:
        aws.update({k: v for k, v in _failure_clients().items() if k != "cloudwatch"})
    except Exception:
        # Added notification-only client setup is not a trading prerequisite.
        pass
    return aws


def _failure_clients():
    import boto3
    from botocore.config import Config

    one_shot = Config(retries={"total_max_attempts": 1}, connect_timeout=1, read_timeout=1)
    cw = boto3.client("cloudwatch", config=one_shot)
    return {"failure_table": boto3.resource("dynamodb", config=one_shot).Table(FAILURE_TABLE_NAME),
            "failure_sns": boto3.client("sns", config=one_shot),
            "failure_cloudwatch": cw, "cloudwatch": cw}


def handler(event, context, deps: live.Deps | None = None, aws: dict | None = None):
    env = dict(os.environ)
    try:
        aws = aws or (None if deps else _boto())
        deps = deps or build_deps(env, aws, context=context)
        result = live.handle(event, deps)
        print(json.dumps(result, default=str))
        return result
    except Exception as exc:
        # Preserve the original exception and independent error alarm, even if
        # notification or metric services fail. No raw exception in new alerts.
        mode = mode_name(event.get("mode") if isinstance(event, dict) else None)
        try:
            if aws:
                aws["cloudwatch"].put_metric_data(Namespace=METRIC_NAMESPACE, MetricData=[
                    {"MetricName": "WorkerProblem", "Value": 1.0, "Unit": "Count"}])
            elif deps:
                deps.metric("WorkerProblem")
        except Exception:
            pass
        try:
            if aws:
                _failure_alerts(env, aws, context=context).report(
                    "intraday", mode, exception_category(exc), critical=mode in {"exit", "flat_check"})
            elif deps and deps.failure_report is not None:
                deps.failure_report(mode, exception_category(exc), mode in {"exit", "flat_check"})
            elif deps:
                deps.notify("PaperPilot intraday worker FAILED", [f"{type(exc).__name__}: {exc}"])
            else:
                _failure_alerts(env, _failure_clients(), context=context).report(
                    "intraday", mode, exception_category(exc), critical=mode in {"exit", "flat_check"})
        except Exception:
            print(json.dumps({"event": "FailureAlertBudgetUnavailable", "worker": "intraday",
                              "operation": mode, "category": exception_category(exc)}))
        raise
