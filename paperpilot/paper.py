"""Alpaca **paper** trading step for the locked 200-day rule.

Daily cadence (the default): run after every trading session's close and
before the next session's open:

    python -m paperpilot.paper --refresh

Weekly cadence (``--cadence weekly``): run once a week after the week's final
close (normally Friday evening or the weekend).

It downloads/loads daily SPY data, computes the signal with the same rule as
the backtest (signal close vs its 200-session simple average; the signal close
is the latest session for daily, the week's last session for weekly),
compares it with the paper account, and, only if the position should change,
proposes ONE order and waits for you to type ``yes`` before submitting it to
Alpaca Paper. The order is a day market order that targets the next
session's open, matching the backtest's next-open fill; the actual fill price
is whatever Alpaca Paper gives at/after that open.

Safety:
- Paper only: the only accepted base URL is Alpaca's paper endpoint, and the
  account number must be a paper account ("PA..."), or the program refuses.
- Deterministic client order ID per signal day + checks of existing orders and
  positions, so reruns cannot duplicate an order.
- Kill switch: a ``KILL_SWITCH`` file (or ``PAPERPILOT_KILL_SWITCH=1``) blocks
  every submission.
- Stale-data check: data must end at the latest completed session, the next
  open must not have passed, and (weekly cadence only) that session must be
  the last of its week.
- Append-only JSONL log of signals, proposals, approvals and orders.
- Long-only, SPY only, one position, fractional shares; buys are capped at the
  pilot budget (default $500) and at the account's cash.
- After you type yes, the timing, account, positions and orders are re-read; if
  the open has passed it refuses, and if the order would differ it asks again.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import sys
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Callable, TextIO

from paperpilot.alpaca import (
    AlpacaError, AlpacaPaperClient, PaperOnlyError, credentials_from_env,
)
from paperpilot.data import Bar, DataError, load_csv
from paperpilot.exchange_calendar import is_session
from paperpilot.strategy import CADENCES

try:
    from zoneinfo import ZoneInfo

    NEW_YORK = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    NEW_YORK = timezone(timedelta(hours=-5))

ROOT = Path(__file__).resolve().parent.parent
SYMBOL = "SPY"
WINDOW = 200
SESSION_OPEN = time(9, 30)
SESSION_COMPLETE_AFTER = time(16, 15)  # same cutoff as scripts/download_spy.py
CASH_BUFFER = 0.005  # keep 0.5% of cash unspent so a market buy is not rejected
MIN_NOTIONAL = 1.00  # Alpaca's minimum notional for fractional orders
DEFAULT_BUDGET = 500.00  # pilot budget: the most any buy may spend
DEFAULT_CADENCE = "daily"
MAX_APPROVAL_ROUNDS = 3
# Alpaca order states meaning the signal's order will not (fully) execute.
FAILED_ORDER_STATUSES = {"rejected", "canceled", "cancelled", "expired", "suspended", "stopped"}
KILL_ENV = "PAPERPILOT_KILL_SWITCH"

EXIT_OK, EXIT_CONFIG, EXIT_STALE, EXIT_BLOCKED, EXIT_REFUSED = 0, 2, 3, 4, 5


class StaleDataError(RuntimeError):
    pass


class RefusedError(RuntimeError):
    """The account state does not allow a safe, single, long-only order."""


# --------------------------------------------------------------------------- signal

def _next_session(d: date, extra_closures=()) -> date:
    d += timedelta(days=1)
    while not is_session(d, extra_closures):
        d += timedelta(days=1)
    return d


def latest_completed_session(now: datetime, extra_closures=()) -> date:
    local = now.astimezone(NEW_YORK)
    d = local.date()
    if is_session(d, extra_closures) and local.time() >= SESSION_COMPLETE_AFTER:
        return d
    d -= timedelta(days=1)
    while not is_session(d, extra_closures):
        d -= timedelta(days=1)
    return d


@dataclass(frozen=True)
class Signal:
    signal_date: date
    close: float
    sma: float
    hold: bool  # True = hold SPY, False = cash
    target_session: date  # the order targets this session's open
    cadence: str = DEFAULT_CADENCE

    @property
    def target(self) -> str:
        return "SPY" if self.hold else "cash"


WeeklySignal = Signal  # earlier name, kept for compatibility


def require_cadence(cadence: str) -> str:
    if cadence not in CADENCES:
        raise ValueError(f"unknown cadence {cadence!r}; expected one of {', '.join(CADENCES)}")
    return cadence


def check_before_open(session: date, now: datetime) -> None:
    """Raise StaleDataError if ``session``'s 09:30 New York open has passed."""
    opens_at = datetime.combine(session, SESSION_OPEN, tzinfo=NEW_YORK)
    if now.astimezone(NEW_YORK) >= opens_at:
        raise StaleDataError(f"too late: the targeted open ({session} 09:30 New York) has already passed")


