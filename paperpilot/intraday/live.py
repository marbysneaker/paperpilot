"""Live intraday worker for Alpaca **paper** trading (PP-5).

One invocation handles one scheduled event from the PP-6 schedules::

    {"workflow": "paperpilot-intraday-paper-v1", "mode": "...", "scheduled_at": "2026-12-22T14:45:00Z"}

Modes (New York time, weekdays; holidays are no-ops):

- ``scan`` 09:45: pick at most one symbol with the backtest's scanner
  (``strategy.evaluate_candidate``) from the 09:30-09:44 minute bars and the
  previous sessions. It never places an order.
  With ``fallback_pick`` on, a day the strict scan picks nothing takes the
  top-ranked symbol by the looser ``strategy.fallback_scan`` instead (no minimum
  relative volume or gap; same history, price and dollar-volume filters). The
  day's state, every order's audit record and every email tag the pick
  ``pick_type`` "strict" or "fallback". Entry, stop, sizing, the one-trade limit
  and the exits are the same for both.
- ``monitor`` every minute 09:46-15:54: entries and protection.
  * Entry uses the backtest's rule (``strategy.signal_state``) on the latest
    **completed** minute bar only: if it closed above the opening-range high
    (and is before 12:00 and before the time exit), buy now, i.e. at the next
    minute's open, as the backtest fills. The first eligible bar is the 09:45
    bar, evaluated at 09:46. A forming bar is never used. If the first signal
    bar is older than the latest completed bar (a missed minute or late data),
    the backtest would already have filled, so the worker does not chase it:
    no entry that day, and an alert.
  * Entry is a marketable DAY limit buy (limit = signal close + ``entry_limit_bps``),
    sized with the backtest's ``size_position``: at most the settled cash
    within the $500 budget, and small enough that a stop-out loses at most the
    daily loss limit after costs. One trade per day.
  * When the entry fills, a DAY stop sell for the filled quantity at the
    opening-range low. A partial fill is cancelled after
    ``entry_fill_timeout`` and protected for what filled; an unfilled entry is
    cancelled. If the stop is rejected or cancelled while the position is
    open, the worker sells at market at once and alerts.
- ``exit`` 12:55 / 15:55: only at the day's real close minus 5 minutes (12:55
  on half-days); otherwise a no-op. Cancels this strategy's entry and stop
  orders, then sells only this strategy's shares at market.
- ``flat_check`` 13:10 / 16:10: only at the real close plus 10 minutes. Cancels
  any open order of this strategy for the day and, if this strategy still holds
  shares, submits a sale (queued for the next open, since the market is closed)
  and alerts. Exposure the strategy doesn't own (other symbols, manual trades)
  is reported, never touched.
- ``missed_scan`` 10:00: alerts if no scan was recorded for the session.

Safety:
- Paper only: the broker client accepts only Alpaca's paper URL; the account
  number must start with "PA" and equal the required ``expected_account``, checked at
  the start of every run (any mode) before any order is placed or cancelled.
- Kill switch: blocks new **entries** only (fails closed if unreadable). Stops,
  exits and the flat check always run, so stopping the bot never strands a
  position overnight.
- Events are validated before any side effect: exact workflow and mode, the
  scheduled minute must belong to the mode, at most ``MAX_EVENT_AGE`` old.
- A per-session lock serialises overlapping minutes (monitor/exit/missed-scan);
  all order client IDs are deterministic per session and leg
  (``paperpilot-intra-<date>-<symbol>-entry|stop|exit|flatten``), and are looked
  up before submitting, so retries and overlaps can't duplicate an order.
- The entry intent and its client ID are saved *before* the order is submitted. If
  the submit errors or times out, later runs look the ID up: a visible order is
  reconciled normally; an invisible one is treated as possibly filled (no new
  entry, never recorded as flat) but its shares are never sold, since they
  can't be proven to be the strategy's: the worker alerts instead.
- Every order (entry, stop, exit, flatten) has its deterministic client ID saved
  before it is sent; if the reply is lost, later runs reconcile by that ID. A
  recorded order Alpaca doesn't show counts as possibly still working: nothing
  is sold over it. Resending it is safe because Alpaca rejects a second order
  with the same client ID.
- A replacement sell (exit, flatten) is sent only after the entry and stop orders
  are re-read in a terminal state. A cancel acknowledgement alone is not enough;
  if cancellation can't be confirmed the run sells nothing and alerts, and the
  next run (monitor, exit or flat check) retries.
- The worker only touches orders with its own client-ID prefix and positions
  in the symbol it traded that day, capped at the quantity it bought.
"""

from __future__ import annotations

import math
import re
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable

from paperpilot.alpaca import AlpacaError, PaperOnlyError
from paperpilot.exchange_calendar import REGULAR_OPEN, is_session, session_close
from paperpilot.intraday.backtest import Costs, size_position
from paperpilot.intraday.bars import NEW_YORK, MinuteBar, at
from paperpilot.intraday.strategy import (
    PICK_FALLBACK, PICK_STRICT, Candidate, OpeningRange, RuleConfig, ScanConfig, evaluate_candidate, fallback_scan,
    opening_range, rank, signal_state,
)

WORKFLOW = "paperpilot-intraday-paper-v1"
MODES = ("scan", "monitor", "exit", "flat_check", "missed_scan")
MAX_EVENT_AGE = timedelta(seconds=90)   # schedules use a 60 s max delivery age
MAX_CLOCK_SKEW = timedelta(seconds=30)
LOCK_TTL = timedelta(seconds=55)
ORDER_PREFIX = "paperpilot-intra"
# Orders that can still fill. "done_for_day" (after the close) can't fill today and
# DAY orders don't carry over, so it counts as terminal.
OPEN_STATUSES = {"new", "accepted", "pending_new", "partially_filled", "accepted_for_bidding",
                 "pending_replace", "pending_cancel", "held", "calculated"}
DEAD_STATUSES = {"canceled", "cancelled", "expired", "rejected", "suspended", "stopped"}
CASH_BUFFER = 0.005


class EventRejected(ValueError):
    """The event is malformed, for another workflow, stale, or at the wrong time for its mode."""


class EntrySubmitBlocked(RuntimeError):
    """The final safety check declined a buy before sending it to the broker."""


@dataclass(frozen=True)
class WorkerConfig:
    budget: float = 500.0
    loss_limit: float = 25.0
    watchlist: tuple[str, ...] = ("SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA", "AMD")
    expected_account: str | None = None
    entry_limit_bps: float = 20.0
    # (expected_account is required; it has a default only so dataclass field order works)
    entry_fill_timeout: timedelta = timedelta(minutes=2)
    data_wait: timedelta = timedelta(seconds=20)
    # On a day the strict scan picks nothing, take the top-ranked symbol by the looser
    # fallback scan (strategy.fallback_scan) and tag it "fallback". Off by default.
    fallback_pick: bool = False
    rule: RuleConfig = field(default_factory=RuleConfig)
    scan: ScanConfig = field(default_factory=ScanConfig)
    costs: Costs = field(default_factory=Costs)

    def __post_init__(self):
        for name in ("budget", "loss_limit"):
            v = getattr(self, name)
            if not (isinstance(v, (int, float)) and math.isfinite(v) and v > 0):
                raise ValueError(f"{name} must be a positive finite number of dollars")
        if self.loss_limit > self.budget:
            raise ValueError("loss_limit cannot exceed the budget")
        if self.rule.target_r != 0:
            raise ValueError("the live worker supports target_r = 0 only (stop or time exit)")
        if not (isinstance(self.expected_account, str) and re.fullmatch(r"PA[A-Z0-9]+", self.expected_account)):
            raise ValueError("expected_account is required: the PaperPilot Alpaca paper account number (PA...)")
        if "SPY" not in self.watchlist or not self.watchlist:
            raise ValueError("watchlist must include SPY")
        if not isinstance(self.fallback_pick, bool):
            raise ValueError("fallback_pick must be True or False")


