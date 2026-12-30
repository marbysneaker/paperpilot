"""Lambda behind the dashboard's HTTP API: one read-only GET route.

``GET /api/dashboard`` returns one JSON document with what the bots already store:

- ``daily``: the daily SPY bot's recent runs, rebuilt from its put-only audit items
  (``AUDIT#<UTC date>``): signal, plan, and how each run ended.
- ``intraday``: each recent session's ``INTRA#<date>`` / ``STATE`` item (scan result,
  pick, opening range, fills, exit, outcome) and the P&L before fees it implies.
  ``pick_type`` says whether the pick met the strict rules (``"strict"``) or was the
  looser ``"fallback"`` pick; it is null when the item doesn't record one (no pick, or a
  session saved before the worker recorded it), never guessed.
- ``kill_switches``: both SSM switches, read live.
- ``alarms``: every CloudWatch alarm whose name starts with ``PaperPilot``.

Each section carries ``status``: ``ok`` or ``unavailable``. An unavailable section is never
shown as zero or "nothing happened"; its ``error`` holds only the error's type, so AWS
messages (which can name account IDs or ARNs) never reach the page.

This module only calls ``get_item``, ``query``, ``get_parameter`` and ``describe_alarms``.
The deployed role allows nothing else and explicitly denies writes (see
``infra/lib/dashboard-stack.ts``). It never reads the Alpaca secret, so it has no way to
reach the broker. Environment:

- ``DAILY_TABLE``, ``INTRADAY_TABLE``: the two bot tables (names, read-only)
- ``DAILY_KILL_SWITCH_PARAM``, ``INTRADAY_KILL_SWITCH_PARAM``
- ``ALARM_PREFIX`` (default ``PaperPilot``), ``SESSIONS`` (default 10, max 30)
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable
from zoneinfo import ZoneInfo

from paperpilot.exchange_calendar import is_session

NEW_YORK = ZoneInfo("America/New_York")
ROUTE = "/api/dashboard"
DEFAULT_SESSIONS = 10
PICK_TYPES = ("strict", "fallback")  # paperpilot.intraday.strategy.PICK_STRICT / PICK_FALLBACK
MAX_SESSIONS = 30

# How a daily run ended, strongest evidence first (event names from paperpilot.paper / aws_lambda).
_DAILY_RESULTS = [
    ("kill_switch_unreadable", "kill_switch_unreadable"),
    ("order_submitted", "submitted"),
    ("order_error", "order_error"),
    ("blocked", "blocked"),
    ("stale", "stale"),
    ("refused_config", "refused"),
    ("refused", "refused"),
]


@dataclass
class Deps:
    daily_table: Any
    intraday_table: Any
    ssm: Any
    cloudwatch: Any
    env: dict[str, str]
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))


def build_deps() -> Deps:  # pragma: no cover - needs boto3 + AWS
    import boto3

    dynamo = boto3.resource("dynamodb")
    return Deps(
        daily_table=dynamo.Table(os.environ["DAILY_TABLE"]),
        intraday_table=dynamo.Table(os.environ["INTRADAY_TABLE"]),
        ssm=boto3.client("ssm"),
        cloudwatch=boto3.client("cloudwatch"),
        env=dict(os.environ),
    )


# --------------------------------------------------------------------------- helpers

def _plain(value: Any) -> Any:
    """DynamoDB values -> JSON-safe values (Decimal -> int/float, sets -> lists)."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(v) for v in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _section(fn: Callable[[], dict]) -> dict:
    """Run one section; a failure marks it unavailable (type name only, never the message)."""
    try:
        return {"status": "ok", **fn()}
    except Exception as exc:  # noqa: BLE001 - one broken source must not hide the others
        return {"status": "unavailable", "error": type(exc).__name__}


def recent_sessions(today: date, n: int) -> list[date]:
    """The last ``n`` NYSE sessions up to and including ``today``, newest first."""
    out, d = [], today
    while len(out) < n:
        if is_session(d):
            out.append(d)
        d -= timedelta(days=1)
    return out