def evaluate_signal(bars: list[Bar], now: datetime, extra_closures=(), window: int = WINDOW,
                    cadence: str = DEFAULT_CADENCE) -> Signal:
    """The current signal, or StaleDataError if it cannot be acted on now.

    Daily: the latest completed session is the signal session. Weekly: it must
    also be the last session of its ISO week.
    """
    require_cadence(cadence)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if len(bars) < window:
        raise StaleDataError(f"need at least {window} sessions, have {len(bars)}")
    last = bars[-1]
    expected = latest_completed_session(now, extra_closures)
    if last.date != expected:
        raise StaleDataError(
            f"data ends {last.date} but the latest completed session is {expected}; "
            "refresh the data (scripts/download_spy.py or --refresh)"
        )
    nxt = _next_session(last.date, extra_closures)
    if cadence == "weekly" and nxt.isocalendar()[:2] == last.date.isocalendar()[:2]:
        raise StaleDataError(
            f"{last.date} is not the last session of its week; run after the week's final close "
            f"(next week's signal is on its last session)"
        )
    check_before_open(nxt, now)
    sma = sum(b.close for b in bars[-window:]) / window
    return Signal(signal_date=last.date, close=last.close, sma=sma, hold=last.close > sma, target_session=nxt,
                  cadence=cadence)


# --------------------------------------------------------------------------- order planning

def client_order_id(signal: Signal) -> str:
    """One ID per signal day and side: a rerun for the same signal can never add a second order."""
    return f"paperpilot-{SYMBOL}-{signal.signal_date.isoformat()}-{'buy' if signal.hold else 'sell'}"


@dataclass(frozen=True)
class OrderPlan:
    action: str  # "buy", "sell" or "none"
    reason: str
    order: dict | None = None


def check_paper_account(account: dict, expected_account: str | None = None) -> None:
    number = str(account.get("account_number", ""))
    if not number.startswith("PA"):
        raise PaperOnlyError("refusing: account is not an Alpaca paper account (number must start with 'PA')")
    if expected_account is not None and number != expected_account:
        raise PaperOnlyError("refusing: this is not the configured PaperPilot paper account")
    if account.get("trading_blocked") or account.get("account_blocked"):
        raise RefusedError("account is blocked from trading")


def plan_order(signal: Signal, account: dict, positions: list[dict],
               open_orders: list[dict], existing: dict | None,
               budget: float = DEFAULT_BUDGET, expected_account: str | None = None) -> OrderPlan:
    check_paper_account(account, expected_account)
    cid = client_order_id(signal)
    if existing is not None:
        status = str(existing.get("status", "")).lower()
        if status in FAILED_ORDER_STATUSES:
            # This signal's order did not go through. Never place a replacement
            # automatically: a person has to look at why.
            raise RefusedError(
                f"this signal's order {cid} was {status}; not placing a replacement automatically "
                "(check the Alpaca paper dashboard)"
            )
        return OrderPlan("none", f"order {cid} already exists (status {status}); not resubmitting")
    if open_orders:
        syms = sorted({o.get("symbol", "?") for o in open_orders})
        raise RefusedError(f"open orders exist for {', '.join(syms)}; resolve them before a new order")
    others = [p for p in positions if p.get("symbol") != SYMBOL]
    if others:
        raise RefusedError(
            "account holds other positions ("
            + ", ".join(p.get("symbol", "?") for p in others)
            + "); paperpilot manages a single SPY position only"
        )
    spy = next((p for p in positions if p.get("symbol") == SYMBOL), None)
    qty = float(spy["qty"]) if spy else 0.0
    if qty < 0 or (spy and spy.get("side") == "short"):
        raise RefusedError("short SPY position found; paperpilot is long-only")

    if signal.hold and qty > 0:
        return OrderPlan("none", f"signal unchanged: already holding {qty:g} SPY")
    if not signal.hold and qty == 0:
        return OrderPlan("none", "signal unchanged: already in cash")
    if signal.hold:
        if not (math.isfinite(budget) and budget > 0):
            raise RefusedError(f"pilot budget must be a positive finite number of dollars, not {budget!r}")
        cash = float(account.get("cash", 0))
        # Spend at most the pilot budget, and never more than cash less a small buffer.
        notional = math.floor(min(budget, cash * (1 - CASH_BUFFER)) * 100) / 100
        if notional < MIN_NOTIONAL:
            raise RefusedError(f"not enough cash to buy (cash ${cash:.2f})")
        order = {"symbol": SYMBOL, "side": "buy", "type": "market", "time_in_force": "day",
                 "notional": f"{notional:.2f}", "client_order_id": cid}
        return OrderPlan("buy", f"close {signal.close:.2f} > 200-day average {signal.sma:.2f}", order)
    order = {"symbol": SYMBOL, "side": "sell", "type": "market", "time_in_force": "day",
             "qty": str(spy["qty"]), "client_order_id": cid}
    return OrderPlan("sell", f"close {signal.close:.2f} <= 200-day average {signal.sma:.2f}", order)