@dataclass
class Deps:
    broker: Any                     # AlpacaPaperClient-like
    data: Any                       # AlpacaDataClient-like
    store: Any                      # state / audit / lock (see MemoryStore)
    kill_switch: Callable[[], str | None]
    notify: Callable[[str, list[str]], None]
    metric: Callable[[str], None]
    clock: Callable[[], datetime]
    sleep: Callable[[float], None]
    config: WorkerConfig
    failure_report: Callable[[str, str, bool], None] | None = None
    failure_recover: Callable[[str], None] | None = None


# --------------------------------------------------------------------------- event checks

def _ny_minute(t: datetime) -> time:
    return t.astimezone(NEW_YORK).time().replace(second=0, microsecond=0)


def _in_minutes(t: time, start: time, end: time) -> bool:
    return start <= t <= end


def validate_event(event: Any, now: datetime) -> tuple[str, datetime]:
    """(mode, scheduled time) or EventRejected. No side effects."""
    if not isinstance(event, dict):
        raise EventRejected("event must be a JSON object")
    if event.get("workflow") != WORKFLOW:
        raise EventRejected(f"unknown workflow {event.get('workflow')!r}")
    mode = event.get("mode")
    if mode not in MODES:
        raise EventRejected(f"unknown mode {mode!r}")
    raw = event.get("scheduled_at")
    if not isinstance(raw, str):
        raise EventRejected("scheduled_at missing")
    try:
        sched = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise EventRejected(f"scheduled_at {raw!r} is not an ISO timestamp") from None
    if sched.tzinfo is None:
        raise EventRejected("scheduled_at has no time zone")
    if now - sched > MAX_EVENT_AGE:
        raise EventRejected(f"stale event: scheduled {raw}, now {now.isoformat(timespec='seconds')}")
    if sched - now > MAX_CLOCK_SKEW:
        raise EventRejected(f"event from the future: scheduled {raw}")
    t = _ny_minute(sched)
    ok = {
        "scan": t == time(9, 45),
        "monitor": _in_minutes(t, time(9, 46), time(15, 54)),
        "exit": t in (time(12, 55), time(15, 55)),
        "flat_check": t in (time(13, 10), time(16, 10)),
        "missed_scan": t == time(10, 0),
    }[mode]
    if not ok:
        raise EventRejected(f"{mode} is not scheduled at {t:%H:%M} New York")
    return mode, sched


# --------------------------------------------------------------------------- helpers

def _status(order: dict | None) -> str:
    return str((order or {}).get("status", "")).lower()


def client_id(day: date, symbol: str, leg: str) -> str:
    return f"{ORDER_PREFIX}-{day.isoformat()}-{symbol}-{leg}"


def _floor(x: float, places: int) -> float:
    f = 10 ** places
    return math.floor(x * f + 1e-9) / f