def _query_all(table, pk: str) -> list[dict]:
    items, kwargs = [], {"KeyConditionExpression": "pk = :pk", "ExpressionAttributeValues": {":pk": pk}}
    while True:
        page = table.query(**kwargs)
        items.extend(page.get("Items", []))
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _num(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- sections

def daily_runs(deps: Deps, sessions: list[date]) -> dict:
    """Daily SPY bot runs whose audit partition falls in the window, newest first."""
    first = sessions[-1]
    today = deps.clock().astimezone(timezone.utc).date()
    runs: dict[str, dict] = {}
    d = first
    while d <= today:
        for item in _query_all(deps.daily_table, f"AUDIT#{d.isoformat()}"):
            rid = item.get("run_id")
            if rid:
                runs.setdefault(rid, []).append(_plain(item))
        d += timedelta(days=1)
    out = []
    for rid, events in runs.items():
        events.sort(key=lambda e: str(e.get("sk", "")))
        names = {e.get("event") for e in events}
        result = next((label for name, label in _DAILY_RESULTS if name in names), None)
        signal = next((e for e in events if e.get("event") == "signal"), None)
        plan = next((e for e in events if e.get("event") == "plan"), None)
        if result is None:
            result = "no_order" if plan and plan.get("action") == "none" else "unknown"
        reason = next((e.get("reason") for e in reversed(events) if e.get("reason")), None)
        out.append({
            "run_id": rid,
            "started": events[0].get("ts"),
            "result": result,
            "reason": reason,
            "signal_date": signal.get("signal_date") if signal else None,
            "spy_close": signal.get("close") if signal else None,
            "sma200": signal.get("sma") if signal else None,
            "target": ("SPY" if signal.get("hold") else "cash") if signal else None,
            "order": (plan or {}).get("order"),
        })
    out.sort(key=lambda r: str(r["started"]), reverse=True)
    return {"runs": out}


def intraday_sessions(deps: Deps, sessions: list[date]) -> dict:
    rows = []
    for day in sessions:
        item = deps.intraday_table.get_item(Key={"pk": f"INTRA#{day.isoformat()}", "sk": "STATE"}).get("Item")
        if not item:
            rows.append({"session": day.isoformat(), "recorded": False})
            continue
        state = json.loads(item["state"]) if isinstance(item.get("state"), str) else _plain(item.get("state") or {})
        qty, entry, exit_px = (_num(state.get(k)) for k in ("filled_qty", "avg_entry", "exit_price"))
        pnl = round(qty * (exit_px - entry), 2) if qty and entry and exit_px else None
        rows.append({
            "session": day.isoformat(),
            "recorded": True,
            "phase": state.get("phase"),
            "outcome": state.get("outcome"),
            "symbol": state.get("symbol"),
            "pick_type": state.get("pick_type") if state.get("pick_type") in PICK_TYPES else None,
            "or_high": state.get("or_high"),
            "or_low": state.get("or_low"),
            "rel_volume": state.get("rel_volume"),
            "gap": state.get("gap"),
            "filled_qty": qty,
            "avg_entry": entry,
            "exit_price": exit_px,
            "exit_reason": state.get("exit_reason"),
            "pnl_before_fees": pnl,
            "candidates": state.get("candidates") or [],
            "skipped": state.get("skipped") or {},
        })
    return {"sessions": rows}


def kill_switches(deps: Deps) -> dict:
    out = {}
    for key, env_name in (("daily", "DAILY_KILL_SWITCH_PARAM"), ("intraday", "INTRADAY_KILL_SWITCH_PARAM")):
        name = deps.env.get(env_name)
        if not name:
            out[key] = {"status": "unavailable", "error": "NotConfigured"}
            continue

        def read(name=name) -> dict:
            p = deps.ssm.get_parameter(Name=name)["Parameter"]
            value = str(p.get("Value", ""))
            return {"name": name, "value": value, "blocks_orders": value != "off",
                    "last_modified": _plain(p.get("LastModifiedDate"))}

        out[key] = _section(read)
    return {"switches": out}


def alarms(deps: Deps) -> dict:
    prefix = deps.env.get("ALARM_PREFIX", "PaperPilot")
    found, kwargs = [], {"AlarmNamePrefix": prefix, "AlarmTypes": ["MetricAlarm"]}
    while True:
        page = deps.cloudwatch.describe_alarms(**kwargs)
        for a in page.get("MetricAlarms", []):
            found.append({
                "name": a.get("AlarmName"),
                "description": a.get("AlarmDescription"),
                "state": a.get("StateValue"),
                "since": _plain(a.get("StateUpdatedTimestamp")),
            })
        if not page.get("NextToken"):
            break
        kwargs["NextToken"] = page["NextToken"]
    found.sort(key=lambda a: (a["state"] != "ALARM", str(a["name"])))
    return {"alarms": found, "firing": sum(a["state"] == "ALARM" for a in found)}


def dashboard(deps: Deps) -> dict:
    now = deps.clock()
    try:
        n = min(max(int(deps.env.get("SESSIONS", DEFAULT_SESSIONS)), 1), MAX_SESSIONS)
    except ValueError:
        n = DEFAULT_SESSIONS
    sessions = recent_sessions(now.astimezone(NEW_YORK).date(), n)
    return {
        "generated_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "sessions": [d.isoformat() for d in sessions],
        "daily": _section(lambda: daily_runs(deps, sessions)),
        "intraday": _section(lambda: intraday_sessions(deps, sessions)),
        "kill_switches": _section(lambda: kill_switches(deps)),
        "alarms": _section(lambda: alarms(deps)),
    }


# --------------------------------------------------------------------------- handler

def _response(code: int, body: dict) -> dict:
    return {
        "statusCode": code,
        "headers": {"content-type": "application/json", "cache-control": "no-store"},
        "body": json.dumps(body, default=str),
    }


def route(event: dict, deps_factory: Callable[[], Deps]) -> dict:
    http = (event.get("requestContext") or {}).get("http") or {}
    if http.get("method") != "GET":
        return _response(405, {"error": "read-only: GET only"})
    if (event.get("rawPath") or http.get("path")) != ROUTE:
        return _response(404, {"error": "not found"})
    # API Gateway's JWT authorizer already rejected unsigned requests; refuse anything
    # that somehow arrives without verified claims (defence in depth).
    claims = (((event.get("requestContext") or {}).get("authorizer") or {}).get("jwt") or {}).get("claims")
    if not claims:
        return _response(401, {"error": "sign-in required"})
    return _response(200, dashboard(deps_factory()))


def handler(event, context):  # pragma: no cover - thin AWS entry point
    return route(event, build_deps)