# --------------------------------------------------------------------------- log + kill switch

class AppendOnlyLog:
    """JSON-lines log that is only ever opened for appending."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def write(self, event: str, **data) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event, **data}
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str, sort_keys=True) + "\n")


def kill_switch_reason(path: str | Path, env: dict[str, str] | None = None) -> str | None:
    env = os.environ if env is None else env
    if Path(path).exists():
        return f"kill-switch file {path} exists"
    if env.get(KILL_ENV, "").strip().lower() in {"1", "true", "yes", "on"}:
        return f"{KILL_ENV} is set"
    return None


# --------------------------------------------------------------------------- command

@dataclass
class Outcome:
    """Result of one signal run, for the CLI exit code and for notifications."""

    code: int
    status: str  # stale | no_order | blocked | dry_run | not_approved | submitted | refused | config
    message: str
    signal: Signal | None = None
    order: dict | None = None
    result: dict | None = None


def execute(
    data,
    *,
    creds,
    client_factory: Callable,
    clock: Callable[[], datetime],
    log,
    kill_switch: Callable[[], str | None],
    approve: Callable[[dict, int], bool],
    say: Callable[[str], None] = lambda msg: None,
    budget: float = DEFAULT_BUDGET,
    extra_closures=(),
    dry_run: bool = False,
    approval_mode: str = "human",
    cadence: str = DEFAULT_CADENCE,
    expected_account: str | None = None,
) -> Outcome:
    """Signal -> plan -> approval -> revalidation -> at most one PAPER order.

    Shared by the interactive CLI (``approve`` asks for a typed yes) and the
    scheduled Lambda (``approve`` is automatic). Every safety check is here, so
    both paths get the same ones.
    """

    def done(code: int, status: str, message: str, **kw) -> Outcome:
        say(message)
        return Outcome(code=code, status=status, message=message, **kw)

    # Signal from complete, fresh, real data.
    try:
        signal = evaluate_signal(data.bars, clock(), extra_closures, cadence=cadence)
    except StaleDataError as exc:
        log.write("stale", reason=str(exc))
        return done(EXIT_STALE, "stale", f"not trading: {exc}")
    if data.synthetic:
        log.write("stale", reason="synthetic data")
        return done(EXIT_STALE, "stale", "not trading: the CSV is SYNTHETIC; use real SPY data")
    log.write("signal", **{k: str(v) if isinstance(v, date) else v for k, v in asdict(signal).items()})
    say(f"{signal.cadence} signal {signal.signal_date}: close {signal.close:.2f} vs 200-day avg {signal.sma:.2f} "
        f"-> target {signal.target}; any order targets the {signal.target_session} open")

    # Account state -> at most one order.
    try:
        client = client_factory(creds)
        cid = client_order_id(signal)
        plan = plan_order(signal, client.get_account(), client.get_positions(), client.list_open_orders(),
                          client.get_order_by_client_id(cid), budget=budget,
                          expected_account=expected_account)
    except PaperOnlyError as exc:
        log.write("refused_config", reason=str(exc))
        return done(EXIT_CONFIG, "config", f"error: {exc}", signal=signal)
    except (RefusedError, AlpacaError) as exc:
        log.write("refused", reason=str(exc))
        return done(EXIT_REFUSED, "refused", f"not trading: {exc}", signal=signal)
    log.write("plan", action=plan.action, reason=plan.reason, order=plan.order)
    if plan.order is None:
        return done(EXIT_OK, "no_order", f"no order: {plan.reason}", signal=signal)

    def show(order: dict, reason: str) -> None:
        size = (f"${order['notional']} notional" if "notional" in order
                else f"{order['qty']} shares (entire position)")
        say(f"PROPOSED PAPER ORDER: {order['side'].upper()} {SYMBOL} {size}, market, day, targets the "
            f"{signal.target_session} open; id {order['client_order_id']}")
        say(f"reason: {reason}")

    def blocked() -> Outcome | None:
        reason = kill_switch()
        if reason:
            log.write("blocked", reason=reason, client_order_id=plan.order["client_order_id"])
            return done(EXIT_BLOCKED, "blocked", f"BLOCKED by kill switch: {reason}. Nothing submitted.",
                        signal=signal, order=plan.order)
        return None

    def too_late() -> Outcome | None:
        try:
            check_before_open(signal.target_session, clock())
        except StaleDataError as exc:
            log.write("stale", reason=str(exc), client_order_id=plan.order["client_order_id"])
            return done(EXIT_STALE, "stale", f"not submitted: {exc}", signal=signal, order=plan.order)
        return None

    show(plan.order, plan.reason)
    if (stop := blocked()) is not None:
        return stop
    if dry_run:
        log.write("dry_run", client_order_id=plan.order["client_order_id"])
        return done(EXIT_OK, "dry_run", "dry run: nothing submitted", signal=signal, order=plan.order)

    for round_no in range(1, MAX_APPROVAL_ROUNDS + 1):
        # Approval of exactly this order (typed yes, or automatic in the Lambda).
        approved = bool(approve(plan.order, round_no))
        log.write("approval", approved=approved, mode=approval_mode,
                  client_order_id=plan.order["client_order_id"], order=plan.order, round=round_no)
        if not approved:
            return done(EXIT_OK, "not_approved", "not approved: nothing submitted", signal=signal, order=plan.order)

        # Revalidate everything that could have changed since the plan was made.
        if (stop := blocked() or too_late()) is not None:
            return stop
        try:
            fresh = plan_order(signal, client.get_account(), client.get_positions(), client.list_open_orders(),
                               client.get_order_by_client_id(cid), budget=budget,
                               expected_account=expected_account)
        except PaperOnlyError as exc:
            log.write("refused_config", reason=str(exc))
            return done(EXIT_CONFIG, "config", f"error: {exc}", signal=signal, order=plan.order)
        except (RefusedError, AlpacaError) as exc:
            log.write("refused", reason=f"after approval: {exc}")
            return done(EXIT_REFUSED, "refused", f"not submitted: {exc}", signal=signal, order=plan.order)
        if fresh.order is None:
            log.write("plan_changed", action="none", reason=fresh.reason)
            return done(EXIT_OK, "no_order", f"not submitted: {fresh.reason}", signal=signal)
        if fresh.order != plan.order:
            log.write("plan_changed", previous=plan.order, order=fresh.order, reason=fresh.reason)
            say("the account changed while waiting; the order is now different:")
            plan = fresh
            show(plan.order, plan.reason)
            continue

        # The reads above take time: repeat the kill-switch and clock checks
        # after the final read, immediately before submitting.
        if (stop := blocked() or too_late()) is not None:
            return stop

        # Unchanged since approval and still in time: submit exactly once.
        try:
            result = client.submit_order(plan.order)
        except AlpacaError as exc:
            log.write("order_error", client_order_id=plan.order["client_order_id"], error=str(exc))
            return done(EXIT_REFUSED, "refused", f"order failed: {exc}", signal=signal, order=plan.order)
        log.write("order_submitted", client_order_id=plan.order["client_order_id"],
                  order_id=result.get("id"), status=result.get("status"), request=plan.order)
        return done(EXIT_OK, "submitted",
                    f"submitted to Alpaca PAPER: id {result.get('id')} status {result.get('status')}",
                    signal=signal, order=plan.order, result=result)

    log.write("refused", reason="order kept changing during approval")
    return done(EXIT_REFUSED, "refused",
                f"not submitted: the order changed {MAX_APPROVAL_ROUNDS} times while waiting; run again later",
                signal=signal, order=plan.order)


def _refresh_data(csv_path: str, source: str = "auto") -> int:
    """Download SPY data to ``csv_path``; ``source`` is auto (Yahoo, then Stooq), yahoo or stooq."""
    spec = importlib.util.spec_from_file_location("download_spy", ROOT / "scripts" / "download_spy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod.main([csv_path, "--source", source])


def positive_budget(text: str) -> float:
    """argparse type: a finite dollar amount > 0 (rejects inf, nan, 0, negatives)."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"budget must be a number of dollars, not {text!r}") from None
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"budget must be a positive finite number of dollars, not {text!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="paperpilot-paper",
        description="Daily (or weekly) signal -> at most one Alpaca PAPER order, submitted only after you type yes.",
    )
    p.add_argument("--csv", default=str(ROOT / "data" / "spy_daily.csv"), help="real SPY daily CSV")
    p.add_argument("--refresh", action="store_true", help="download fresh SPY data first")
    p.add_argument("--env-file", default=str(ROOT / ".env"), help="local .env with Alpaca paper keys")
    p.add_argument("--log", default=str(ROOT / "logs" / "paperpilot_log.jsonl"), help="append-only log file")
    p.add_argument("--kill-switch", default=str(ROOT / "KILL_SWITCH"),
                   help="if this file exists, no order is submitted")
    p.add_argument("--budget", type=positive_budget, default=DEFAULT_BUDGET,
                   help="pilot budget: maximum dollars any buy may spend (default 500)")
    p.add_argument("--cadence", choices=CADENCES, default=DEFAULT_CADENCE,
                   help="daily: signal on every session's close (default); weekly: only on the week's last session")
    p.add_argument("--dry-run", action="store_true", help="show the proposal, never ask or submit")
    p.add_argument("--extra-closure", type=date.fromisoformat, action="append", default=[],
                   metavar="YYYY-MM-DD", help="unscheduled exchange closure (repeatable)")
    return p