class Run:
    """One invocation: state, audit, alerts."""

    def __init__(self, deps: Deps, mode: str, sched: datetime):
        self.deps, self.mode, self.sched = deps, mode, sched
        self.cfg = deps.config
        self.day = sched.astimezone(NEW_YORK).date()
        self.minute = sched.astimezone(NEW_YORK).replace(second=0, microsecond=0)
        self.run_id = uuid.uuid4().hex[:12]
        self.state: dict | None = None
        self.problems: list[str] = []
        self.problem_categories: set[str] = set()
        self.notes: list[str] = []

    # audit + alerts
    def log(self, event: str, **data) -> None:
        self.deps.store.audit(self.day, self.run_id, event, mode=self.mode, **data)

    def note(self, msg: str) -> None:
        self.notes.append(msg)

    def problem(self, msg: str, *, category: str = "problem") -> None:
        self.problems.append(msg)
        self.problem_categories.add(category)
        self.log("problem", message=msg)

    # state
    def load(self) -> dict | None:
        self.state = self.deps.store.get_state(self.day)
        return self.state

    def save(self, **changes) -> None:
        new = dict(self.state or {"day": self.day.isoformat(), "version": 0})
        new.update(changes)
        new["version"] = int(new.get("version", 0)) + 1
        self.deps.store.put_state(self.day, new, expected_version=(self.state or {}).get("version", 0))
        self.state = new
        self.log("state", phase=new.get("phase"), outcome=new.get("outcome"))

    # broker helpers
    def order_by_cid(self, cid: str) -> dict | None:
        return self.deps.broker.get_order_by_client_id(cid)

    def submit_once(self, order: dict, *, before_submit: Callable[[], None] | None = None) -> dict:
        existing = self.order_by_cid(order["client_order_id"])
        if existing is not None:
            return existing  # Reconcile an existing order without sending another.
        if before_submit is not None:
            before_submit()
        result = self.deps.broker.submit_order(order)
        self.log("order_submitted", client_order_id=order["client_order_id"], order=order,
                 order_id=result.get("id"), status=result.get("status"),
                 pick_type=(self.state or {}).get("pick_type"))
        return result

    def submit_recorded(self, leg: str, order: dict, **changes) -> dict | None:
        """Save the order's deterministic client ID (and the order) BEFORE sending it,
        then submit. If the call errors, Alpaca may still have accepted it: return
        None and let later runs reconcile by client ID (``recorded_order``)."""
        cid = order["client_order_id"]
        self.save(**{f"{leg}_cid": cid, f"{leg}_order": order}, **changes)
        try:
            return self.submit_once(order)
        except AlpacaError as exc:
            self.problem(f"{leg} order {cid}: submit returned an error ({exc}); Alpaca may have accepted it. "
                         "Reconciling by client ID; nothing is sold over it until its state is known.", category="order_submit")
            return None

    def recorded_order(self, leg: str) -> dict | None:
        """The recorded order for this leg, by client ID. If Alpaca doesn't show it,
        resend the identical order: Alpaca rejects a second order with the same
        client ID, so this can never double it. None = still unknown."""
        s = self.state or {}
        cid = s.get(f"{leg}_cid")
        if not cid:
            return None
        o = self.order_by_cid(cid)
        if o is None and s.get(f"{leg}_order"):
            try:
                o = self.submit_once(s[f"{leg}_order"])
            except AlpacaError as exc:
                self.log("resubmit_error", client_order_id=cid, error=str(exc))
                return None
        return o

    def cancel_confirmed(self, cid: str | None) -> tuple[bool, dict | None]:
        """Cancel the order with this client ID if it is working; (confirmed terminal?, latest order).

        A broker acknowledgement is not enough: only a re-read terminal status counts.
        An order this strategy recorded but Alpaca doesn't show is *unknown*, i.e.
        possibly still working: (False, None), never "cancelled"."""
        if not cid:
            return True, None
        o = self.order_by_cid(cid)
        if o is None:
            self.log("order_not_visible", client_order_id=cid)
            return False, None
        if _status(o) not in OPEN_STATUSES:
            return True, o
        if _status(o) != "pending_cancel":
            try:
                self.deps.broker.cancel_order(o["id"])
            except AlpacaError as exc:
                self.log("order_cancel_error", client_order_id=cid, error=str(exc))
            self.log("order_cancel_requested", client_order_id=cid, order_id=o["id"])
        for _ in range(20):
            self.deps.sleep(0.5)
            o = self.order_by_cid(cid) or o   # a lookup gap keeps the last (open) status
            if _status(o) not in OPEN_STATUSES:
                return True, o
        self.log("order_cancel_unconfirmed", client_order_id=cid, status=_status(o))
        return False, o

    def check_account(self) -> dict:
        acct = self.deps.broker.get_account()
        number = str(acct.get("account_number", ""))
        if not number.startswith("PA"):
            raise PaperOnlyError("refusing: account is not an Alpaca paper account (number must start with 'PA')")
        if number != self.cfg.expected_account:
            raise PaperOnlyError("refusing: this is not the configured PaperPilot paper account")
        if acct.get("trading_blocked") or acct.get("account_blocked"):
            raise PaperOnlyError("refusing: the paper account is blocked from trading")
        return acct

    def held_qty(self, symbol: str) -> float:
        pos = self.deps.broker.get_position(symbol)
        if not pos:
            return 0.0
        q = float(pos.get("qty", 0))
        return q if q > 0 else 0.0

    def strategy_qty(self) -> tuple[float, bool]:
        """(shares this strategy still holds today, known for certain?).

        Its filled buys minus its filled sells, capped by the account's actual
        position, so other shares in the symbol are never sold. If the entry intent
        was saved but its order is not visible at Alpaca, the outcome is unknown:
        returns (the position up to the planned size, False). Callers never sell an
        unknown quantity; they alert, because the shares may come from elsewhere."""
        s = self.state or {}
        sym = s.get("symbol")
        if not sym or not s.get("entry_cid"):
            return 0.0, True
        held = self.held_qty(sym)
        if self.order_by_cid(s["entry_cid"]) is None:
            return min(held, float(s.get("planned_qty") or 0)), False
        net = 0.0
        for leg in ("entry", "stop", "exit", "flatten"):
            o = self.order_by_cid(client_id(self.day, sym, leg))
            if o is not None:
                q = float(o.get("filled_qty") or 0)
                net += q if leg == "entry" else -q
        return max(0.0, min(_floor(net, 9), held)), True

    def ownership_snapshot(self) -> dict | None:
        """Taken BEFORE cancelling anything: the strategy's confirmed share count and the
        stop's fill at that moment. None if ownership can't be confirmed now, in which
        case nothing may be cancelled (a working stop stays) and nothing sold."""
        qty, certain = self.strategy_qty()
        if not certain:
            return None
        stop_cid = (self.state or {}).get("stop_cid")
        stop = self.order_by_cid(stop_cid) if stop_cid else None
        return {"qty": qty, "stop_filled": float((stop or {}).get("filled_qty") or 0)}

    def owned_qty(self, snap: dict, stop_final: dict | None) -> float:
        """Shares the strategy still owns after the cancels. Re-derived when lookups work;
        if a later lookup fails, the confirmed snapshot (less any stop fill seen while
        cancelling) is used, so a confirmed position is never left with neither a stop
        nor a sale."""
        qty, certain = self.strategy_qty()
        if certain:
            return qty
        extra = max(0.0, float((stop_final or {}).get("filled_qty") or 0) - snap["stop_filled"])
        sym = (self.state or {}).get("symbol")
        return max(0.0, min(_floor(snap["qty"] - extra, 9), self.held_qty(sym) if sym else 0.0))

    def session_close(self) -> time:
        """The day's close; Alpaca's calendar must agree with the built-in NYSE calendar."""
        ours = session_close(self.day)
        cal = self.deps.broker.get_calendar(self.day.isoformat(), self.day.isoformat())
        rows = [r for r in cal or [] if r.get("date") == self.day.isoformat()]
        if not rows:
            raise AlpacaError(f"Alpaca's calendar has no session on {self.day}, the NYSE calendar does")
        theirs = time.fromisoformat(rows[0]["close"])
        if theirs != ours:
            raise AlpacaError(f"close time mismatch on {self.day}: Alpaca {theirs:%H:%M}, built-in {ours:%H:%M}")
        return ours

    def exit_minute(self) -> datetime:
        return at(self.day, session_close(self.day)) - timedelta(minutes=self.cfg.rule.exit_buffer_minutes)

    def minute_bars(self, symbols: list[str], start: datetime, end: datetime, need_last: datetime | None) -> dict:
        """1-minute bars in [start, end); waits up to ``data_wait`` for the bar starting at ``need_last``."""
        waited = timedelta(0)
        while True:
            bars = self.deps.data.get_bars(symbols, "1Min", start, end)
            if need_last is None or any(b.ts == need_last for v in bars.values() for b in v[-1:]):
                return bars
            if waited >= self.cfg.data_wait:
                return bars
            self.deps.sleep(2.0)
            waited += timedelta(seconds=2)


# --------------------------------------------------------------------------- modes

