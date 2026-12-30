"""Intraday engine tests: hand-built minute bars, no network, no broker."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from paperpilot.exchange_calendar import early_closes, session_close
from paperpilot.intraday import backtest as bt
from paperpilot.intraday.bars import BarError, MinuteBar, SymbolData, group_bars, load_symbol_csv, write_symbol_csv
from paperpilot.intraday.cli import main
from paperpilot.intraday.strategy import (
    RuleConfig, ScanConfig, candidates, fallback_scan, find_entry, opening_range, pick, pick_with_fallback,
)
from paperpilot.intraday.synthetic import synthetic_universe

NY = ZoneInfo("America/New_York")
RULE = RuleConfig()
ZERO = bt.Costs(bps=0.0, slippage=0.0, commission=0.0)
D = date(2026, 12, 16)  # Wednesday


def ts(d: date, hh: int, mm: int) -> datetime:
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=NY)


def flat_day(d: date, price=100.0, vol=1000.0, overrides=None) -> list[MinuteBar]:
    """A full session of flat bars; ``overrides`` maps (hh, mm) -> (o, h, l, c)."""
    overrides = overrides or {}
    out = []
    t = ts(d, 9, 30)
    end = datetime.combine(d, session_close(d), tzinfo=NY)
    while t < end:
        o, h, l, c = overrides.get((t.hour, t.minute), (price, price + 0.05, price - 0.05, price))
        out.append(MinuteBar(t, o, h, l, c, vol))
        t += timedelta(minutes=1)
    return out


def breakout_day(d: date, *, after=None, vol=1000.0):
    """OR 99.95..100.05; 10:00 closes at 100.50 (signal); 10:01 opens at 100.60 (fill)."""
    ov = {(10, 0): (100.0, 100.55, 99.98, 100.50), (10, 1): (100.60, 100.70, 100.55, 100.65)}
    ov.update(after or {})
    bars = flat_day(d, vol=vol, overrides=ov)
    # after the fill, hold 100.65 unless overridden
    return [b if b.ts <= ts(d, 10, 1) or (b.ts.hour, b.ts.minute) in (after or {})
            else MinuteBar(b.ts, 100.65, 100.70, 100.60, 100.65, b.volume) for b in bars]


# --------------------------------------------------------------------------- calendar

def test_early_closes_match_nyse():
    assert date(2026, 11, 27) in early_closes(2026) and date(2026, 12, 24) in early_closes(2026)
    assert date(2025, 7, 3) in early_closes(2025) and date(2024, 7, 3) in early_closes(2024)
    assert date(2026, 7, 3) not in early_closes(2026)    # observed Independence Day (holiday)
    assert date(2021, 12, 24) not in early_closes(2021)  # observed Christmas (holiday)
    assert date(2022, 12, 23) not in early_closes(2022)
    assert session_close(date(2026, 11, 27)) == time(13, 0)
    assert session_close(D) == time(16, 0)


# --------------------------------------------------------------------------- bars

def test_load_drops_extended_hours_and_converts_utc(tmp_path):
    f = tmp_path / "SPY.csv"
    f.write_text("# REAL minute bars. Source: test\nTimestamp,Open,High,Low,Close,Volume\n"
                 "2026-12-16T14:29:00Z,1,1,1,1,5\n"      # 09:29 New York: pre-market, dropped
                 "2026-12-16T14:30:00Z,1,2,0.5,1.5,10\n"  # 09:30
                 "2026-12-16T20:59:00Z,1,1,1,1,5\n"      # 15:59
                 "2026-12-16T21:00:00Z,1,1,1,1,5\n")     # 16:00 after-hours, dropped
    data = load_symbol_csv(f)
    assert data.symbol == "SPY" and not data.synthetic
    assert [b.ts for b in data.days[D]] == [ts(D, 9, 30), ts(D, 15, 59)]
    # summer time: 13:30Z is 09:30 New York
    f.write_text("Timestamp,Open,High,Low,Close,Volume\n2026-07-01T13:30:00Z,1,1,1,1,1\n")
    assert load_symbol_csv(f).days[date(2026, 7, 1)][0].ts == ts(date(2026, 7, 1), 9, 30)


def test_load_rejects_bad_data(tmp_path):
    f = tmp_path / "X.csv"
    bad = {
        "holiday": "2026-12-25T15:00:00Z,1,1,1,1,1\n",
        "order": "2026-12-16T15:01:00Z,1,1,1,1,1\n2026-12-16T15:00:00Z,1,1,1,1,1\n",
        "hilo": "2026-12-16T15:00:00Z,1,0.9,0.8,1,1\n",
        "naive": "2026-12-16T10:00:00,1,1,1,1,1\n",
    }
    for rows in bad.values():
        f.write_text("Timestamp,Open,High,Low,Close,Volume\n" + rows)
        with pytest.raises(BarError):
            load_symbol_csv(f)


def test_early_close_day_keeps_only_bars_before_13(tmp_path):
    half = date(2026, 11, 27)
    data = group_bars("SPY", flat_day(half) + [MinuteBar(ts(half, 13, 0), 1, 1, 1, 1, 1)])
    assert data.days[half][-1].ts == ts(half, 12, 59)


def test_csv_round_trip_and_synthetic_flag(tmp_path):
    data = synthetic_universe(date(2026, 12, 14), date(2026, 12, 16), {"SPY": 600.0})["SPY"]
    write_symbol_csv(tmp_path / "SPY.csv", data, "SYNTHETIC minute bars")
    back = load_symbol_csv(tmp_path / "SPY.csv")
    assert back.synthetic and back.dates == data.dates
    assert len(back.days[D]) == 390 and abs(back.days[D][5].close - data.days[D][5].close) < 1e-3


# --------------------------------------------------------------------------- entry rule

def test_signal_fills_at_next_bar_open_never_the_signal_close():
    bars = breakout_day(D)
    sig = find_entry("SPY", bars, D, RULE)
    assert sig.signal_ts == ts(D, 10, 0) and sig.signal_close == 100.50
    assert bars[sig.fill_index].ts == ts(D, 10, 1)
    t = bt.simulate_trade(sig, bars, RULE, 500.0, 25.0, ZERO)
    assert t.entry_ts == ts(D, 10, 1) and t.entry_price == 100.60 != sig.signal_close
    assert t.entry_ts > t.signal_ts


def test_no_entry_inside_the_opening_range_or_after_last_entry():
    # a close above the range high at 09:40 is inside the OR and is part of it, not a signal
    bars = flat_day(D, overrides={(9, 40): (100, 101, 100, 101)})
    assert find_entry("SPY", bars, D, RULE) is None
    late = flat_day(D, overrides={(12, 0): (100, 100.5, 100, 100.5)})
    assert find_entry("SPY", late, D, RULE) is None
    assert find_entry("SPY", late, D, replace(RULE, last_entry=time(12, 1))) is not None


def test_no_opening_bar_means_no_trade():
    bars = flat_day(D)[1:]
    assert opening_range(bars, D, RULE) is None and find_entry("SPY", bars, D, RULE) is None


def test_stop_exit_and_gap_through_stop():
    bars = breakout_day(D, after={(10, 30): (100.65, 100.65, 99.80, 99.85)})
    t = bt.simulate_trade(find_entry("SPY", bars, D, RULE), bars, RULE, 500.0, 25.0, ZERO)
    assert t.reason == "stop" and t.exit_price == 99.95 and t.exit_ts == ts(D, 10, 30)
    gap = breakout_day(D, after={(10, 30): (99.50, 99.60, 99.40, 99.45)})
    t = bt.simulate_trade(find_entry("SPY", gap, D, RULE), gap, RULE, 500.0, 25.0, ZERO)
    assert t.reason == "stop" and t.exit_price == 99.50  # opened below the stop


def test_target_and_conservative_same_bar_rule():
    rule = replace(RULE, target_r=1.0)  # risk 100.60 - 99.95 = 0.65 -> target 101.25
    bars = breakout_day(D, after={(11, 0): (100.65, 101.30, 100.60, 101.0)})
    t = bt.simulate_trade(find_entry("SPY", bars, D, rule), bars, rule, 500.0, 25.0, ZERO)
    assert t.reason == "target" and t.exit_price == pytest.approx(101.25)
    both = breakout_day(D, after={(11, 0): (100.65, 101.30, 99.90, 101.0)})
    t = bt.simulate_trade(find_entry("SPY", both, D, rule), both, rule, 500.0, 25.0, ZERO)
    assert t.reason == "stop"


def test_time_exit_before_the_close_and_on_half_days():
    t = bt.simulate_trade(find_entry("SPY", breakout_day(D), D, RULE), breakout_day(D), RULE, 500.0, 25.0, ZERO)
    assert t.reason == "time" and t.exit_ts == ts(D, 15, 55)
    half = date(2026, 11, 27)
    bars = breakout_day(half)
    t = bt.simulate_trade(find_entry("SPY", bars, half, RULE), bars, RULE, 500.0, 25.0, ZERO)
    assert t.reason == "time" and t.exit_ts == ts(half, 12, 55)


def test_never_holds_overnight():
    uni = synthetic_universe(date(2026, 10, 1), date(2026, 12, 18))
    dates = uni["SPY"].dates[20:]
    r = bt.run_orb(uni, dates, name="x", rule=RULE, scan=ScanConfig(), capital=500, costs=bt.Costs(),
                   loss_limit=25)
    assert r.trades
    for t in r.trades:
        assert t.exit_ts.date() == t.entry_ts.date() == t.day
        assert t.exit_ts < datetime.combine(t.day, session_close(t.day), tzinfo=NY)


# --------------------------------------------------------------------------- sizing + account

def test_stop_out_loses_at_most_the_loss_limit_with_costs():
    costs = bt.Costs(bps=1.0, slippage=0.02, commission=0.5)
    bars = breakout_day(D, after={(10, 30): (100.65, 100.65, 99.80, 99.85)})
    for limit in (10.0, 25.0, 50.0):
        t = bt.simulate_trade(find_entry("SPY", bars, D, RULE), bars, RULE, 100_000.0, limit, costs)
        assert -limit - 1e-9 <= t.pnl < -limit * 0.95


def test_position_is_capped_by_settled_cash():
    shares = bt.size_position(100.0, 99.99, 500.0, 25.0, ZERO)  # tiny risk would allow 2500 shares
    assert shares == pytest.approx(5.0)
    assert bt.size_position(100.0, 99.0, 500.0, 25.0, ZERO, whole_shares=True) == 5
    assert bt.size_position(100.0, 100.0, 500.0, 25.0, ZERO) == 0.0  # entry at the stop: no trade


def test_only_settled_cash_can_buy(monkeypatch):
    d1, d2, d3 = date(2026, 12, 15), date(2026, 12, 16), date(2026, 12, 17)
    spy = SymbolData("SPY", {d: breakout_day(d) for d in (d1, d2, d3)})
    kw = dict(name="x", rule=RULE, scan=ScanConfig(), capital=500.0, costs=ZERO, loss_limit=1_000.0, symbol="SPY")
    # T+1: day 1's sale settles on day 2, so every day can trade with the whole account.
    r = bt.run_orb({"SPY": spy}, [d1, d2, d3], **kw)
    assert [t.day for t in r.trades] == [d1, d2, d3]
    assert r.trades[1].shares * r.trades[1].entry_price == pytest.approx(r.equity[0][1])
    # If proceeds took two sessions to settle, day 2 would have no settled cash and could not trade.
    monkeypatch.setattr(bt, "next_session", lambda d, extra=(): d + timedelta(days=2))
    r = bt.run_orb({"SPY": spy}, [d1, d2, d3], **kw)
    assert [t.day for t in r.trades] == [d1, d3]


def test_settlement_skips_weekends_and_holidays():
    assert bt.next_session(date(2026, 12, 18)) == date(2026, 12, 21)   # Fri -> Mon
    assert bt.next_session(date(2026, 11, 25)) == date(2026, 11, 27)   # Thanksgiving


def test_doubled_costs_lower_returns_without_moving_trades():
    uni = synthetic_universe(date(2026, 9, 1), date(2026, 12, 18))
    dates = uni["SPY"].dates[20:]
    kw = dict(rule=RULE, scan=ScanConfig(), capital=500, loss_limit=25, symbol="SPY")
    base = bt.run_orb(uni, dates, name="b", costs=bt.Costs(), **kw)
    stress = bt.run_orb(uni, dates, name="s", costs=bt.Costs().scaled(2), **kw)
    assert [t.entry_ts for t in base.trades] == [t.entry_ts for t in stress.trades]
    assert stress.final_value < base.final_value


# --------------------------------------------------------------------------- scanner

def _scan_universe():
    days = [date(2026, 11, 30) + timedelta(days=i) for i in range(21)]
    days = [d for d in days if d.weekday() < 5][:12]
    today = days[-1]
    uni = {}
    for sym, today_vol in (("SPY", 1000.0), ("AAA", 5000.0), ("BBB", 2500.0)):
        dd = {d: flat_day(d, price=100.0, vol=1_000_000.0) for d in days[:-1]}
        dd[today] = flat_day(today, price=100.0, vol=1_000_000.0 * today_vol / 1000.0)
        uni[sym] = SymbolData(sym, dd)
    return uni, today


def test_scanner_picks_highest_relative_opening_volume():
    uni, today = _scan_universe()
    c = candidates(uni, today, RULE, ScanConfig())
    assert [x.symbol for x in c] == ["AAA", "BBB"] and c[0].rel_volume == pytest.approx(5.0)
    assert pick(uni, today, RULE, ScanConfig(min_rel_volume=6.0)) is None  # nothing qualifies -> skip day


def test_scanner_ignores_bars_after_0945_and_later_sessions():
    uni, today = _scan_universe()
    before = pick(uni, today, RULE, ScanConfig()).symbol
    # BBB trades enormous volume from 09:45 on, and a later session exists: the 09:45 pick is unchanged.
    bbb = uni["BBB"].days[today]
    uni["BBB"].days[today] = [b if b.ts < ts(today, 9, 45) else replace(b, volume=1e12) for b in bbb]
    uni["BBB"].days[today + timedelta(days=3)] = flat_day(today + timedelta(days=3), vol=1e12)
    uni["BBB"].cache.clear()
    assert pick(uni, today, RULE, ScanConfig()).symbol == before == "AAA"


def test_scanner_filters_price_liquidity_and_gap():
    uni, today = _scan_universe()
    assert pick(uni, today, RULE, ScanConfig(min_dollar_volume=1e15)) is None
    assert pick(uni, today, RULE, ScanConfig(min_price=1_000.0)) is None
    assert pick(uni, today, RULE, ScanConfig(min_gap=0.01)) is None  # flat open: no gap
    assert pick(uni, today, RULE, ScanConfig(min_history=50)) is None


def test_fallback_scan_drops_only_the_volume_and_gap_minimums():
    scan = ScanConfig(min_rel_volume=6.0, min_gap=0.01)
    loose = fallback_scan(scan)
    assert loose.min_rel_volume == 0.0 and loose.min_gap == float("-inf")
    assert (loose.lookback, loose.min_history, loose.min_price, loose.min_dollar_volume) == (
        scan.lookback, scan.min_history, scan.min_price, scan.min_dollar_volume)
    assert scan.min_rel_volume == 6.0   # the strict config is unchanged


def test_pick_with_fallback_prefers_strict_then_takes_the_top_ranked():
    uni, today = _scan_universe()
    assert pick_with_fallback(uni, today, RULE, ScanConfig(), True)[1] == "strict"
    strict_none = ScanConfig(min_rel_volume=6.0)
    assert pick_with_fallback(uni, today, RULE, strict_none, False) == (None, None)
    c, kind = pick_with_fallback(uni, today, RULE, strict_none, True)
    assert (c.symbol, kind) == ("AAA", "fallback")        # same ranking: highest relative volume
    c, kind = pick_with_fallback(uni, today, RULE, ScanConfig(min_gap=0.01), True)
    assert (c.symbol, kind) == ("AAA", "fallback")        # gap minimum dropped too
    # liquidity and history filters still apply to the fallback
    assert pick_with_fallback(uni, today, RULE, ScanConfig(min_rel_volume=6.0, min_dollar_volume=1e15), True) == (None, None)
    assert pick_with_fallback(uni, today, RULE, ScanConfig(min_rel_volume=6.0, min_history=50), True) == (None, None)


def test_backtest_fallback_keeps_strict_trades_and_tags_the_rest():
    uni = synthetic_universe(date(2026, 8, 3), date(2026, 12, 18))
    dates = uni["SPY"].dates[20:]
    kw = dict(rule=RULE, scan=ScanConfig(), capital=500, costs=bt.Costs(), loss_limit=25)
    strict = bt.run_orb(uni, dates, name="s", **kw)
    both = bt.run_orb(uni, dates, name="f", fallback=True, **kw)
    assert all(t.pick_type == "strict" for t in strict.trades)
    kinds = both.by_pick_type()
    assert kinds["strict"]["picks"] == strict.picks and kinds["fallback"]["picks"] > 0
    assert both.picks == kinds["strict"]["picks"] + kinds["fallback"]["picks"] > strict.picks
    assert kinds["strict"]["trades"] + kinds["fallback"]["trades"] == len(both.trades)
    # every strict-pick day trades the same symbol on the same day as the strict-only account
    strict_days = {(t.day, t.symbol) for t in strict.trades}
    assert strict_days <= {(t.day, t.symbol) for t in both.trades if t.pick_type == "strict"}
    for t in both.trades:
        assert t.exit_ts.date() == t.entry_ts.date() == t.day


# --------------------------------------------------------------------------- periods + CLI

def test_held_out_period_cannot_change_in_sample_results():
    uni = synthetic_universe(date(2026, 8, 3), date(2026, 12, 18))
    ins, test = bt.split_periods(bt.trading_dates(uni), 20)
    assert ins.dates[-1] < test.dates[0]
    kw = dict(rule=RULE, scan=ScanConfig(), capital=500, costs=bt.Costs(), stress_factor=2, loss_limit=25)
    before = bt.run_period(uni, ins, **kw).results["base"]["scanner ORB"].final_value
    for sym, v in uni.items():
        for d in test.dates:
            v.days[d] = [replace(b, open=b.open * 3, high=b.high * 3, low=b.low * 3, close=b.close * 3,
                                 volume=b.volume * 50) for b in v.days[d]]
        v.cache.clear()
    after = bt.run_period(uni, ins, **kw).results["base"]["scanner ORB"].final_value
    assert before == after


def test_split_needs_history_and_both_periods():
    dates = [date(2026, 12, 1) + timedelta(days=i) for i in range(10)]
    with pytest.raises(ValueError):
        bt.split_periods(dates, 20)
    with pytest.raises(ValueError):
        bt.split_periods(dates, 2, test_start=date(2027, 1, 1))


def test_cli_synthetic_demo_and_json(capsys):
    assert main(["--synthetic"]) == 0
    out = capsys.readouterr().out
    assert "SYNTHETIC MINUTE BARS" in out and "scanner ORB" in out and "SPY buy and hold" in out
    assert "HELD-OUT TEST" in out and "2x costs" in out
    assert main(["--synthetic", "--json", "--loss-limit", "10"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["meta"]["synthetic"] is True and data["meta"]["loss_limit"] == 10
    trades = data["periods"][1]["scenarios"]["base"]["scanner ORB"]["trade_list"]
    assert all(t["entry"] > t["signal"] and t["entry"][:10] == t["exit"][:10] for t in trades)


def test_cli_fallback_adds_a_separate_account(capsys):
    assert main(["--synthetic"]) == 0
    assert "scanner+fallback" not in capsys.readouterr().out
    assert main(["--synthetic", "--fallback"]) == 0
    out = capsys.readouterr().out
    assert "scanner+fallback" in out and "fallback picks" in out and "strict picks" in out
    assert main(["--synthetic", "--fallback", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    acct = data["periods"][1]["scenarios"]["base"]["scanner+fallback"]
    assert data["meta"]["fallback"] is True and set(acct["by_pick_type"]) <= {"strict", "fallback"}
    assert {t["pick_type"] for t in acct["trade_list"]} <= {"strict", "fallback"}
    strict = data["periods"][1]["scenarios"]["base"]["scanner ORB"]
    assert all(t["pick_type"] == "strict" for t in strict["trade_list"])


def test_cli_missing_data_points_to_downloader(tmp_path, capsys):
    assert main([str(tmp_path)]) == 2
    assert "download_minute_bars.py" in capsys.readouterr().err


# --------------------------------------------------------------------------- early exit (backtest only)

def test_early_exit_sells_at_the_next_open_after_a_close_back_inside_the_range():
    # OR high 100.05; 10:20 closes at 100.00, back inside -> sell at 10:21's open
    bars = breakout_day(D, after={(10, 20): (100.40, 100.45, 99.98, 100.00),
                                  (10, 21): (100.02, 100.10, 99.99, 100.05)})
    sig = find_entry("SPY", bars, D, RULE)
    off = bt.simulate_trade(sig, bars, RULE, 500.0, 25.0, ZERO)
    on = bt.simulate_trade(sig, bars, RULE, 500.0, 25.0, ZERO, early_exit=True)
    assert off.reason == "time" and off.exit_ts == ts(D, 15, 55)  # default: unchanged
    assert on.reason == "early" and on.exit_ts == ts(D, 10, 21) and on.exit_price == 100.02
    assert (on.entry_ts, on.entry_price, on.shares) == (off.entry_ts, off.entry_price, off.shares)


def test_early_exit_closing_exactly_at_the_range_high_counts_as_back_inside():
    bars = breakout_day(D, after={(10, 20): (100.40, 100.45, 100.00, 100.05)})
    on = bt.simulate_trade(find_entry("SPY", bars, D, RULE), bars, RULE, 500.0, 25.0, ZERO, early_exit=True)
    assert on.reason == "early" and on.exit_ts == ts(D, 10, 21)


def test_early_exit_checks_the_fill_bar_too_and_charges_slippage():
    # the fill bar (10:01) itself closes at 100.04, inside the range -> out at 10:02's open
    bars = breakout_day(D, after={(10, 1): (100.60, 100.70, 100.00, 100.04),
                                  (10, 2): (100.03, 100.06, 100.00, 100.03)})
    costs = bt.Costs(bps=0.0, slippage=0.01, commission=0.0)
    on = bt.simulate_trade(find_entry("SPY", bars, D, RULE), bars, RULE, 500.0, 25.0, costs, early_exit=True)
    assert on.reason == "early" and on.exit_ts == ts(D, 10, 2)
    assert on.exit_price == pytest.approx(100.02) and on.slippage_cost == pytest.approx(2 * on.shares * 0.01)


def test_early_exit_flags_a_fill_after_a_gap_in_the_data():
    bars = breakout_day(D, after={(10, 20): (100.40, 100.45, 99.98, 100.00)})
    gapped = [b for b in bars if b.ts not in (ts(D, 10, 21), ts(D, 10, 22))]  # 10:21 and 10:22 missing
    on = bt.simulate_trade(find_entry("SPY", gapped, D, RULE), gapped, RULE, 500.0, 25.0, ZERO, early_exit=True)
    assert on.reason == "early" and on.exit_ts == ts(D, 10, 23) and on.fill_gap
    on = bt.simulate_trade(find_entry("SPY", bars, D, RULE), bars, RULE, 500.0, 25.0, ZERO, early_exit=True)
    assert on.exit_ts == ts(D, 10, 21) and not on.fill_gap


def test_early_exit_never_overrides_the_stop_or_the_time_exit():
    # the bar that closes back inside also touches the stop: the stop wins, in that bar
    bars = breakout_day(D, after={(10, 20): (100.40, 100.45, 99.90, 100.00)})
    on = bt.simulate_trade(find_entry("SPY", bars, D, RULE), bars, RULE, 500.0, 25.0, ZERO, early_exit=True)
    assert on.reason == "stop" and on.exit_ts == ts(D, 10, 20) and on.exit_price == 99.95
    # a close back inside at 15:54 leaves at 15:55 as the time exit, not as an early exit
    late = breakout_day(D, after={(15, 54): (100.40, 100.45, 99.98, 100.00)})
    on = bt.simulate_trade(find_entry("SPY", late, D, RULE), late, RULE, 500.0, 25.0, ZERO, early_exit=True)
    assert on.reason == "time" and on.exit_ts == ts(D, 15, 55)
    # holding above the range all day: identical to today's exit
    t = bt.simulate_trade(find_entry("SPY", breakout_day(D), D, RULE), breakout_day(D), RULE, 500.0, 25.0, ZERO,
                          early_exit=True)
    assert t.reason == "time"


def test_run_period_early_exit_uses_the_same_entries_and_compares_them():
    uni = synthetic_universe(date(2026, 8, 3), date(2026, 12, 18))
    ins, _ = bt.split_periods(bt.trading_dates(uni), 20)
    kw = dict(rule=RULE, scan=ScanConfig(), capital=500, costs=bt.Costs(), stress_factor=2, loss_limit=25)
    plain = bt.run_period(uni, ins, **kw)
    rep = bt.run_period(uni, ins, fallback=True, early_exit=True, **kw)
    assert plain.exit_comparison == {} and "scanner ORB early exit" not in plain.results["base"]
    for scen in ("base", "2x costs"):
        accts = rep.results[scen]
        assert set(rep.exit_comparison[scen]) == {"scanner ORB", "scanner+fallback"}
        # the accounts without the early exit are exactly as before
        assert accts["scanner ORB"].final_value == plain.results[scen]["scanner ORB"].final_value
        for name in ("scanner ORB", "scanner+fallback"):
            today, early = accts[name], accts[name + bt.EARLY_SUFFIX]
            assert [(t.day, t.symbol, t.entry_ts, t.pick_type) for t in today.trades] == \
                   [(t.day, t.symbol, t.entry_ts, t.pick_type) for t in early.trades]
            c = rep.exit_comparison[scen][name]
            assert c["matched"] == len(today.trades) and c["only_today"] == c["only_early"] == 0
            assert c["changed"] == sum(t.reason == "early" for t in early.trades) > 0
            assert c["today"]["pnl"] == pytest.approx(sum(t.pnl for t in today.trades))
            assert c["early"]["pnl"] == pytest.approx(sum(t.pnl for t in early.trades))
            assert c["early"]["minutes_held"] < c["today"]["minutes_held"]
            # size-free figures don't depend on how settled cash sized each account's trades
            assert c["today"]["per_share"] == pytest.approx(sum(t.exit_price - t.entry_price for t in today.trades))
            assert c["early"]["return_per_entry"] == pytest.approx(
                sum(t.exit_price / t.entry_price - 1 for t in early.trades))
            assert 0 <= c["same_size"] <= c["matched"] and c["early_fill_gaps"] == 0  # synthetic: no gaps
    assert rep.results["2x costs"]["scanner ORB"].fees > rep.results["base"]["scanner ORB"].fees


def test_cli_early_exit_adds_twins_and_a_comparison(capsys):
    assert main(["--synthetic"]) == 0
    assert "early exit" not in capsys.readouterr().out
    assert main(["--synthetic", "--early-exit"]) == 0
    out = capsys.readouterr().out
    assert "scanner ORB early exit" in out and "today's exit vs early exit on the same" in out
    assert main(["--synthetic", "--early-exit", "--fallback", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["meta"]["early_exit"] is True
    per = data["periods"][1]
    assert set(per["exit_comparison"]["2x costs"]) == {"scanner ORB", "scanner+fallback"}
    reasons = {t["reason"] for t in per["scenarios"]["base"]["scanner ORB early exit"]["trade_list"]}
    assert "early" in reasons
    assert main(["--synthetic", "--json"]) == 0
    assert "exit_comparison" not in json.loads(capsys.readouterr().out)["periods"][0]