def run(
    argv: list[str] | None = None,
    *,
    now: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
    client_factory: Callable = AlpacaPaperClient,
    ask: Callable[[str], str] = input,
    out: TextIO = sys.stdout,
    env: dict[str, str] | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    log = AppendOnlyLog(args.log)
    if clock is None:
        clock = (lambda: now) if now is not None else (lambda: datetime.now(timezone.utc))
    now = clock()

    def say(msg: str) -> None:
        print(msg, file=out)

    # 1. Paper-only configuration, before anything else.
    try:
        creds = credentials_from_env(env, args.env_file)
    except PaperOnlyError as exc:
        log.write("refused_config", reason=str(exc))
        say(f"error: {exc}")
        return EXIT_CONFIG
    except AlpacaError as exc:
        say(f"error: {exc}")
        return EXIT_CONFIG
    log.write("start", base_url=creds.base_url, dry_run=args.dry_run, cadence=args.cadence)

    # 2. Data.
    if args.refresh and _refresh_data(args.csv) != 0:
        log.write("stale", reason="data refresh failed")
        say("error: data refresh failed; not trading on old data")
        return EXIT_STALE
    try:
        data = load_csv(args.csv, args.extra_closure)
    except (OSError, DataError) as exc:
        log.write("stale", reason=str(exc))
        say(f"not trading: {exc}")
        return EXIT_STALE

    # 3. Signal, plan, typed approval, revalidation, submit: shared core.
    def typed_yes(order: dict, round_no: int) -> bool:
        try:
            answer = ask("Type yes to submit this order to Alpaca PAPER: ")
        except EOFError:
            return False
        return answer.strip() == "yes"

    outcome = execute(
        data, creds=creds, client_factory=client_factory, clock=clock, log=log,
        kill_switch=lambda: kill_switch_reason(args.kill_switch, env), approve=typed_yes, say=say,
        budget=args.budget, extra_closures=args.extra_closure, dry_run=args.dry_run, approval_mode="human",
        cadence=args.cadence,
    )
    return outcome.code


def main(argv: list[str] | None = None) -> int:
    return run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