def do_scan(run: Run) -> dict:
    if run.load() is not None:
        return {"status": "already_scanned", "phase": run.state.get("phase")}
    cfg = run.cfg
    run.session_close()  # refuse if calendars disagree (raises)
    or_end = run.cfg.rule.or_end(run.day)
    syms = list(cfg.watchlist)
    today = run.minute_bars(syms, at(run.day, REGULAR_OPEN), or_end, need_last=or_end - timedelta(minutes=1))
    # history: previous sessions' 15-minute bars (opening range volume, dollar volume, last close)
    first = run.day
    prior: list[date] = []
    while len(prior) < cfg.scan.lookback:
        first -= timedelta(days=1)
        if is_session(first):
            prior.append(first)
    hist = run.deps.data.get_bars(syms, "15Min", at(prior[-1], REGULAR_OPEN), at(run.day, REGULAR_OPEN))
    inputs, skipped = [], {}
    for sym in syms:
        rng = opening_range(today.get(sym, []), run.day, cfg.rule)
        if rng is None:
            skipped[sym] = "incomplete opening range"
            continue
        by_day: dict[date, list[MinuteBar]] = {}
        for b in hist.get(sym, []):
            if REGULAR_OPEN <= b.ts.time() < session_close(b.ts.date()):
                by_day.setdefault(b.ts.date(), []).append(b)
        days = sorted(d for d in by_day if d in prior)
        or_vols = [sum(b.volume for b in by_day[d] if b.ts < cfg.rule.or_end(d)) for d in days
                   if by_day[d][0].ts == at(d, REGULAR_OPEN)]
        dollar = [sum(b.close * b.volume for b in by_day[d]) for d in days]
        prev_close = by_day[days[-1]][-1].close if days else None
        inputs.append((sym, rng, today[sym][-1].close, or_vols, dollar, prev_close))

    def scan_with(scan: ScanConfig) -> tuple[list[Candidate], dict[str, OpeningRange]]:
        found = []
        for sym, rng, last, or_vols, dollar, prev_close in inputs:
            c = evaluate_candidate(sym, rng, last, or_vols, dollar, prev_close, scan)
            if c is not None:
                found.append((c, rng))
        return rank([c for c, _ in found]), {c.symbol: r for c, r in found}

    def first_tradable(ranked: list[Candidate]) -> Candidate | None:
        for c in ranked:
            asset = run.deps.broker.get_asset(c.symbol) or {}
            if asset.get("tradable") and asset.get("fractionable"):
                return c
            skipped[c.symbol] = "not tradable or not fractionable at Alpaca"
        return None

    def summary(ranked: list[Candidate]) -> list[dict]:
        return [{"symbol": c.symbol, "rel_volume": round(c.rel_volume, 3), "gap": round(c.gap, 5)} for c in ranked]

    ranked, ranges = scan_with(cfg.scan)
    cands = summary(ranked)
    picked, pick_type, extra = first_tradable(ranked), PICK_STRICT, {}
    if picked is None and cfg.fallback_pick:
        f_ranked, ranges = scan_with(fallback_scan(cfg.scan))
        picked, pick_type = first_tradable(f_ranked), PICK_FALLBACK
        extra = {"fallback_candidates": summary(f_ranked)}
    if picked is None:
        run.save(phase="done", outcome="no_pick", candidates=cands, skipped=skipped, **extra)
        run.note(f"scan {run.day}: no symbol qualified"
                 + (", not even for the looser fallback pick" if cfg.fallback_pick else "") + "; no trade today")
        return {"status": "no_pick", "candidates": cands, **extra}
    rng = ranges[picked.symbol]
    run.save(phase="watching", symbol=picked.symbol, pick_type=pick_type, or_high=rng.high, or_low=rng.low,
             rel_volume=picked.rel_volume, gap=picked.gap, candidates=cands, skipped=skipped,
             last_bar=None, **extra)
    label = "picked" if pick_type == PICK_STRICT else (
        "no symbol met the strict rules; FALLBACK (looser) pick")
    run.note(f"scan {run.day}: {label} {picked.symbol} (relative opening volume {picked.rel_volume:.2f}, "
             f"gap {picked.gap * 100:+.2f}%); opening range {rng.low:.2f}-{rng.high:.2f}. "
             "Entry only if a completed minute closes above the range high before 12:00.")
    return {"status": "picked", "symbol": picked.symbol, "pick_type": pick_type,
            "or_high": rng.high, "or_low": rng.low}


def _tag(run: Run) -> str:
    """Prefix for trade notes, so fallback trades read as such in every email."""
    return "[FALLBACK] " if (run.state or {}).get("pick_type") == PICK_FALLBACK else ""


def _enter(run: Run, signal_bar: MinuteBar) -> dict:
    s, cfg = run.state, run.cfg
    sym = s["symbol"]
    reason = run.deps.kill_switch()
    if reason:
        run.save(phase="done", outcome="blocked", signal_bar=signal_bar.ts.isoformat())
        run.problem(f"entry signal on {sym} at {signal_bar.ts:%H:%M} BLOCKED by kill switch: {reason}", category="entry_blocked")
        return {"status": "blocked", "reason": reason}
    acct = run.check_account()
    if run.held_qty(sym) > 0:
        run.save(phase="done", outcome="refused", signal_bar=signal_bar.ts.isoformat())
        run.problem(f"not entering {sym}: the account already holds {sym} (not opened by today's run)", category="existing_position")
        return {"status": "refused"}
    open_orders = [o for o in run.deps.broker.list_open_orders() if o.get("symbol") == sym]
    if open_orders:
        run.save(phase="done", outcome="refused", signal_bar=signal_bar.ts.isoformat())
        run.problem(f"not entering {sym}: open orders for {sym} already exist", category="existing_order")
        return {"status": "refused"}
    cash = min(cfg.budget, float(acct.get("cash", 0)))
    if acct.get("non_marginable_buying_power") is not None:
        cash = min(cash, float(acct["non_marginable_buying_power"]))
    cash *= 1 - CASH_BUFFER
    limit = round(signal_bar.close * (1 + cfg.entry_limit_bps / 10_000), 2)
    qty = _floor(size_position(limit, s["or_low"], cash, cfg.loss_limit, cfg.costs), 6)
    if qty <= 0 or qty * limit < 1.0:
        run.save(phase="done", outcome="too_small", signal_bar=signal_bar.ts.isoformat())
        run.problem(f"not entering {sym}: position would be under $1 (cash ${cash:.2f})", category="insufficient_cash")
        return {"status": "too_small"}
    cid = client_id(run.day, sym, "entry")
    order = {"symbol": sym, "side": "buy", "type": "limit", "limit_price": f"{limit:.2f}",
             "qty": f"{qty:.6f}", "time_in_force": "day", "client_order_id": cid}
    # Persist the intent (and its deterministic ID) BEFORE submitting: if the submit
    # call fails or times out after Alpaca accepted it, every later run reconciles
    # this ID and treats an unknown outcome as possibly filled, never as flat.
    run.save(phase="entry_submitted", entry_cid=cid, entry_submitted_at=run.deps.clock().isoformat(),
             entry_limit=limit, planned_qty=qty, signal_bar=signal_bar.ts.isoformat(),
             signal_close=signal_bar.close)
    run.note(f"{_tag(run)}ENTRY {sym}: buy {qty:g} sh, limit {limit:.2f} (signal {signal_bar.ts:%H:%M} close "
             f"{signal_bar.close:.2f} > OR high {s['or_high']:.2f}); stop {s['or_low']:.2f}; "
             f"max planned loss ${cfg.loss_limit:g}")
    def recheck_entry_gate() -> None:
        # Run after the broker's client-ID lookup, immediately before sending.
        reason = run.deps.kill_switch()
        if reason:
            raise EntrySubmitBlocked(f"kill switch: {reason}")
        now = run.deps.clock()
        if not run.minute <= now < run.minute + timedelta(minutes=1):
            raise EntrySubmitBlocked(f"entry minute {run.minute:%H:%M} New York already passed or has not started")

    try:
        res = run.submit_once(order, before_submit=recheck_entry_gate)
    except EntrySubmitBlocked as exc:
        # No POST was attempted, unlike a broker error with unknown outcome.
        run.save(phase="done", outcome="entry_not_sent", unsent_entry_cid=cid,
                 entry_cid=None, entry_submitted_at=None, block_reason=str(exc))
        run.problem(f"entry for {sym} not sent: {exc}", category="entry_refused")
        return {"status": "blocked_before_submit", "reason": str(exc)}
    except AlpacaError as exc:
        run.problem(f"entry submit for {sym} failed with an error ({exc}); Alpaca may still have accepted "
                    f"it. Reconciling {cid} every minute; exits and the flat check treat it as possibly filled.", category="entry_uncertain")
        return {"status": "entry_unknown"}
    run.save(entry_order_id=res.get("id"))
    for _ in range(10):  # usually fills at once; protect it in the same run if so
        o = run.order_by_cid(cid) or res
        if _status(o) == "filled":
            break
        run.deps.sleep(1.0)
    return _manage_entry(run) | {"status": "entry_submitted"}


