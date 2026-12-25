"""PP-5 live intraday worker: every path runs against fakes (no network, no AWS, no Alpaca)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

import pytest

from paperpilot.alpaca import AlpacaError
from paperpilot.exchange_calendar import is_session, session_close
from paperpilot.intraday import live
from paperpilot.intraday.backtest import Costs, size_position
from paperpilot.intraday.bars import MinuteBar, at
from paperpilot.intraday.strategy import RuleConfig, ScanConfig, find_entry

DAY = date(2026, 12, 22)        # Tuesday, regular close
HALF = date(2026, 12, 24)       # Thursday, 13:00 close
SYMS = ("SPY", "NVDA")


def utc(d: date, hh: int, mm: int, ss: int = 0) -> datetime:
    return at(d, time(hh, mm, ss)).astimezone(timezone.utc)


def event(mode: str, d: date, hh: int, mm: int, workflow: str = live.WORKFLOW) -> dict:
    return {"workflow": workflow, "mode": mode,
            "scheduled_at": utc(d, hh, mm).isoformat().replace("+00:00", "Z")}


# --------------------------------------------------------------------------- fakes

def prior_sessions(d: date, n: int) -> list[date]:
    out = []
    while len(out) < n:
        d -= timedelta(days=1)
        if is_session(d):
            out.append(d)
    return out


class FakeData:
    """15-minute history and 1-minute bars for the day; only bars that have *started*
    before the clock (minus one minute, i.e. completed) are served."""

    def __init__(self, clock, day: date, or_vol: dict, bars_after: dict, hist_or_vol: float = 100_000.0):
        self.clock, self.day = clock, day
        self.minute: dict[str, list[MinuteBar]] = {}
        self.hist: dict[str, list[MinuteBar]] = {}
        self.calls = []
        for sym in SYMS:
            px = 100.0 if sym == "SPY" else 50.0
            h = []
            for d in prior_sessions(day, 25):
                t = at(d, time(9, 30))
                while t.time() < session_close(d):
                    v = hist_or_vol if t.time() == time(9, 30) else 500_000.0
                    h.append(MinuteBar(t, px, px + 0.1, px - 0.1, px, v))
                    t += timedelta(minutes=15)
            self.hist[sym] = h
            m = []
            # opening range 09:30-09:44: range px-0.5 .. px+0.5, total volume or_vol[sym]
            for i in range(15):
                t = at(day, time(9, 30)) + timedelta(minutes=i)
                m.append(MinuteBar(t, px + 0.05, px + 0.5 if i == 3 else px + 0.2,
                                   px - 0.5 if i == 7 else px - 0.2, px, or_vol[sym] / 15))
            # after the range: closes given per minute from 09:45, defaulting to px
            closes = bars_after.get(sym, [])
            t = at(day, time(9, 45))
            close_t = at(day, session_close(day))
            k = 0
            while t < close_t:
                c = closes[k] if k < len(closes) else (closes[-1] if closes else px)
                m.append(MinuteBar(t, c, c + 0.05, c - 0.05, c, 10_000.0))
                t += timedelta(minutes=1)
                k += 1
            self.minute[sym] = m

    def get_bars(self, symbols, timeframe, start, end):
        self.calls.append((tuple(symbols), timeframe, start, end))
        now = self.clock()
        src = self.minute if timeframe == "1Min" else self.hist
        width = timedelta(minutes=1 if timeframe == "1Min" else 15)
        return {s: [b for b in src.get(s, []) if start <= b.ts < end and b.ts + width <= now]
                for s in symbols}

    def bar(self, sym: str, hh: int, mm: int) -> MinuteBar:
        return next(b for b in self.minute[sym] if b.ts == at(self.day, time(hh, mm)))


class FakeBroker:
    def __init__(self, data: FakeData, fill="full", account="PA1234", stop_status="new"):
        self.data, self.fill, self.stop_status = data, fill, stop_status
        self.account = {"account_number": account, "cash": "500", "non_marginable_buying_power": "500",
                        "trading_blocked": False, "account_blocked": False}
        self.orders: dict[str, dict] = {}
        self.positions: dict[str, float] = {}
        self.submitted: list[dict] = []
        self.cancelled: list[str] = []
        self.calendar_close: str | None = None
        self.assets = {s: {"tradable": True, "fractionable": True} for s in SYMS}
        self.raise_after_submit = False      # accept the order, then the call errors (timeout)
        self.raise_before_submit = False     # the call errors and nothing reaches the broker
        self.hidden: set[str] = set()        # client IDs whose lookups 404 (not visible)
        self.sticky_cancel: set[str] = set() # cancel acknowledged, status never turns terminal
        self.lose_reply: set[str] = set()    # accept these client IDs, then the call errors
        self.drop_send: set[str] = set()     # these client IDs never reach the broker (call errors)
        self.market_closed = False           # market orders queue ("accepted") instead of filling
        self.unlisted: set[str] = set()      # visible by ID but missing from the open-orders list
        self.duplicates: list[str] = []

    # account / assets / calendar
    def get_account(self):
        return dict(self.account)

    def get_asset(self, symbol):
        return self.assets.get(symbol)

    def get_calendar(self, start, end):
        d = date.fromisoformat(start)
        if not is_session(d):
            return []
        return [{"date": start, "open": "09:30", "close": self.calendar_close or session_close(d).strftime("%H:%M")}]

    # positions
    def get_position(self, symbol):
        q = self.positions.get(symbol, 0)
        return {"symbol": symbol, "qty": str(q)} if q else None

    def get_positions(self):
        return [{"symbol": s, "qty": str(q)} for s, q in self.positions.items() if q]

    # orders
    def get_order_by_client_id(self, cid):
        if cid in self.hidden:
            return None
        o = self.orders.get(cid)
        return dict(o) if o else None

    def list_open_orders(self):
        return [dict(o) for o in self.orders.values()
                if o["status"] in live.OPEN_STATUSES and o["client_order_id"] not in self.unlisted]

    def submit_order(self, order):
        if order["client_order_id"] in self.orders:   # like Alpaca: client IDs are unique (HTTP 422)
            self.duplicates.append(order["client_order_id"])
            raise AlpacaError("POST /v2/orders failed: HTTP 422 (client_order_id must be unique)")
        if self.raise_before_submit or order["client_order_id"] in self.drop_send:
            raise AlpacaError("POST /v2/orders failed: timed out")
        self.submitted.append(order)
        o = dict(order, id=f"id-{len(self.orders)}", status="new", filled_qty="0", filled_avg_price=None)
        self.orders[order["client_order_id"]] = o
        sym, qty = order["symbol"], float(order["qty"])
        if order["side"] == "buy":
            fill = {"full": qty, "partial": round(qty / 2, 6), "none": 0.0, "reject": 0.0}[self.fill]
            if self.fill == "reject":
                o["status"] = "rejected"
            elif fill:
                self._fill(o, fill, float(order["limit_price"]))
        elif order["type"] == "market":
            if self.market_closed:
                o["status"] = "accepted"
            else:
                self._fill(o, qty, self.data.minute[sym][-1].close)
        elif order["type"] == "stop":
            o["status"] = self.stop_status
        if self.raise_after_submit or order["client_order_id"] in self.lose_reply:
            raise AlpacaError("POST /v2/orders failed: timed out")
        return dict(o)

    def _fill(self, o, qty, px):
        o["filled_qty"] = str(qty)
        o["filled_avg_price"] = str(px)
        o["status"] = "filled" if qty >= float(o["qty"]) else "partially_filled"
        sign = 1 if o["side"] == "buy" else -1
        self.positions[o["symbol"]] = round(self.positions.get(o["symbol"], 0) + sign * qty, 9)

    def trigger_stop(self, cid, px):
        o = self.orders[cid]
        self._fill(o, float(o["qty"]), px)

    def cancel_order(self, oid):
        for o in self.orders.values():
            if o["id"] == oid and o["status"] in live.OPEN_STATUSES:
                self.cancelled.append(o["client_order_id"])
                if o["client_order_id"] in self.sticky_cancel:
                    o["status"] = "pending_cancel"   # acknowledged, not terminal
                else:
                    o["status"] = "canceled"


class Clock:
    def __init__(self, t: datetime):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s: float):
        self.t += timedelta(seconds=s)


def make(day=DAY, or_vol=None, bars_after=None, fill="full", kill=None, account="PA1234",
         stop_status="new", config=None, hist_or_vol=100_000.0):
    clock = Clock(utc(day, 9, 45, 2))
    or_vol = or_vol or {"SPY": 300_000.0, "NVDA": 200_000.0}
    data = FakeData(clock, day, or_vol, bars_after or {}, hist_or_vol)
    broker = FakeBroker(data, fill=fill, account=account, stop_status=stop_status)
    alerts, metrics = [], []
    store = live.MemoryStore()
    cfg = config or live.WorkerConfig(watchlist=SYMS, data_wait=timedelta(seconds=4), expected_account="PA1234")
    deps = live.Deps(broker=broker, data=data, store=store, kill_switch=lambda: kill,
                     notify=lambda subj, lines: alerts.append((subj, lines)),
                     metric=metrics.append, clock=clock, sleep=clock.sleep, config=cfg)
    return deps, clock, broker, data, store, alerts, metrics


def run(deps, clock, mode, d, hh, mm, sec=2):
    clock.t = utc(d, hh, mm, sec)
    return live.handle(event(mode, d, hh, mm), deps)


# --------------------------------------------------------------------------- event validation

def test_rejects_unknown_workflow_mode_and_wrong_minutes_before_side_effects():
    deps, clock, broker, *_ , alerts, metrics = make()
    for ev in [None, {"workflow": "other", "mode": "scan", "scheduled_at": "x"},
               event("trade", DAY, 9, 45), event("scan", DAY, 9, 46), event("exit", DAY, 14, 0),
               event("flat_check", DAY, 16, 0), event("missed_scan", DAY, 10, 1), event("monitor", DAY, 15, 55),
               {"workflow": live.WORKFLOW, "mode": "scan", "scheduled_at": "2026-12-22T14:45:00"}]:
        clock.t = utc(DAY, 9, 45, 5)
        assert live.handle(ev, deps)["status"] == "rejected"
    assert broker.submitted == [] and deps.store.states == {}
    assert metrics.count("EventRejected") == 9


def test_rejects_stale_and_future_events():
    deps, clock, broker, *_ = make()
    clock.t = utc(DAY, 9, 47)
    assert live.handle(event("scan", DAY, 9, 45), deps)["status"] == "rejected"
    clock.t = utc(DAY, 9, 44)
    assert live.handle(event("scan", DAY, 9, 45), deps)["status"] == "rejected"
    assert deps.store.states == {}


def test_holiday_is_a_no_op():
    deps, clock, broker, *_ , alerts, _m = make()
    xmas = date(2026, 12, 25)
    clock.t = utc(xmas, 9, 45, 2)
    assert live.handle(event("scan", xmas, 9, 45), deps)["status"] == "not_session"
    assert alerts == [] and broker.submitted == []


# --------------------------------------------------------------------------- scan

def test_scan_picks_highest_relative_volume_and_places_no_order():
    deps, clock, broker, data, store, alerts, _ = make(or_vol={"SPY": 200_000.0, "NVDA": 400_000.0})
    res = run(deps, clock, "scan", DAY, 9, 45)
    assert res["status"] == "picked" and res["symbol"] == "NVDA"
    st = store.states[DAY]
    assert (st["or_high"], st["or_low"]) == (50.5, 49.5)
    assert broker.submitted == []
    # the scan never reads a bar at or after 09:45
    assert all(end <= at(DAY, time(9, 45)) for _, tf, _, end in data.calls)
    # a second scan (duplicate delivery) does nothing
    assert run(deps, clock, "scan", DAY, 9, 45, sec=20)["status"] == "already_scanned"


def test_scan_skips_non_fractionable_and_no_pick_is_recorded():
    deps, clock, broker, *_ , store, alerts, _ = make(or_vol={"SPY": 300_000.0, "NVDA": 400_000.0})
    broker.assets["NVDA"]["fractionable"] = False
    assert run(deps, clock, "scan", DAY, 9, 45)["symbol"] == "SPY"
    deps, clock, broker, *_ , store, alerts, _ = make(or_vol={"SPY": 100_000.0, "NVDA": 100_000.0})
    assert run(deps, clock, "scan", DAY, 9, 45)["status"] == "no_pick"
    assert store.states[DAY]["outcome"] == "no_pick"


def test_scan_refuses_when_alpaca_calendar_disagrees():
    deps, clock, broker, *_ , store, alerts, metrics = make()
    broker.calendar_close = "13:00"
    assert run(deps, clock, "scan", DAY, 9, 45)["status"] == "error"
    assert DAY not in store.states and "WorkerProblem" in metrics


def test_missed_scan_alerts_only_without_a_scan_record():
    deps, clock, broker, *_ , store, alerts, metrics = make()
    assert run(deps, clock, "missed_scan", DAY, 10, 0)["status"] == "missing"
    assert "ScanMissing" in metrics and "NEEDS ATTENTION" in alerts[-1][0]
    run(deps, clock, "scan", DAY, 9, 45)
    assert run(deps, clock, "missed_scan", DAY, 10, 0)["status"] == "ok"


# --------------------------------------------------------------------------- entry rule = backtest rule

def breakout(sym="SPY", at_minute=2, px=100.0, close=100.8):
    """closes from 09:45: flat, then a close above the OR high (px+0.5) at minute index ``at_minute``."""
    return {sym: [px] * at_minute + [close]}


def test_0945_bar_breakout_buys_at_0946_like_the_backtest():
    deps, clock, broker, data, store, alerts, _ = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    res = run(deps, clock, "monitor", DAY, 9, 46)
    assert res["status"] == "entry_submitted"
    entry = broker.submitted[0]
    assert entry["client_order_id"] == "paperpilot-intra-2026-12-22-SPY-entry"
    assert entry["type"] == "limit" and entry["time_in_force"] == "day"
    # same signal/fill minute as the backtest engine
    sig = find_entry("SPY", data.minute["SPY"], DAY, RuleConfig())
    assert sig.signal_ts == at(DAY, time(9, 45)) and data.minute["SPY"][sig.fill_index].ts == at(DAY, time(9, 46))
    # sizing: same function, limit price as the worst-case entry, stop at OR low
    qty = float(entry["qty"])
    limit = float(entry["limit_price"])
    assert limit == round(100.8 * 1.002, 2)
    assert qty == pytest.approx(size_position(limit, 99.5, 500 * (1 - live.CASH_BUFFER), 25, Costs()), abs=1e-6)
    assert qty * (limit - 99.49) <= 25.0
    # protected by a stop for the filled quantity
    stop = broker.orders["paperpilot-intra-2026-12-22-SPY-stop"]
    assert stop["type"] == "stop" and stop["stop_price"] == "99.50" and float(stop["qty"]) == qty
    assert store.states[DAY]["phase"] == "in_position"


def test_never_enters_from_a_forming_bar():
    # breakout on the 09:47 bar: the 09:47 run (bar still forming) must not buy
    deps, clock, broker, data, *_ = make(bars_after=breakout(at_minute=2))
    run(deps, clock, "scan", DAY, 9, 45)
    assert run(deps, clock, "monitor", DAY, 9, 46)["status"] == "watching"
    assert run(deps, clock, "monitor", DAY, 9, 47)["status"] == "watching"
    assert broker.submitted == []
    assert run(deps, clock, "monitor", DAY, 9, 48)["status"] == "entry_submitted"
    sig = find_entry("SPY", data.minute["SPY"], DAY, RuleConfig())
    assert data.minute["SPY"][sig.fill_index].ts == at(DAY, time(9, 48))


def test_missed_signal_minute_is_not_chased():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=2))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    # 09:47 and 09:48 deliveries lost; at 09:49 the signal bar (09:47) is two minutes old
    assert run(deps, clock, "monitor", DAY, 9, 49)["status"] == "missed_entry"
    assert broker.submitted == [] and store.states[DAY]["outcome"] == "missed_entry"
    assert "NEEDS ATTENTION" in alerts[-1][0]


def test_no_entry_after_noon_cutoff():
    # first close above the high is the 12:00 bar
    n = (12 - 9) * 60 - 45
    deps, clock, broker, *_ , store, _a, _m = make(bars_after=breakout(at_minute=n))
    run(deps, clock, "scan", DAY, 9, 45)
    assert run(deps, clock, "monitor", DAY, 12, 1)["status"] == "no_entry"
    assert broker.submitted == [] and store.states[DAY]["outcome"] == "no_entry_before_cutoff"


def test_kill_switch_blocks_entry_only():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0), kill="kill switch is 'on'")
    run(deps, clock, "scan", DAY, 9, 45)
    assert run(deps, clock, "monitor", DAY, 9, 46)["status"] == "blocked"
    assert broker.submitted == [] and store.states[DAY]["outcome"] == "blocked"
    assert "BLOCKED" in "\n".join(alerts[-1][1])


def test_refuses_live_or_wrong_account_on_every_mode():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0), account="123456")
    run(deps, clock, "scan", DAY, 9, 45)
    assert run(deps, clock, "monitor", DAY, 9, 46)["status"] == "error"
    assert broker.submitted == []
    cfg = live.WorkerConfig(watchlist=SYMS, expected_account="PA999", data_wait=timedelta(seconds=4))
    # (the account is checked at the start of every run, so even the scan refuses)
    deps, clock, broker, *_ = make(bars_after=breakout(at_minute=0), config=cfg)
    run(deps, clock, "scan", DAY, 9, 45)
    assert run(deps, clock, "monitor", DAY, 9, 46)["status"] == "error"
    assert broker.submitted == []


def test_existing_position_in_symbol_blocks_entry():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0))
    broker.positions["SPY"] = 2.0
    run(deps, clock, "scan", DAY, 9, 45)
    assert run(deps, clock, "monitor", DAY, 9, 46)["status"] == "refused"
    assert broker.submitted == []


# --------------------------------------------------------------------------- fills, stop, exits

def test_partial_fill_is_cancelled_and_stop_sized_to_filled():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0), fill="partial")
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    assert store.states[DAY]["phase"] == "entry_submitted"
    run(deps, clock, "monitor", DAY, 9, 47)
    assert run(deps, clock, "monitor", DAY, 9, 48)["status"] == "in_position"
    entry = broker.orders["paperpilot-intra-2026-12-22-SPY-entry"]
    assert entry["status"] == "canceled"
    stop = broker.orders["paperpilot-intra-2026-12-22-SPY-stop"]
    assert float(stop["qty"]) == float(entry["filled_qty"])


def test_unfilled_entry_is_cancelled_after_timeout_and_rejected_entry_alerts():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0), fill="none")
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    run(deps, clock, "monitor", DAY, 9, 47)
    assert run(deps, clock, "monitor", DAY, 9, 48)["status"] == "entry_unfilled"
    assert broker.positions == {} and store.states[DAY]["phase"] == "done"
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0), fill="reject")
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    assert store.states[DAY]["outcome"] == "entry_rejected"
    assert "NEEDS ATTENTION" in alerts[-1][0]


def test_rejected_stop_sells_at_once():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0), stop_status="rejected")
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    assert broker.positions["SPY"] == 0
    assert "paperpilot-intra-2026-12-22-SPY-exit" in broker.orders
    assert store.states[DAY]["outcome"] == "exited"


def test_stop_fill_is_recorded_and_nothing_more_happens():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.trigger_stop("paperpilot-intra-2026-12-22-SPY-stop", 99.48)
    assert run(deps, clock, "monitor", DAY, 10, 30)["status"] == "stopped"
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "flat"
    assert run(deps, clock, "flat_check", DAY, 16, 10)["status"] == "flat"
    assert [o["client_order_id"].rsplit("-", 1)[1] for o in broker.submitted] == ["entry", "stop"]


def test_time_exit_cancels_stop_then_sells_only_strategy_shares():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.positions["NVDA"] = 3.0  # someone else's exposure
    assert run(deps, clock, "exit", DAY, 12, 55)["status"] == "not_this_close"
    res = run(deps, clock, "exit", DAY, 15, 55)
    assert res["status"] == "exited"
    assert broker.orders["paperpilot-intra-2026-12-22-SPY-stop"]["status"] == "canceled"
    assert broker.positions["SPY"] == 0 and broker.positions["NVDA"] == 3.0
    assert store.states[DAY]["outcome"] == "exited"
    # duplicate exit delivery: no second order
    n = len(broker.submitted)
    run(deps, clock, "exit", DAY, 15, 55, sec=40)
    assert len(broker.submitted) == n


def test_half_day_exits_at_1255_and_monitor_stops():
    deps, clock, broker, *_ , store, alerts, _ = make(day=HALF, bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", HALF, 9, 45)
    run(deps, clock, "monitor", HALF, 9, 46)
    assert run(deps, clock, "monitor", HALF, 12, 55)["status"] == "after_exit_time"
    assert run(deps, clock, "exit", HALF, 12, 55)["status"] == "exited"
    assert run(deps, clock, "exit", HALF, 15, 55)["status"] == "not_this_close"
    assert run(deps, clock, "flat_check", HALF, 16, 10)["status"] == "not_this_close"
    assert run(deps, clock, "flat_check", HALF, 13, 10)["status"] == "flat"


def test_flat_check_cancels_closes_and_alerts_on_leftover_exposure():
    deps, clock, broker, *_ , store, alerts, metrics = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    # the 15:55 exit never arrived; strategy still holds shares and an open stop
    broker.positions["AAPL"] = 1.0
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert res["status"] == "exposure"
    assert "paperpilot-intra-2026-12-22-SPY-stop" in broker.cancelled
    flat = broker.orders["paperpilot-intra-2026-12-22-SPY-flatten"]
    assert flat["side"] == "sell" and flat["symbol"] == "SPY"
    assert broker.positions["AAPL"] == 1.0  # never touched
    assert "FlatCheckExposure" in metrics
    body = "\n".join(alerts[-1][1])
    assert "NEEDS ATTENTION" in alerts[-1][0] and "AAPL" in body and "left untouched" in body


def test_flat_check_never_sells_shares_it_did_not_buy():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    run(deps, clock, "exit", DAY, 15, 55)
    broker.positions["SPY"] = 5.0  # bought later by something else
    assert run(deps, clock, "flat_check", DAY, 16, 10)["status"] == "flat"
    assert "paperpilot-intra-2026-12-22-SPY-flatten" not in broker.orders


def test_overlapping_run_waits_for_the_lock():
    deps, clock, broker, *_ , store, alerts, metrics = make()
    store.acquire_lock(DAY, "other", utc(DAY, 10, 0), live.LOCK_TTL)
    clock.t = utc(DAY, 10, 0, 2)
    assert live.handle(event("missed_scan", DAY, 10, 0), deps)["status"] == "lock_busy"
    assert "WorkerProblem" in metrics
    # a monitor gives up quietly; the next minute's monitor tries again
    clock.t = utc(DAY, 10, 0, 2)
    assert live.handle(event("monitor", DAY, 10, 0), deps)["status"] == "lock_busy"


def test_config_guards():
    with pytest.raises(ValueError):
        live.WorkerConfig(loss_limit=0, expected_account="PA1")
    with pytest.raises(ValueError):
        live.WorkerConfig(rule=RuleConfig(target_r=2), expected_account="PA1")
    with pytest.raises(ValueError):
        live.WorkerConfig(watchlist=("QQQ",), expected_account="PA1")


def test_market_data_client_pages_converts_and_never_leaks_keys(monkeypatch):
    from paperpilot.alpaca import Credentials
    from paperpilot.intraday.market_data import AlpacaDataClient

    pages = [
        {"bars": {"SPY": [{"t": "2026-12-22T14:30:00Z", "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 10}]},
         "next_page_token": "p2"},
        {"bars": {"SPY": [{"t": "2026-12-22T14:31:00Z", "o": 1.5, "h": 2, "l": 1, "c": 1.8, "v": 5},
                          {"t": "2026-12-22T14:32:00Z", "o": 1.5, "h": 2, "l": 1, "c": 1.8, "v": 5}]},
         "next_page_token": None},
    ]
    seen = []
    client = AlpacaDataClient(Credentials("KEYID", "SECRET"))
    monkeypatch.setattr(client, "_get", lambda q: (seen.append(dict(q)), pages[len(seen) - 1])[1])
    out = client.get_bars(["SPY"], "1Min", utc(DAY, 9, 30), utc(DAY, 9, 32))
    assert [b.ts.time() for b in out["SPY"]] == [time(9, 30), time(9, 31)]   # end is exclusive
    assert seen[1]["page_token"] == "p2" and seen[0]["feed"] == "iex"
    assert "SECRET" not in repr(client.__dict__.get("_opener"))
    with pytest.raises(AlpacaError):
        AlpacaDataClient(Credentials("k", "s"), feed="live")


# --------------------------------------------------------------------------- review fixes (PR #10)

ENTRY = "paperpilot-intra-2026-12-22-SPY-entry"
STOP = "paperpilot-intra-2026-12-22-SPY-stop"
EXIT = "paperpilot-intra-2026-12-22-SPY-exit"
FLAT = "paperpilot-intra-2026-12-22-SPY-flatten"


def test_entry_filled_then_submit_errors_is_recovered_and_protected_without_duplicate():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    broker.raise_after_submit = True
    assert run(deps, clock, "monitor", DAY, 9, 46)["status"] == "entry_unknown"
    broker.raise_after_submit = False
    st = store.states[DAY]
    assert st["phase"] == "entry_submitted" and st["entry_cid"] == ENTRY  # saved before the submit
    assert run(deps, clock, "monitor", DAY, 9, 47)["status"] == "in_position"
    assert float(broker.orders[STOP]["qty"]) == float(broker.orders[ENTRY]["filled_qty"])
    assert [o["client_order_id"] for o in broker.submitted].count(ENTRY) == 1


def test_lost_entry_ack_is_closed_by_exit_even_without_monitor_runs():
    # Dot's case: fill, raise, no monitor until the close; must not be called flat.
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    broker.raise_after_submit = True
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.raise_after_submit = False
    held = broker.positions["SPY"]
    assert held > 0
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "exited"
    assert float(broker.orders[EXIT]["qty"]) == pytest.approx(held) and broker.positions["SPY"] == 0
    assert run(deps, clock, "flat_check", DAY, 16, 10)["status"] == "flat"


def test_invisible_entry_with_position_is_alerted_not_sold_and_not_called_flat():
    # The fill can't be tied to the strategy, so the shares are never sold blind.
    deps, clock, broker, *_ , store, alerts, metrics = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    broker.raise_after_submit = True
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.raise_after_submit = False
    broker.hidden.add(ENTRY)          # lookups keep failing to see it
    held = broker.positions["SPY"]
    assert run(deps, clock, "monitor", DAY, 9, 47)["status"] == "entry_unknown"
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "entry_unknown"
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert res["status"] == "unknown_exposure"
    assert store.states[DAY]["outcome"] == "entry_unknown_position"
    assert broker.positions["SPY"] == pytest.approx(held)
    assert [o["client_order_id"] for o in broker.submitted] == [ENTRY]   # no sell, no duplicate
    assert "FlatCheckExposure" in metrics and "can't be proven" in "\n".join(alerts[-1][1])


def test_buy_that_never_reached_alpaca_never_sells_shares_from_elsewhere():
    deps, clock, broker, *_ , store, alerts, metrics = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    broker.raise_before_submit = True
    assert run(deps, clock, "monitor", DAY, 9, 46)["status"] == "entry_unknown"
    broker.raise_before_submit = False
    broker.positions["SPY"] = 5.0     # other activity (e.g. the daily bot) buys SPY later
    assert run(deps, clock, "monitor", DAY, 10, 0)["status"] == "entry_unknown"
    assert "NEEDS ATTENTION" in alerts[-1][0] and "NOT sold" in "\n".join(alerts[-1][1])
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "entry_unknown"
    assert run(deps, clock, "flat_check", DAY, 16, 10)["status"] == "unknown_exposure"
    assert broker.submitted == [] and broker.cancelled == [] and broker.positions["SPY"] == 5.0


def test_entry_that_never_reached_alpaca_stays_unknown_until_flat_check():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    broker.raise_before_submit = True
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.raise_before_submit = False
    n_alerts = len(alerts)
    assert run(deps, clock, "monitor", DAY, 9, 47)["status"] == "entry_unknown"
    assert run(deps, clock, "monitor", DAY, 9, 48)["status"] == "entry_unknown"
    assert len(alerts) == n_alerts + 1            # alerted once, not every minute
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "entry_unknown"
    assert store.states[DAY]["phase"] == "entry_submitted"   # never recorded as flat
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert res["entry"] == "not_visible" and store.states[DAY]["outcome"] == "entry_not_placed"
    assert broker.submitted == []
    assert "NEEDS ATTENTION" in alerts[-1][0]


def test_invisible_stop_is_treated_as_working_no_sell_no_second_stop():
    deps, clock, broker, *_ , store, alerts, metrics = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.hidden.add(STOP)                       # saved stop, lookup can't find it
    assert run(deps, clock, "monitor", DAY, 10, 0)["status"] == "stop_unknown"
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "cancel_pending"
    assert run(deps, clock, "flat_check", DAY, 16, 10)["status"] == "cancel_pending"
    assert [o["client_order_id"] for o in broker.submitted] == [ENTRY, STOP]   # no sell, no 2nd stop
    assert set(broker.duplicates) <= {STOP}   # a resend of the same ID is rejected by Alpaca, never doubled
    assert broker.orders[STOP]["status"] == "new"   # never assumed cancelled
    body = "\n".join(alerts[-1][1])
    assert "NEEDS ATTENTION" in alerts[-1][0] and "not visible" in body
    assert "FlatCheckExposure" in metrics
    # once it is visible again (and cancellable), the flat check closes the position
    broker.hidden.discard(STOP)
    assert run(deps, clock, "flat_check", DAY, 16, 10, sec=30)["status"] == "exposure"
    assert broker.positions["SPY"] == 0


def test_exit_does_not_sell_while_stop_cancel_is_unconfirmed():
    deps, clock, broker, *_ , store, alerts, metrics = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.sticky_cancel.add(STOP)
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "cancel_pending"
    assert STOP in broker.cancelled and EXIT not in broker.orders
    assert "NEEDS ATTENTION" in alerts[-1][0]
    # flat check: still unconfirmed -> no competing sale, alert
    assert run(deps, clock, "flat_check", DAY, 16, 10)["status"] == "cancel_pending"
    assert FLAT not in broker.orders and EXIT not in broker.orders
    assert "FlatCheckExposure" in metrics


def test_flat_check_sells_once_the_unconfirmed_stop_turns_terminal():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.sticky_cancel.add(STOP)
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "cancel_pending"
    assert store.states[DAY]["exit_pending"]
    broker.orders[STOP]["status"] = "canceled"   # the broker finally confirms
    assert run(deps, clock, "flat_check", DAY, 16, 10)["status"] == "exposure"
    assert broker.positions["SPY"] == 0 and FLAT in broker.orders


def test_monitor_retries_a_pending_exit_and_sells_only_after_confirmation():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.sticky_cancel.add(STOP)
    store.states[DAY]["exit_pending"] = "stop order expired"   # an earlier exit attempt was unconfirmed
    assert run(deps, clock, "monitor", DAY, 10, 0)["status"] == "cancel_pending"
    assert EXIT not in broker.orders
    broker.orders[STOP]["status"] = "canceled"
    assert run(deps, clock, "monitor", DAY, 10, 1)["status"] == "exited"
    assert broker.positions["SPY"] == 0


def test_dead_stop_triggers_immediate_exit():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.orders[STOP]["status"] = "expired"
    assert run(deps, clock, "monitor", DAY, 10, 0)["status"] == "exited"
    assert broker.positions["SPY"] == 0


def test_partial_fill_stop_not_sized_until_entry_cancel_confirmed():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0), fill="partial")
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.sticky_cancel.add(ENTRY)
    run(deps, clock, "monitor", DAY, 9, 47)
    assert run(deps, clock, "monitor", DAY, 9, 48)["status"] == "cancel_pending"
    assert STOP not in broker.orders
    broker.orders[ENTRY]["status"] = "canceled"
    assert run(deps, clock, "monitor", DAY, 9, 49)["status"] == "in_position"
    assert float(broker.orders[STOP]["qty"]) == float(broker.orders[ENTRY]["filled_qty"])


def test_wrong_account_blocks_exit_and_flat_check_mutations():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.account["account_number"] = "PA0THER"
    n = len(broker.submitted)
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "error"
    assert run(deps, clock, "flat_check", DAY, 16, 10)["status"] == "error"
    assert len(broker.submitted) == n and broker.cancelled == []
    assert "NEEDS ATTENTION" in alerts[-1][0]


def test_expected_account_is_required():
    with pytest.raises(ValueError):
        live.WorkerConfig()
    with pytest.raises(ValueError):
        live.WorkerConfig(expected_account="123")
    live.WorkerConfig(expected_account="PA3ABC")


# --------------------------------------------------------------------------- lost replies on every leg (5b3b4fb review)

def test_lost_stop_reply_is_reconciled_and_exit_cancels_it_before_selling():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    broker.lose_reply.add(STOP)
    run(deps, clock, "monitor", DAY, 9, 46)
    assert "Reconciling by client ID" in "\n".join(alerts[-1][1])
    st = store.states[DAY]
    assert st["stop_cid"] == STOP and st["phase"] == "in_position"     # saved before sending
    assert broker.orders[STOP]["status"] == "new"                       # Alpaca has it, working
    assert run(deps, clock, "monitor", DAY, 9, 47)["status"] == "holding"
    assert broker.duplicates == [] and [o["client_order_id"] for o in broker.submitted] == [ENTRY, STOP]


def test_lost_stop_reply_then_exit_never_sells_over_the_working_stop():
    # no monitor between the lost stop reply and the 15:55 exit
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    broker.lose_reply.add(STOP)
    run(deps, clock, "monitor", DAY, 9, 46)
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "exited"
    assert STOP in broker.cancelled and broker.orders[STOP]["status"] == "canceled"
    order = [o["client_order_id"] for o in broker.submitted]
    assert order == [ENTRY, STOP, EXIT] and broker.positions["SPY"] == 0
    # and while the stop's cancel is unconfirmed, the exit sells nothing
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    broker.lose_reply.add(STOP)
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.sticky_cancel.add(STOP)
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "cancel_pending"
    assert EXIT not in broker.orders


def test_lost_exit_reply_is_reconciled_without_a_second_sale():
    deps, clock, broker, *_ , store, alerts, _ = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.lose_reply.add(EXIT)
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "exiting"
    assert store.states[DAY]["exit_cid"] == EXIT and broker.positions["SPY"] == 0
    assert run(deps, clock, "exit", DAY, 15, 55, sec=40)["status"] == "exited"   # duplicate delivery reconciles
    assert run(deps, clock, "flat_check", DAY, 16, 10)["status"] == "flat"
    assert FLAT not in broker.orders and broker.duplicates == []


def test_invisible_exit_blocks_the_flat_check_sale():
    deps, clock, broker, *_ , store, alerts, metrics = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.lose_reply.add(EXIT)
    run(deps, clock, "exit", DAY, 15, 55)
    broker.hidden.add(EXIT)          # it filled, but lookups can't see it
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert res["status"] == "flat" and broker.positions["SPY"] == 0
    assert FLAT not in broker.orders and broker.duplicates == []


def test_invisible_working_exit_blocks_any_other_sale():
    deps, clock, broker, *_ , store, alerts, metrics = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.market_closed = True      # the exit stays working (accepted)
    broker.lose_reply.add(EXIT)
    run(deps, clock, "exit", DAY, 15, 55)
    broker.hidden.add(EXIT)
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert res["status"] == "cancel_pending" and FLAT not in broker.orders
    assert broker.duplicates == [EXIT]   # the resend was refused by Alpaca, never doubled
    assert "not visible" in "\n".join(alerts[-1][1])


def test_lost_flatten_reply_after_a_missed_exit_is_reconciled_not_doubled():
    deps, clock, broker, *_ , store, alerts, metrics = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    broker.lose_reply.add(FLAT)            # the 15:55 exit run never arrived
    assert run(deps, clock, "flat_check", DAY, 16, 10)["status"] == "flatten_unknown"
    assert store.states[DAY]["flatten_cid"] == FLAT and broker.orders[STOP]["status"] == "canceled"
    assert run(deps, clock, "flat_check", DAY, 16, 10, sec=40)["status"] == "flatten_submitted"
    assert store.states[DAY]["outcome"] == "left_overnight"
    assert [o["client_order_id"] for o in broker.submitted].count(FLAT) == 1
    assert broker.duplicates == [] and broker.positions["SPY"] == 0


def test_flat_check_with_invisible_entry_leaves_the_stop_in_place():
    # e.g. the exit run was missed and the entry lookup is failing at 16:10
    deps, clock, broker, *_ , store, alerts, metrics = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    held = broker.positions["SPY"]
    broker.hidden.add(ENTRY)
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert res["status"] == "unknown_exposure"
    assert broker.cancelled == [] and broker.orders[STOP]["status"] == "new"   # stop untouched
    assert broker.positions["SPY"] == pytest.approx(held) and FLAT not in broker.orders
    assert "FlatCheckExposure" in metrics and "left in place" in "\n".join(alerts[-1][1])


@pytest.mark.parametrize("guard_change", ["switch", "elapsed", "switch_read_elapsed"])
def test_entry_permission_is_rechecked_after_the_last_broker_read(monkeypatch, guard_change):
    from dataclasses import replace

    deps, clock, broker, _, store, _, _ = make(bars_after=breakout(at_minute=0))
    original_lookup = broker.get_order_by_client_id
    late_lookup = False

    def lookup(cid):
        nonlocal late_lookup
        result = original_lookup(cid)
        if cid.endswith("-entry") and not late_lookup:
            late_lookup = True
            if guard_change == "elapsed":
                clock.sleep(58)
        return result

    def switch():
        if late_lookup and guard_change == "switch":
            return "operator turned the switch on"
        if late_lookup and guard_change == "switch_read_elapsed":
            clock.sleep(58)
        return None

    deps = replace(deps, kill_switch=switch)
    monkeypatch.setattr(broker, "get_order_by_client_id", lookup)
    run(deps, clock, "scan", DAY, 9, 45)
    result = run(deps, clock, "monitor", DAY, 9, 46)
    assert late_lookup
    assert not broker.submitted
    assert result["status"] == "blocked_before_submit"
    assert store.states[DAY]["phase"] == "done"
    assert store.states[DAY]["entry_cid"] is None
    assert run(deps, clock, "flat_check", DAY, 16, 10)["status"] == "flat"
    assert not broker.submitted


# --------------------------------------------------------------------------- exit send lost after the stop was cancelled

def _exit_send_never_arrives():
    deps, clock, broker, *_ , store, alerts, metrics = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)
    held = broker.positions["SPY"]
    broker.drop_send.add(EXIT)
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "exiting"
    assert broker.orders[STOP]["status"] == "canceled" and EXIT not in broker.orders
    assert store.states[DAY]["phase"] == "exiting" and store.states[DAY]["exit_cid"] == EXIT
    broker.drop_send.clear()
    return deps, clock, broker, store, alerts, metrics, held


def test_flat_check_resends_a_lost_exit_by_its_id_after_hours():
    deps, clock, broker, store, alerts, metrics, held = _exit_send_never_arrives()
    broker.market_closed = True                 # 16:10: the resent sale queues for the next open
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert res["status"] == "exit_resent" and res["qty"] == pytest.approx(held)
    assert broker.orders[EXIT]["status"] == "accepted" and float(broker.orders[EXIT]["qty"]) == pytest.approx(held)
    assert FLAT not in broker.orders            # never a second sale on top of the exit
    assert store.states[DAY]["outcome"] == "left_overnight"
    assert "FlatCheckExposure" in metrics and "never reached Alpaca" in "\n".join(alerts[-1][1])
    # a duplicate delivery of the flat check adds nothing
    n = len(broker.submitted)
    run(deps, clock, "flat_check", DAY, 16, 10, sec=40)
    assert len(broker.submitted) == n and broker.duplicates == []


def test_flat_check_resent_exit_that_fills_leaves_the_day_flat():
    deps, clock, broker, store, alerts, metrics, held = _exit_send_never_arrives()
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert res["status"] == "flat" and broker.positions["SPY"] == 0
    assert [o["client_order_id"] for o in broker.submitted].count(EXIT) == 1 and FLAT not in broker.orders


def test_flat_check_alerts_if_the_lost_exit_still_cannot_be_sent():
    deps, clock, broker, store, alerts, metrics, held = _exit_send_never_arrives()
    broker.drop_send.add(EXIT)
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert res["status"] == "cancel_pending" and FLAT not in broker.orders
    assert "resend not confirmed" in "\n".join(alerts[-1][1]) and "FlatCheckExposure" in metrics



# --------------------------------------------------------------------------- d7b0d73 review: no second sale, no stale resend

def test_resent_exit_with_lost_reply_blocks_a_second_sale_even_if_unlisted():
    deps, clock, broker, store, alerts, metrics, held = _exit_send_never_arrives()
    broker.market_closed = True
    broker.lose_reply.add(EXIT)          # 16:10: Alpaca accepts the resend, reply lost
    assert run(deps, clock, "flat_check", DAY, 16, 10)["status"] == "cancel_pending"
    assert store.states[DAY]["phase"] == "exiting" and broker.orders[EXIT]["status"] == "accepted"
    broker.lose_reply.clear()
    broker.unlisted.add(EXIT)            # open by ID, but missing from the open-orders list
    res = run(deps, clock, "flat_check", DAY, 16, 10, sec=40)
    assert res["status"] == "exit_queued"
    assert FLAT not in broker.orders and broker.orders[EXIT]["status"] == "accepted"
    assert [o["client_order_id"] for o in broker.submitted].count(EXIT) == 1


def test_resent_exit_reply_lost_on_first_check_then_found_open_by_id():
    # The first 16:10 run sees the resend error (state stays "exiting"); the next finds it open by ID.
    deps, clock, broker, store, alerts, metrics, held = _exit_send_never_arrives()
    broker.market_closed = True
    broker.drop_send.add(EXIT)
    assert run(deps, clock, "flat_check", DAY, 16, 10)["status"] == "cancel_pending"
    broker.drop_send.clear()
    # Alpaca took a resend from somewhere (e.g. a retry); it is open but unlisted
    broker.submit_order(dict(store.states[DAY]["exit_order"]))
    broker.unlisted.add(EXIT)
    res = run(deps, clock, "flat_check", DAY, 16, 10, sec=40)
    assert res["status"] == "exit_queued" and FLAT not in broker.orders
    assert store.states[DAY]["outcome"] == "left_overnight"
    assert "may fill at the next open" in "\n".join(alerts[-1][1])


def test_lost_exit_not_resent_when_position_was_closed_by_hand():
    deps, clock, broker, store, alerts, metrics, held = _exit_send_never_arrives()
    broker.positions["SPY"] = 0.0        # closed manually before 16:10
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert res["status"] == "flat" and EXIT not in broker.orders and FLAT not in broker.orders
    assert store.states[DAY]["outcome"] == "flat"


def test_lost_exit_not_resent_unchanged_when_position_was_partly_closed():
    deps, clock, broker, store, alerts, metrics, held = _exit_send_never_arrives()
    broker.positions["SPY"] = round(held / 2, 6)
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert res["status"] == "stale_exit" and res["qty"] == pytest.approx(held / 2)
    assert EXIT not in broker.orders and FLAT not in broker.orders
    assert "NOT resending a stale sale" in "\n".join(alerts[-1][1]) and "FlatCheckExposure" in metrics


# --------------------------------------------------------------------------- 35e6353 review: stop by ID, unconfirmed ownership

def _missed_exit_day():
    deps, clock, broker, *_ , store, alerts, metrics = make(bars_after=breakout(at_minute=0))
    run(deps, clock, "scan", DAY, 9, 45)
    run(deps, clock, "monitor", DAY, 9, 46)      # in position, stop working; the 15:55 exit never runs
    return deps, clock, broker, store, alerts, metrics


def test_working_stop_missing_from_open_orders_is_cancelled_by_id_before_flatten():
    deps, clock, broker, store, alerts, metrics = _missed_exit_day()
    broker.unlisted.add(STOP)                    # visible by ID, missing from the list
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert res["status"] == "exposure"
    assert broker.orders[STOP]["status"] == "canceled" and STOP in broker.cancelled
    ids = [o["client_order_id"] for o in broker.submitted]
    assert ids == [ENTRY, STOP, FLAT]            # the sale went out only after the stop was cancelled
    assert STOP in "\n".join(alerts[-1][1])


def test_working_stop_missing_from_list_with_unconfirmed_cancel_blocks_any_sale():
    deps, clock, broker, store, alerts, metrics = _missed_exit_day()
    broker.unlisted.add(STOP)
    broker.sticky_cancel.add(STOP)
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert res["status"] == "cancel_pending" and FLAT not in broker.orders
    assert "pending_cancel" in "\n".join(alerts[-1][1]) and "FlatCheckExposure" in metrics


def _hide_entry_inside_strategy_qty(monkeypatch, broker):
    original = live.Run.strategy_qty

    def flaky(self):
        broker.hidden.add(ENTRY)                 # the later lookup comes back missing
        try:
            return original(self)
        finally:
            broker.hidden.discard(ENTRY)
    monkeypatch.setattr(live.Run, "strategy_qty", flaky)


def test_lost_exit_not_resent_when_ownership_lookup_fails(monkeypatch):
    deps, clock, broker, store, alerts, metrics, held = _exit_send_never_arrives()
    _hide_entry_inside_strategy_qty(monkeypatch, broker)
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert res["status"] == "unconfirmed_ownership"
    assert EXIT not in broker.orders and FLAT not in broker.orders and broker.duplicates == []
    assert "can't be confirmed" in "\n".join(alerts[-1][1]) and "FlatCheckExposure" in metrics


def test_flatten_not_sent_when_ownership_lookup_fails(monkeypatch):
    deps, clock, broker, store, alerts, metrics = _missed_exit_day()
    _hide_entry_inside_strategy_qty(monkeypatch, broker)
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert res["status"] == "unconfirmed_ownership" and FLAT not in broker.orders


def test_exit_does_not_sell_when_ownership_lookup_fails(monkeypatch):
    deps, clock, broker, store, alerts, metrics = _missed_exit_day()
    _hide_entry_inside_strategy_qty(monkeypatch, broker)
    res = run(deps, clock, "exit", DAY, 15, 55)
    assert res["status"] == "unconfirmed_ownership" and EXIT not in broker.orders
    assert store.states[DAY]["exit_pending"]


# --------------------------------------------------------------------------- 2bc366f review: flatten retry, stop kept until ownership confirmed

def test_flatten_retry_after_hand_close_sends_nothing():
    deps, clock, broker, store, alerts, metrics = _missed_exit_day()
    broker.drop_send.add(FLAT)                   # 16:10 flatten never reaches Alpaca
    assert run(deps, clock, "flat_check", DAY, 16, 10)["status"] == "flatten_unknown"
    assert "confirm it shows as cancelled" in "\n".join(alerts[-1][1])
    broker.drop_send.clear()
    broker.positions["SPY"] = 0.0                # closed by hand
    res = run(deps, clock, "flat_check", DAY, 16, 10, sec=40)   # the event is delivered again
    assert res["status"] == "flat" and FLAT not in broker.orders
    assert store.states[DAY]["outcome"] == "flat"


def test_flatten_retry_after_partial_hand_close_does_not_resend_stale_quantity():
    deps, clock, broker, store, alerts, metrics = _missed_exit_day()
    held = broker.positions["SPY"]
    broker.drop_send.add(FLAT)
    run(deps, clock, "flat_check", DAY, 16, 10)
    broker.drop_send.clear()
    broker.positions["SPY"] = round(held / 2, 6)
    res = run(deps, clock, "flat_check", DAY, 16, 10, sec=40)
    assert res["status"] == "stale_flatten" and FLAT not in broker.orders


def test_flatten_retry_with_unconfirmed_ownership_sends_nothing(monkeypatch):
    deps, clock, broker, store, alerts, metrics = _missed_exit_day()
    broker.drop_send.add(FLAT)
    run(deps, clock, "flat_check", DAY, 16, 10)
    broker.drop_send.clear()
    _hide_entry_inside_strategy_qty(monkeypatch, broker)
    res = run(deps, clock, "flat_check", DAY, 16, 10, sec=40)
    assert res["status"] == "unconfirmed_ownership" and FLAT not in broker.orders


def test_flat_check_keeps_the_working_stop_when_ownership_is_unconfirmed(monkeypatch):
    deps, clock, broker, store, alerts, metrics = _missed_exit_day()
    _hide_entry_inside_strategy_qty(monkeypatch, broker)
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert res["status"] == "unconfirmed_ownership"
    assert broker.orders[STOP]["status"] == "new" and broker.cancelled == []   # stop still protects
    assert FLAT not in broker.orders and "NOT cancelling the stop" in "\n".join(alerts[-1][1])


def test_exit_keeps_the_working_stop_when_ownership_is_unconfirmed(monkeypatch):
    deps, clock, broker, store, alerts, metrics = _missed_exit_day()
    _hide_entry_inside_strategy_qty(monkeypatch, broker)
    res = run(deps, clock, "exit", DAY, 15, 55)
    assert res["status"] == "unconfirmed_ownership"
    assert broker.orders[STOP]["status"] == "new" and broker.cancelled == [] and EXIT not in broker.orders


def _fail_ownership_after_first_check(monkeypatch, broker):
    original = live.Run.strategy_qty
    calls = {"n": 0}

    def flaky(self):
        calls["n"] += 1
        if calls["n"] > 1:                       # confirmed before the cancel, lookup fails after it
            broker.hidden.add(ENTRY)
        try:
            return original(self)
        finally:
            broker.hidden.discard(ENTRY)
    monkeypatch.setattr(live.Run, "strategy_qty", flaky)


def test_flat_check_never_leaves_neither_stop_nor_sale(monkeypatch):
    deps, clock, broker, store, alerts, metrics = _missed_exit_day()
    held = broker.positions["SPY"]
    _fail_ownership_after_first_check(monkeypatch, broker)
    res = run(deps, clock, "flat_check", DAY, 16, 10)
    assert broker.orders[STOP]["status"] == "canceled"
    assert res["status"] == "exposure" and float(broker.orders[FLAT]["qty"]) == pytest.approx(held)


def test_exit_never_leaves_neither_stop_nor_sale(monkeypatch):
    deps, clock, broker, store, alerts, metrics = _missed_exit_day()
    _fail_ownership_after_first_check(monkeypatch, broker)
    res = run(deps, clock, "exit", DAY, 15, 55)
    assert broker.orders[STOP]["status"] == "canceled"
    assert res["status"] == "exited" and broker.positions["SPY"] == 0


# --------------------------------------------------------------------------- fallback pick (daily paper trade)

def fallback_cfg(on=True):
    return live.WorkerConfig(watchlist=SYMS, data_wait=timedelta(seconds=4), expected_account="PA1234",
                             fallback_pick=on)


QUIET = {"SPY": 120_000.0, "NVDA": 110_000.0}   # relative volume 1.2 / 1.1: below the strict 1.5


def test_fallback_is_off_by_default_and_a_quiet_day_stays_no_pick():
    assert live.WorkerConfig(expected_account="PA1").fallback_pick is False
    deps, clock, broker, *_ , store, alerts, _ = make(or_vol=QUIET)
    assert run(deps, clock, "scan", DAY, 9, 45)["status"] == "no_pick"
    st = store.states[DAY]
    assert st["outcome"] == "no_pick" and "pick_type" not in st and "fallback_candidates" not in st


def test_fallback_takes_top_ranked_symbol_on_a_quiet_day_and_tags_it():
    deps, clock, broker, data, store, alerts, _ = make(or_vol=QUIET, config=fallback_cfg())
    res = run(deps, clock, "scan", DAY, 9, 45)
    assert res["status"] == "picked" and res["symbol"] == "SPY" and res["pick_type"] == "fallback"
    st = store.states[DAY]
    assert st["pick_type"] == "fallback" and st["phase"] == "watching"
    assert st["candidates"] == []   # nothing met the strict rules
    assert [c["symbol"] for c in st["fallback_candidates"]] == ["SPY", "NVDA"]
    assert (st["or_high"], st["or_low"]) == (100.5, 99.5)
    assert broker.submitted == []
    assert any("FALLBACK" in line for line in alerts[-1][1])


def test_strict_pick_wins_when_fallback_is_on():
    deps, clock, broker, *_ , store, alerts, _ = make(or_vol={"SPY": 200_000.0, "NVDA": 400_000.0},
                                                      config=fallback_cfg())
    res = run(deps, clock, "scan", DAY, 9, 45)
    assert res["symbol"] == "NVDA" and res["pick_type"] == "strict"
    st = store.states[DAY]
    assert st["pick_type"] == "strict" and "fallback_candidates" not in st
    assert not any("FALLBACK" in line for line in alerts[-1][1])


def test_fallback_skips_symbols_that_are_not_fractionable():
    deps, clock, broker, *_ , store, alerts, _ = make(or_vol=QUIET, config=fallback_cfg())
    broker.assets["SPY"]["fractionable"] = False
    res = run(deps, clock, "scan", DAY, 9, 45)
    assert res["symbol"] == "NVDA" and res["pick_type"] == "fallback"
    assert store.states[DAY]["skipped"]["SPY"].startswith("not tradable")


def test_fallback_still_needs_complete_data_or_records_no_pick():
    deps, clock, broker, data, store, alerts, _ = make(or_vol=QUIET, config=fallback_cfg())
    for sym in SYMS:   # no opening range at all for either symbol
        data.minute[sym] = [b for b in data.minute[sym] if b.ts >= at(DAY, time(9, 45))]
    assert run(deps, clock, "scan", DAY, 9, 45)["status"] == "no_pick"
    assert store.states[DAY]["outcome"] == "no_pick"
    assert any("not even for the looser fallback pick" in line for line in alerts[-1][1])


def test_fallback_trade_uses_the_same_entry_sizing_stop_and_exit_and_is_tagged():
    deps, clock, broker, data, store, alerts, _ = make(or_vol=QUIET, bars_after=breakout(at_minute=0),
                                                      config=fallback_cfg())
    run(deps, clock, "scan", DAY, 9, 45)
    assert run(deps, clock, "monitor", DAY, 9, 46)["status"] == "entry_submitted"
    entry = broker.submitted[0]
    assert entry["client_order_id"] == "paperpilot-intra-2026-12-22-SPY-entry"
    limit, qty = float(entry["limit_price"]), float(entry["qty"])
    assert qty == pytest.approx(size_position(limit, 99.5, 500 * (1 - live.CASH_BUFFER), 25, Costs()), abs=1e-6)
    assert broker.orders["paperpilot-intra-2026-12-22-SPY-stop"]["stop_price"] == "99.50"
    assert any(line.startswith("[FALLBACK] ENTRY SPY") for line in alerts[-1][1])
    # one trade a day: a second breakout later changes nothing
    assert run(deps, clock, "monitor", DAY, 10, 30)["status"] == "holding"
    assert run(deps, clock, "exit", DAY, 15, 55)["status"] == "exited"
    assert any(line.startswith("[FALLBACK] EXITED SPY") for line in alerts[-1][1])
    assert [o["side"] for o in broker.submitted] == ["buy", "sell", "sell"]
    tagged = [a for a in store.audits if a["event"] == "order_submitted"]
    assert len(tagged) == 3 and all(a["pick_type"] == "fallback" for a in tagged)
    assert store.states[DAY]["outcome"] == "exited" and store.states[DAY]["pick_type"] == "fallback"


def test_fallback_entry_is_still_blocked_by_the_kill_switch():
    deps, clock, broker, *_ = make(or_vol=QUIET, bars_after=breakout(at_minute=0), kill="on",
                                   config=fallback_cfg())
    run(deps, clock, "scan", DAY, 9, 45)
    assert run(deps, clock, "monitor", DAY, 9, 46)["status"] == "blocked"
    assert broker.submitted == []


def test_fallback_config_must_be_a_bool():
    with pytest.raises(ValueError):
        live.WorkerConfig(expected_account="PA1", fallback_pick="on")
