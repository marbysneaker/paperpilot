"""Shared, durable failure-notification budget for the two PAPER workers.

Only failure email attempts are limited. Existing trading/audit paths and
independent CloudWatch alarms remain authoritative. One row per New York
calendar date (including sessions, weekends and holidays), TTL 14 days.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

TABLE_NAME = "paperpilot-failure-alert-budget"
ROUTINE_LIMIT = 5
CRITICAL_LIMIT = 4
TOTAL_LIMIT = 10
REMINDER_SECONDS = 3600
TTL_SECONDS = 14 * 86400
MODES = {"trade", "check", "scan", "monitor", "exit", "flat_check", "missed_scan"}
CATEGORIES = {
    "config", "missing_expected_account", "paper_only", "broker", "stale",
    "refused", "blocked", "kill_switch_unreadable", "missed_signal",
    "rejected_event", "lock_busy", "order_submit", "entry_blocked",
    "existing_position", "existing_order", "insufficient_cash", "entry_refused",
    "entry_uncertain", "stop_failed", "position_unknown", "cancel_unknown",
    "entry_unfilled", "entry_missing", "stop_missing", "exit_uncertain",
    "late_signal", "flat_cancelled", "overnight_exposure", "missed_scan",
    "unexpected", "problem",
}


def mode_name(value):
    return value if isinstance(value, str) and value in MODES else "unknown"


def exception_category(exc):
    # Never include arbitrary exception text, credentials, identifiers or
    # user-controlled class names in the stored fingerprint or notification.
    name = type(exc).__name__
    if name == "ConfigError":
        if str(exc).endswith(" is missing EXPECTED_ACCOUNT"):
            return "missing_expected_account"
        return "config"
    if name == "PaperOnlyError":
        return "paper_only"
    if name == "AlpacaError":
        return "broker"
    return "unexpected"


def _conditional_failed(exc):
    response = getattr(exc, "response", {})
    return (isinstance(response, dict)
            and response.get("Error", {}).get("Code") == "ConditionalCheckFailedException")


class FailureAlerts:
    """CAS a single shared row before attempting a one-shot SNS publish.

    The conditional put is the reservation, not a delivery receipt. Never
    refund a slot after an ambiguous publish, and never publish if the write
    failed or its outcome is uncertain. A suppressed failure still increments
    its durable count. All data in this record is controlled, bounded metadata.
    """
    def __init__(self, table, publish, metric, clock=None, time_left=None):
        self.table, self.publish, self.metric = table, publish, metric
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.time_left = time_left or (lambda: float("inf"))

    def _observe(self, event, **fields):
        print(json.dumps({"event": event, **fields}, sort_keys=True))
        if event not in {"FailureAlertSuppressed", "FailureAlertBudgetUnavailable", "FailureAlertPublishFailed"} or self.time_left() < 5:
            return
        try:
            self.metric(event)
        except Exception:
            print(json.dumps({"event": "FailureAlertMetricUnavailable"}))

    def _change(self, mutate):
        now = self.clock()
        if now.tzinfo is None:
            raise ValueError("failure alert clock must be timezone-aware")
        epoch = int(now.timestamp())
        day = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
        key = {"pk": day}
        for attempt in range(8):
            if self.time_left() < 6:
                raise RuntimeError("not enough invocation time for alert state")
            item = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
            if item:
                rev = int(item["revision"])
                state = json.loads(item["state"])
                if (not isinstance(state["incidents"], dict)
                        or not 0 <= state["routine"] <= ROUTINE_LIMIT
                        or not 0 <= state["critical"] <= CRITICAL_LIMIT
                        or state["summary"] not in (0, 1)
                        or state["routine"] + state["critical"] + state["summary"] > TOTAL_LIMIT
                        or state["suppressed"] < 0):
                    raise ValueError("invalid failure budget state")
            else:
                rev = 0
                state = dict(routine=0, critical=0, summary=0, suppressed=0, incidents={})
            result = mutate(state, epoch)
            if result is None:
                return None, day, state
            kwargs = {"Item": {**key, "revision": rev + 1,
                               "expires_at": epoch + TTL_SECONDS,
                               "state": json.dumps(state, separators=(",", ":"), sort_keys=True)}}
            if item:
                kwargs.update(ConditionExpression="revision = :rev",
                              ExpressionAttributeValues={":rev": rev})
            else:
                kwargs["ConditionExpression"] = "attribute_not_exists(pk)"
            try:
                self.table.put_item(**kwargs)
            except Exception as exc:
                if _conditional_failed(exc):
                    # Avoid a hot CAS spin; bounded, deterministic backoff.
                    time.sleep(min(0.002 * 2 ** attempt, 0.03))
                    continue
                raise
            return result, day, state
        raise RuntimeError("failure-budget contention")

    def report(self, worker, mode, category, *, critical=False):
        worker = worker if worker in ("daily", "intraday") else "unknown"
        mode = mode_name(mode)
        category = category if category in CATEGORIES else "unexpected"
        fingerprint = f"{worker}:{mode}:{category}"
        fields = {"worker": worker, "operation": mode, "category": category, "critical": bool(critical)}
        self._observe("FailureAlertObserved", **fields)

        def decide(state, epoch):
            incident = state["incidents"].setdefault(fingerprint, {"active": False, "last": None, "count": 0})
            first = not incident["active"]
            incident["active"] = True
            incident["count"] += 1
            last = incident["last"]
            # Critical capacity is exclusively for distinct critical incidents or
            # a genuinely recovered/reoccurred one. Routine repeats wait an hour.
            due = first or (not critical and (last is None or epoch - last >= REMINDER_SECONDS))
            pool = "critical" if critical else "routine"
            limit = CRITICAL_LIMIT if critical else ROUTINE_LIMIT
            if due and state[pool] < limit:
                state[pool] += 1
                incident["last"] = epoch
                return "failure"
            state["suppressed"] += 1
            # One cap notice, not one per suppressed event. Count is as of this
            # reservation; the persisted row and metrics continue to update.
            if state[pool] >= limit and state["summary"] == 0:
                state["summary"] = 1
                return "summary"
            return "suppressed"

        try:
            decision, day, state = self._change(decide)
        except Exception:
            self._observe("FailureAlertBudgetUnavailable", **fields)
            return "budget_unavailable"
        counts = {"day_ny": day, "reserved": state["routine"] + state["critical"] + state["summary"],
                  "suppressed": state["suppressed"]}
        if decision == "suppressed":
            self._observe("FailureAlertSuppressed", **fields, **counts)
            return decision
        if decision == "summary":
            self._observe("FailureAlertSuppressed", **fields, **counts)
            subject = "PaperPilot failure email budget reached"
            message = (f"New York date {day}: {state['suppressed']} failure notification(s) suppressed so far. "
                       "The remaining reserved critical slots may still alert. "
                       "Check the PaperPilot CloudWatch metrics/logs and failure budget row for current counts; "
                       "failure processing and protective exits are unchanged.")
        else:
            subject = f"PaperPilot {worker} {mode} FAILED"
            message = (f"New York date {day}: {category} ({worker}/{mode}); needs attention. "
                       "See sanitized FailureAlertObserved logs, worker audit and CloudWatch alarms. "
                       "For possible exposure check the Alpaca PAPER dashboard; do not replay old events.")
        self._observe("FailureAlertReserved", **fields, **counts)
        try:
            if self.time_left() < 4:
                raise RuntimeError("not enough invocation time for alert publish")
            self.publish(subject, message)
        except Exception:
            self._observe("FailureAlertPublishFailed", **fields, **counts)
            return "publish_failed"
        return decision

    def recover(self, worker, mode):
        """Clear active incidents for a successful operation, not the budget."""
        if worker not in ("daily", "intraday") or mode_name(mode) == "unknown":
            return
        prefix = f"{worker}:{mode}:"

        def clear(state, _epoch):
            active = [v for k, v in state["incidents"].items() if k.startswith(prefix) and v["active"]]
            if not active:
                return None
            for incident in active:
                incident["active"] = False
                incident["last"] = None
            return "recovered"

        try:
            result, day, _ = self._change(clear)
            if result:
                self._observe("FailureAlertRecovered", worker=worker, operation=mode, day_ny=day)
        except Exception:
            self._observe("FailureAlertBudgetUnavailable", worker=worker, operation=mode)