def _record_fill(run: Run, entry: dict | None) -> float:
    s = run.state
    filled = float((entry or {}).get("filled_qty") or 0)
    if filled > float(s.get("filled_qty") or 0):
        run.save(filled_qty=filled, avg_entry=float(entry.get("filled_avg_price") or s.get("entry_limit")))
        run.note(f"{_tag(run)}FILLED {s['symbol']}: {filled:g} sh at {run.state['avg_entry']:.2f}")
    return filled


def _place_stop(run: Run, qty: float) -> dict:
    s = run.state
    sym = s["symbol"]
    stop = math.floor(s["or_low"] * 100) / 100
    last = run.deps.data.get_bars([sym], "1Min", run.minute - timedelta(minutes=3), run.minute).get(sym) or []
    if last and last[-1].close <= stop:
        return _exit_now(run, why=f"price {last[-1].close:.2f} already at/below the stop {stop:.2f}")
    cid = client_id(run.day, sym, "stop")
    res = run.submit_recorded("stop", {"symbol": sym, "side": "sell", "type": "stop", "stop_price": f"{stop:.2f}",
                                       "qty": f"{qty:.6f}", "time_in_force": "day", "client_order_id": cid},
                              phase="in_position", stop_price=stop)
    if res is None:
        return {"status": "stop_unknown"}
    run.save(stop_order_id=res.get("id"))
    status = _status(res)
    if status in DEAD_STATUSES:
        run.problem(f"stop order for {sym} was {status}; selling at market now", category="stop_failed")
        return _exit_now(run, why="stop order not accepted")
    return {"status": "in_position"}


def _exit_now(run: Run, why: str) -> dict:
    """Close this strategy's shares. Sells only once the entry and stop orders are
    confirmed terminal (cancelled, filled, expired...), so a market sell never
    competes with a working stop. If not confirmed: alert, sell nothing, retry later."""
    s = run.state
    sym = s["symbol"]
    if s.get("entry_cid") and run.order_by_cid(s["entry_cid"]) is None:
        return _entry_unknown(run)
    snap = run.ownership_snapshot()   # before cancelling anything
    if snap is None:
        run.save(exit_pending=why)
        run.problem(f"the strategy's own {sym} shares can't be confirmed (entry lookup failed); NOT cancelling "
                    "the stop or selling. The next monitor/exit run and the flat check retry.", category="position_unknown")
        return {"status": "unconfirmed_ownership"}
    ok_e, entry = run.cancel_confirmed(s.get("entry_cid"))
    ok_s, stop = run.cancel_confirmed(s.get("stop_cid"))
    if not (ok_e and ok_s):
        pending = [f"{c} ({'not visible' if o is None else _status(o)})"
                   for c, ok, o in ((s.get("entry_cid"), ok_e, entry), (s.get("stop_cid"), ok_s, stop)) if not ok]
        run.save(exit_pending=why)
        run.problem(f"could not confirm that {', '.join(pending)} is cancelled; NOT selling {sym} while it may "
                    "still be working. The next monitor/exit run and the flat check retry.", category="cancel_unknown")
        return {"status": "cancel_pending"}
    _record_fill(run, entry)
    qty = run.owned_qty(snap, stop)
    if qty <= 0:
        if stop is not None and _status(stop) == "filled":
            return _finish_stopped(run, stop)
        filled = float(run.state.get("filled_qty") or 0)
        run.save(phase="done", exit_pending=None,
                 outcome=run.state.get("outcome") or ("flat" if filled else "entry_unfilled"))
        return {"status": "flat"}
    cid = client_id(run.day, sym, "exit")
    res = run.submit_recorded("exit", {"symbol": sym, "side": "sell", "type": "market", "qty": f"{qty:.6f}",
                                       "time_in_force": "day", "client_order_id": cid},
                              phase="exiting", exit_pending=None, exit_reason=why)
    run.note(f"{_tag(run)}EXIT {sym}: sell {qty:g} sh at market ({why})")
    if res is None:
        return {"status": "exiting"}
    run.save(exit_order_id=res.get("id"))
    for _ in range(10):
        o = run.order_by_cid(cid) or res
        if _status(o) == "filled":
            return _finish_exit(run, o)
        run.deps.sleep(1.0)
    return {"status": "exiting"}


def _pnl_line(run: Run, exit_px: float) -> str:
    s = run.state
    q, e = float(s.get("filled_qty") or 0), float(s.get("avg_entry") or 0)
    return f"P&L about ${q * (exit_px - e):+.2f} before fees ({q:g} sh, {e:.2f} -> {exit_px:.2f})"


def _finish_stopped(run: Run, stop: dict) -> dict:
    px = float(stop.get("filled_avg_price") or 0)
    run.save(phase="done", outcome="stopped", exit_price=px, exit_pending=None)
    run.note(f"{_tag(run)}STOPPED OUT {run.state['symbol']} at {px:.2f}; {_pnl_line(run, px)}")
    return {"status": "stopped"}


def _finish_exit(run: Run, order: dict) -> dict:
    px = float(order.get("filled_avg_price") or 0)
    run.save(phase="done", outcome="exited", exit_price=px)
    run.note(f"{_tag(run)}EXITED {run.state['symbol']} at {px:.2f}; {_pnl_line(run, px)}")
    return {"status": "exited"}


def _manage_entry(run: Run) -> dict:
    s = run.state
    sym, cid = s["symbol"], s["entry_cid"]
    o = run.order_by_cid(cid)
    if o is None:
        return _entry_unknown(run)
    status = _status(o)
    if status == "filled":
        return _place_stop(run, _record_fill(run, o))
    submitted = datetime.fromisoformat(s["entry_submitted_at"])
    timed_out = run.deps.clock() - submitted >= run.cfg.entry_fill_timeout
    if status in OPEN_STATUSES and not timed_out:
        return {"status": "waiting_for_fill"}
    # Rejected/cancelled/expired, or still open after the timeout: final size only once terminal.
    ok, o = run.cancel_confirmed(cid)
    if not ok:
        run.problem(f"could not confirm that entry {cid} is cancelled; not sizing the stop yet (retrying next minute)", category="cancel_unknown")
        return {"status": "cancel_pending"}
    filled = _record_fill(run, o)
    if filled > 0:
        return _place_stop(run, filled)
    status = _status(o)
    if status in ("canceled", "cancelled") and timed_out:
        run.save(phase="done", outcome="entry_unfilled")
        run.note(f"entry limit for {sym} did not fill in {run.cfg.entry_fill_timeout}; cancelled, no trade today")
        return {"status": "entry_unfilled"}
    run.save(phase="done", outcome="entry_" + status)
    run.problem(f"entry order for {sym} was {status} with nothing filled; no trade today", category="entry_unfilled")
    return {"status": "entry_failed"}


def _entry_unknown(run: Run) -> dict:
    """The entry intent was saved but Alpaca doesn't show the order. Any shares in
    the symbol can't be proven to be the strategy's (they may come from other
    activity), so nothing is sold: alert when the held quantity changes, keep reconciling."""
    s = run.state
    sym, cid = s["symbol"], s["entry_cid"]
    held = run.held_qty(sym)
    key = f"{held:g}"
    if s.get("entry_unknown_alerted") != key:
        run.save(entry_unknown_alerted=key)
        run.problem(f"entry order {cid} is not visible at Alpaca; the account holds {held:g} {sym}. "
                    + ("These shares can't be proven to be the strategy's, so they are NOT sold or protected; "
                       "check the Alpaca paper dashboard. " if held > 0 else "")
                    + "No other entry today; reconciling every run.", category="entry_missing")
    return {"status": "entry_unknown", "held": held}


def _manage_position(run: Run) -> dict:
    s = run.state
    if not s.get("stop_cid"):
        return _place_stop(run, float(s["filled_qty"]))
    stop = run.recorded_order("stop")
    if stop is None:
        # Recorded but not visible: possibly still working. Never resubmit or sell over it.
        if not s.get("stop_unknown_alerted"):
            run.save(stop_unknown_alerted=True)
            run.problem(f"stop order {s['stop_cid']} is not visible at Alpaca; treating it as possibly working. "
                        "Not replacing it or selling; retrying every run.", category="stop_missing")
        return {"status": "stop_unknown"}
    status = _status(stop)
    if status == "filled":
        return _finish_stopped(run, stop)
    if status in DEAD_STATUSES:
        run.problem(f"stop order for {s['symbol']} is {status} while the position is open; selling at market", category="stop_failed")
        return _exit_now(run, why=f"stop order {status}")
    return {"status": "holding"}


def _check_exiting(run: Run) -> dict:
    s = run.state
    o = run.recorded_order("exit")
    if o and _status(o) == "filled":
        return _finish_exit(run, o)
    if o is None or _status(o) in DEAD_STATUSES:
        run.problem(f"exit order {s['exit_cid']} is {_status(o) if o else 'not visible'}; "
                    "the flat check will cancel, close and alert", category="exit_uncertain")
    return {"status": "exiting"}


def do_monitor(run: Run) -> dict:
    if run.minute >= run.exit_minute():
        return {"status": "after_exit_time"}  # half-days: the exit run takes over
    s = run.load()
    if s is None or s.get("phase") == "done":
        return {"status": "nothing_to_do" if s else "no_scan"}
    phase = s["phase"]
    if s.get("exit_pending") and phase in ("entry_submitted", "in_position"):
        return _exit_now(run, why=s["exit_pending"])
    if phase == "entry_submitted":
        return _manage_entry(run)
    if phase == "in_position":
        return _manage_position(run)
    if phase == "exiting":
        return _check_exiting(run)
    if phase != "watching":
        return {"status": phase}
    # Entry rule on completed bars only. The bar starting one minute before this
    # run's scheduled minute is the latest completed bar.
    sym = s["symbol"]
    latest = run.minute - timedelta(minutes=1)
    start = run.cfg.rule.or_end(run.day)
    if s.get("last_bar"):
        start = datetime.fromisoformat(s["last_bar"]) + timedelta(minutes=1)
    if start > latest:
        return {"status": "waiting"}
    bars = [b for b in run.minute_bars([sym], start, run.minute, need_last=latest).get(sym, []) if b.ts <= latest]
    for b in bars:
        state = signal_state(b, s["or_high"], run.day, run.cfg.rule)
        if state == "late":
            run.save(phase="done", outcome="no_entry_before_cutoff", last_bar=b.ts.isoformat())
            return {"status": "no_entry"}
        if state == "signal":
            if b.ts != latest:
                run.save(phase="done", outcome="missed_entry", last_bar=b.ts.isoformat())
                run.problem(f"{sym} signalled at {b.ts:%H:%M} but this run is at {run.minute:%H:%M}; "
                            "the backtest would have filled a minute after the signal, so no entry today", category="late_signal")
                return {"status": "missed_entry"}
            run.save(last_bar=b.ts.isoformat())
            return _enter(run, b)
    if bars:
        run.save(last_bar=bars[-1].ts.isoformat())
        if bars[-1].ts != latest:
            run.note(f"{sym}: minute {latest:%H:%M} not available yet")
    elif latest >= run.cfg.rule.entry_deadline(run.day):
        run.save(phase="done", outcome="no_entry_before_cutoff")
    return {"status": "watching"}


def do_exit(run: Run) -> dict:
    run.session_close()
    if run.minute != run.exit_minute():
        return {"status": "not_this_close"}
    s = run.load()
    if s is None:
        return {"status": "no_scan"}
    phase = s.get("phase")
    if phase in ("entry_submitted", "in_position"):
        return _exit_now(run, why="time exit before the close")
    if phase == "exiting":
        return _check_exiting(run)
    if phase == "watching":
        run.save(phase="done", outcome="no_signal")
    return {"status": "flat"}


def do_flat_check(run: Run) -> dict:
    run.session_close()
    close = at(run.day, session_close(run.day))
    if run.minute != close + timedelta(minutes=10):
        return {"status": "not_this_close"}
    s = run.load() or {}
    sym = s.get("symbol")
    if s.get("phase") == "done" and s.get("outcome") == "left_overnight":
        # An earlier delivery of this check already queued the overnight sale (exit or
        # flatten): never cancel it or add another.
        return {"status": "already_handled", "outcome": "left_overnight"}
    others = [p for p in run.deps.broker.get_positions() if p.get("symbol") != sym]
    if others:
        run.note("positions not opened by the intraday strategy (left untouched): "
                 + ", ".join(f"{p.get('symbol')} {p.get('qty')}" for p in others))
    if s.get("entry_cid") and s.get("phase") != "done" and run.order_by_cid(s["entry_cid"]) is None:
        # The strategy's own entry can't be seen: any shares can't be proven to be
        # its own, so sell nothing and cancel nothing (a recorded stop stays).
        held = run.held_qty(sym)
        if held > 0:
            run.deps.metric("FlatCheckExposure")
        run.save(phase="done", outcome="entry_unknown_position" if held > 0 else "entry_not_placed")
        run.problem(f"entry order {s['entry_cid']} is not visible at Alpaca; the account holds {held:g} {sym}. "
                    + ("Nothing was sold or cancelled (any recorded stop is left in place) because the shares "
                       "can't be proven to be the strategy's: check the Alpaca paper dashboard and close them "
                       "yourself if they are. " if held > 0 else "Recorded as not placed. ")
                    + "Check the Alpaca paper order history.", category="entry_missing")
        return {"status": "unknown_exposure" if held > 0 else "flat", "entry": "not_visible"}
    snap = run.ownership_snapshot()   # before cancelling anything
    if snap is None:
        run.deps.metric("FlatCheckExposure")
        run.problem(f"the strategy's own {sym} shares can't be confirmed (entry lookup failed); NOT cancelling the "
                    "stop or sending any sale. A later flat-check delivery retries; check the Alpaca paper dashboard.", category="position_unknown")
        return {"status": "unconfirmed_ownership"}
    stop_final = None
    prefix = f"{ORDER_PREFIX}-{run.day.isoformat()}-"
    cancelled, unconfirmed = [], []
    for o in run.deps.broker.list_open_orders():
        cid = str(o.get("client_order_id") or "")
        # Cancel working strategy orders (stop, entry), never the strategy's own sale (exit, flatten).
        if cid.startswith(prefix) and not cid.endswith(("-flatten", "-exit")) and _status(o) in OPEN_STATUSES:
            ok, latest = run.cancel_confirmed(cid)
            if cid == s.get("stop_cid"):
                stop_final = latest
            if ok:
                cancelled.append(cid)
            else:
                unconfirmed.append(f"{cid} ({'not visible' if latest is None else _status(latest)})")
    # The open-orders list can omit a working order: look the saved stop and entry up
    # by their IDs too, cancel them if still working, and confirm. A recorded order
    # Alpaca doesn't show may still be working: never sell over it.
    if not unconfirmed:
        for leg in ("stop", "entry"):
            cid = s.get(f"{leg}_cid")
            if not cid or cid in cancelled or any(u.startswith(cid) for u in unconfirmed):
                continue
            before = run.order_by_cid(cid)
            ok, o = run.cancel_confirmed(cid)
            if leg == "stop":
                stop_final = o
            if not ok:
                unconfirmed.append(f"{cid} ({'not visible' if o is None else _status(o)})")
            elif before is not None and _status(before) in OPEN_STATUSES:
                cancelled.append(cid)   # working but missing from the open-orders list
    if cancelled:
        run.problem(f"flat check cancelled {len(cancelled)} open strategy order(s): {', '.join(cancelled)}", category="flat_cancelled")
    if unconfirmed:
        run.deps.metric("FlatCheckExposure")
        run.problem(f"could not confirm that {', '.join(unconfirmed)} is no longer working; NOT sending a sale "
                    f"that could compete with it. Check {sym} orders and position in the Alpaca paper dashboard now.", category="cancel_unknown")
        return {"status": "cancel_pending", "unconfirmed": unconfirmed}
    # The strategy's recorded exit sale, looked up by its ID (the open-orders list
    # may omit it). If it is working, it IS the sale: never add another.
    exit_cid = s.get("exit_cid")
    if exit_cid and s.get("phase") in ("exiting", "done"):
        exit_order, resent = run.order_by_cid(exit_cid), False
        if exit_order is None and s.get("phase") == "exiting":
            # Lost 15:55 send (the stop is already cancelled). Recheck what the strategy
            # still holds before resending the identical order by its saved ID.
            remaining = run.owned_qty(snap, stop_final)
            saved_qty = float((s.get("exit_order") or {}).get("qty") or 0)
            if remaining <= 0:
                run.save(phase="done", outcome="flat")
                run.note(f"exit {exit_cid} never became visible, but the strategy holds no {sym} now "
                         "(closed elsewhere?); nothing resent")
                return {"status": "flat", "exit": "not_resent"}
            if saved_qty > remaining + 1e-9:
                run.deps.metric("FlatCheckExposure")
                run.problem(f"exit {exit_cid} is not visible and only {remaining:g} of its {saved_qty:g} {sym} are "
                            "still held; NOT resending a stale sale or sending another. Close the remaining "
                            "shares in the Alpaca paper dashboard.", category="exit_uncertain")
                return {"status": "stale_exit", "symbol": sym, "qty": remaining}
            exit_order = run.recorded_order("exit")   # identical order; Alpaca rejects a duplicate ID
            if exit_order is None:
                run.deps.metric("FlatCheckExposure")
                run.problem(f"exit {exit_cid} is not visible and the resend was not confirmed (resend not "
                            "confirmed); NOT sending any other sale. A later flat-check delivery retries; "
                            f"check {sym} in the Alpaca paper dashboard.", category="exit_uncertain")
                return {"status": "cancel_pending", "unconfirmed": [f"{exit_cid} (not visible)"]}
            resent = True
            run.log("exit_resent", client_order_id=exit_cid, status=_status(exit_order))
        if exit_order is not None and _status(exit_order) in OPEN_STATUSES:
            held, _ = run.strategy_qty()
            sells = float(exit_order.get("qty") or 0) - float(exit_order.get("filled_qty") or 0)
            run.deps.metric("FlatCheckExposure")
            run.save(phase="done", outcome="left_overnight", exit_order_id=exit_order.get("id"))
            run.problem((f"the 15:55 exit sale {exit_cid} never reached Alpaca; resent it at the flat check"
                         if resent else f"exit sale {exit_cid} is still open after the close")
                        + f" (status {exit_order.get('status')}). {held:g} {sym} still held; the market is closed, "
                        "so it may fill at the next open. " + _manual_close_hint(exit_cid)
                        + (f". NOTE: it sells {sells:g} but the strategy holds only {held:g}"
                           if sells > held + 1e-9 else ""), category="overnight_exposure")
            return {"status": "exit_resent" if resent else "exit_queued", "symbol": sym, "qty": held}
    if s.get("entry_cid"):
        _record_fill(run, run.order_by_cid(s["entry_cid"]))
    if s.get("flatten_cid"):
        # An earlier delivery of this check recorded the sale. If Alpaca shows it, it is
        # the sale: never add another. If not, recheck what is left before resending.
        flat_cid = s["flatten_cid"]
        res = run.order_by_cid(flat_cid)
        if res is None:
            remaining = run.owned_qty(snap, stop_final)
            saved_qty = float((s.get("flatten_order") or {}).get("qty") or 0)
            if remaining <= 0:
                run.save(phase="done", outcome="flat")
                run.note(f"sale {flat_cid} never became visible, but the strategy holds no {sym} now "
                         "(closed elsewhere?); nothing resent")
                return {"status": "flat", "flatten": "not_resent"}
            if saved_qty > remaining + 1e-9:
                run.deps.metric("FlatCheckExposure")
                run.problem(f"sale {flat_cid} is not visible and only {remaining:g} of its {saved_qty:g} {sym} are "
                            "still held; NOT resending a stale sale or sending another. Close the remaining "
                            "shares in the Alpaca paper dashboard.", category="exit_uncertain")
                return {"status": "stale_flatten", "symbol": sym, "qty": remaining}
            res = run.recorded_order("flatten")   # identical order; Alpaca rejects a duplicate ID
            if res is None:
                run.deps.metric("FlatCheckExposure")
                run.problem(f"sale {flat_cid} for {sym} still can't be confirmed; NOT sending another. "
                            + _manual_close_hint(flat_cid), category="exit_uncertain")
                return {"status": "flatten_unknown"}
        run.save(phase="done", outcome="left_overnight", flatten_order_id=res.get("id"))
        return {"status": "flatten_submitted", "order_status": res.get("status")}
    exposure = run.owned_qty(snap, stop_final)
    if exposure > 0:
        cid = client_id(run.day, sym, "flatten")
        res = run.submit_recorded("flatten", {"symbol": sym, "side": "sell", "type": "market",
                                              "qty": f"{exposure:.6f}", "time_in_force": "day",
                                              "client_order_id": cid})
        run.deps.metric("FlatCheckExposure")
        if res is None:
            run.problem(f"{sym}: {exposure:g} sh still held after the close and the sale {cid} could not be "
                        "confirmed. " + _manual_close_hint(cid), category="overnight_exposure")
            return {"status": "flatten_unknown", "symbol": sym, "qty": exposure}
        run.save(phase="done", outcome="left_overnight", flatten_order_id=res.get("id"))
        run.problem(f"{sym}: {exposure:g} sh still held after the close. Submitted sale {cid} (status "
                    f"{res.get('status')}); the market is closed, so it may fill at the next open. "
                    + _manual_close_hint(cid), category="overnight_exposure")
        return {"status": "exposure", "symbol": sym, "qty": exposure}
    if s and s.get("phase") != "done":
        run.save(phase="done", outcome=s.get("outcome") or "flat")
    return {"status": "flat", "cancelled": cancelled}


def _manual_close_hint(cid: str) -> str:
    return (f"If you close the position by hand, first cancel the queued sale {cid} in the Alpaca paper "
            "dashboard and confirm it shows as cancelled, so it can't also fill.")


def do_missed_scan(run: Run) -> dict:
    if run.load() is not None:
        return {"status": "ok"}
    run.deps.metric("ScanMissing")
    run.problem(f"no 09:45 scan was recorded for {run.day}; no trade will be placed today. "
                "Check the worker's logs and the schedule delivery queue (do not replay old events).", category="missed_scan")
    return {"status": "missing"}


HANDLERS = {"scan": do_scan, "monitor": do_monitor, "exit": do_exit, "flat_check": do_flat_check,
            "missed_scan": do_missed_scan}


# --------------------------------------------------------------------------- entry point

def handle(event: Any, deps: Deps) -> dict:
    now = deps.clock()
    try:
        mode, sched = validate_event(event, now)
    except EventRejected as exc:
        deps.metric("EventRejected")
        if deps.failure_report is not None:
            deps.failure_report("unknown", "rejected_event", False)
        else:
            deps.notify("PaperPilot intraday: event rejected", [str(exc), "No action was taken."])
        return {"status": "rejected", "reason": str(exc)}
    run = Run(deps, mode, sched)
    if not is_session(run.day):
        return {"status": "not_session", "day": str(run.day)}
    # Cheap time gates before the lock, from the built-in NYSE calendar (the
    # handlers re-check the close against Alpaca's calendar).
    close = at(run.day, session_close(run.day))
    if mode == "exit" and run.minute != run.exit_minute():
        return {"mode": mode, "status": "not_this_close"}
    if mode == "flat_check" and run.minute != close + timedelta(minutes=10):
        return {"mode": mode, "status": "not_this_close"}
    if mode == "monitor" and run.minute >= run.exit_minute():
        return {"mode": mode, "status": "after_exit_time"}
    lock_wait = timedelta(seconds=8 if mode == "monitor" else 30)
    waited = timedelta(0)
    while not deps.store.acquire_lock(run.day, run.run_id, deps.clock(), LOCK_TTL):
        if waited >= lock_wait:
            if mode != "monitor":
                deps.metric("WorkerProblem")
                if deps.failure_report is not None:
                    deps.failure_report(mode, "lock_busy", mode in {"exit", "flat_check"})
                else:
                    deps.notify(f"PaperPilot intraday {mode} could not run",
                                [f"Another run held the session lock for {lock_wait.seconds}s at {run.minute:%H:%M}."])
            return {"status": "lock_busy"}
        deps.sleep(1.0)
        waited += timedelta(seconds=1)
    try:
        # Every run, before any broker read or change: this must be the configured
        # $500 Alpaca paper account (also re-checked right before an entry).
        run.check_account()
        result = HANDLERS[mode](run)
    except (PaperOnlyError, AlpacaError) as exc:
        run.problem(f"{type(exc).__name__}: {exc}", category="paper_only" if isinstance(exc, PaperOnlyError) else "broker")
        result = {"status": "error", "error": str(exc)}
    finally:
        deps.store.release_lock(run.day, run.run_id)
    if run.problems:
        deps.metric("WorkerProblem")
    if run.problems and deps.failure_report is not None:
        critical_categories = {"order_submit", "entry_uncertain", "stop_failed", "position_unknown",
                               "cancel_unknown", "entry_missing", "stop_missing", "exit_uncertain",
                               "overnight_exposure", "paper_only"}
        # Critical incidents get first use of the remaining invocation time.
        for category in sorted(run.problem_categories, key=lambda c: (c not in critical_categories, c)):
            deps.failure_report(mode, category, mode in {"exit", "flat_check"} or category in critical_categories)
    elif deps.failure_recover is not None and result.get("status") in {
        "picked", "no_pick", "flat", "exited", "stopped", "ok",
    }:
        # A quiet poll/no_scan/unknown exposure is NOT proof of recovery.
        deps.failure_recover(mode)
    if (run.problems and deps.failure_report is None) or (run.notes and not run.problems):
        subject = f"PaperPilot intraday {mode} {run.minute:%H:%M}: " + (
            "NEEDS ATTENTION" if run.problems else result.get("status", "ok"))
        deps.notify(subject, [f"Session {run.day} (Alpaca PAPER), run {run.run_id}", "",
                              *run.notes, *(f"PROBLEM: {p}" for p in run.problems)])
    deps.metric("RunCompleted")
    return {"mode": mode, "day": str(run.day), **result}


# --------------------------------------------------------------------------- in-memory store (tests, local)

class MemoryStore:
    def __init__(self):
        self.states: dict[date, dict] = {}
        self.audits: list[dict] = []
        self.locks: dict[date, tuple[str, datetime]] = {}

    def get_state(self, day: date) -> dict | None:
        s = self.states.get(day)
        return dict(s) if s else None

    def put_state(self, day: date, state: dict, expected_version: int) -> None:
        cur = self.states.get(day)
        if (cur or {}).get("version", 0) != expected_version:
            raise RuntimeError("state version conflict")
        self.states[day] = dict(state)

    def audit(self, day: date, run_id: str, event: str, **data) -> None:
        self.audits.append({"day": str(day), "run_id": run_id, "event": event, **data})

    def acquire_lock(self, day: date, owner: str, now: datetime, ttl: timedelta) -> bool:
        cur = self.locks.get(day)
        if cur and cur[0] != owner and cur[1] > now:
            return False
        self.locks[day] = (owner, now + ttl)
        return True

    def release_lock(self, day: date, owner: str) -> None:
        if self.locks.get(day, ("",))[0] == owner:
            del self.locks[day]
