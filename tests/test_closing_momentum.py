"""SPY closing-hour momentum v2 backtest, on hand-built SYNTHETIC bars only."""
from datetime import date, datetime, timedelta

import pytest

from paperpilot.exchange_calendar import REGULAR_OPEN, session_close
from paperpilot.intraday import closing_momentum as cm
from paperpilot.intraday.bars import NEW_YORK, MinuteBar, SymbolData, write_symbol_csv

D0, D1, D2 = date(2023, 3, 1), date(2023, 3, 2), date(2023, 3, 3)   # Wed, Thu, Fri
NOCOST = cm.Costs(0.0, 0.0)


def session(d, price=100.0, overrides=None, drop=()):
    """Flat bars at `price` for the whole session; override (open, high, low, close) per HH:MM."""
    overrides, out = overrides or {}, []
    t, end = datetime.combine(d, REGULAR_OPEN, NEW_YORK), datetime.combine(d, session_close(d), NEW_YORK)
    while t < end:
        key = t.strftime("%H:%M")
        if key not in drop:
            o, h, l, c = overrides.get(key, (price, price, price, price))
            out.append(MinuteBar(t, o, h, l, c, 1000))
        t += timedelta(minutes=1)
    return out


def two_days(today_overrides, prev_close=100.0, drop=()):
    return SymbolData("SPY", {D0: session(D0, prev_close), D1: session(D1, 100.0, today_overrides, drop)},
                      synthetic=True)


def test_no_signal_when_0959_close_not_above_previous_close():
    d = two_days({"09:59": (100, 100, 100, 100.0)})
    r = cm.run(d, D1, D1, costs=NOCOST)
    assert r.sessions == 1 and r.signal_days == 0 and r.trades == [] and r.end_value == 500


def test_signal_buys_1530_open_and_sells_1555_open():
    d = two_days({"09:59": (100, 101, 100, 100.5), "15:30": (101, 101, 101, 101),
                  "15:55": (102, 102, 102, 102)})
    r = cm.run(d, D1, D1, costs=NOCOST)
    (t,) = r.trades
    assert (t.entry, t.exit, t.reason, t.exit_minute) == (101, 102, "time", "15:55")
    assert t.stop == pytest.approx(99.99)
    # cash binds: $25 / 1.01 per share risk would allow ~24.7 shares, cash only ~4.95
    assert t.shares == pytest.approx(500 / 101, abs=1e-6)
    assert r.end_value == pytest.approx(500 + t.shares * 1)


def test_signal_uses_the_0959_bar_not_the_1000_bar():
    d = two_days({"09:59": (100, 100, 100, 99.9), "10:00": (101, 101, 101, 101)})
    assert cm.run(d, D1, D1, costs=NOCOST).signal_days == 0


def test_stop_is_one_percent_below_the_actual_fill_and_fills_at_stop():
    over = {"09:59": (100, 100.5, 100, 100.5), "15:30": (100, 100, 100, 100),
            "15:40": (100, 100, 98.0, 98.5)}
    d = two_days(over)
    c = cm.Costs(0.0, 0.05)
    (t,) = cm.run(d, D1, D1, costs=c).trades
    assert t.entry == pytest.approx(100.05)            # fill = open + slippage
    assert t.stop == pytest.approx(100.05 * 0.99)      # from the fill, not the bar open
    assert t.reason == "stop" and t.exit_minute == "15:40"
    assert t.exit == pytest.approx(100.05 * 0.99 - 0.05)


def test_gap_below_stop_fills_at_bar_open():
    d = two_days({"09:59": (100, 100.5, 100, 100.5), "15:30": (100, 100, 100, 100),
                  "15:41": (97.0, 97.5, 96.5, 97.2)})
    (t,) = cm.run(d, D1, D1, costs=NOCOST).trades
    assert t.reason == "stop" and t.exit == pytest.approx(97.0) and t.exit_minute == "15:41"


def test_stop_checked_on_entry_bar_after_its_open():
    d = two_days({"09:59": (100, 100.5, 100, 100.5), "15:30": (100, 100, 98.5, 99.0)})
    (t,) = cm.run(d, D1, D1, costs=NOCOST).trades
    assert t.reason == "stop" and t.exit_minute == "15:30" and t.exit == pytest.approx(99.0)


def test_1555_bar_low_is_not_a_stop():
    d = two_days({"09:59": (100, 100.5, 100, 100.5), "15:30": (100, 100, 100, 100),
                  "15:55": (100.2, 100.2, 90, 95)})
    (t,) = cm.run(d, D1, D1, costs=NOCOST).trades
    assert t.reason == "time" and t.exit == pytest.approx(100.2)


def test_risk_cap_binds_and_includes_planned_costs():
    c = cm.Costs(1.0, 0.01)
    entry = 100.01
    shares = cm.size_shares(entry, 1_000_000, 25.0, c)
    stop_fill = entry * 0.99 - 0.01
    planned = shares * ((entry - stop_fill) + 0.01) + c.fee(shares * entry) + c.fee(shares * stop_fill)
    assert planned <= 25.0 + 1e-6 and planned > 24.99


def test_cash_cap_includes_entry_fee():
    c = cm.Costs(10.0, 0.0)
    shares = cm.size_shares(100.0, 500.0, 25.0, c)
    assert shares * 100 + c.fee(shares * 100) <= 500 + 1e-9
    assert shares * 100 + c.fee(shares * 100) > 499.99


def test_equity_compounds_across_sessions():
    d = SymbolData("SPY", {
        D0: session(D0, 100.0),
        D1: session(D1, 100.0, {"09:59": (100, 101, 100, 101), "15:30": (100, 100, 100, 100),
                                "15:55": (110, 110, 110, 110)}),
        D2: session(D2, 100.0, {"09:59": (100, 101, 100, 101), "15:30": (100, 100, 100, 100),
                                "15:55": (110, 110, 110, 110)}),
    }, synthetic=True)
    # D1's last close is 100 (flat bars), so D2 signals too
    r = cm.run(d, D1, D2, costs=NOCOST)
    assert len(r.trades) == 2 and r.end_value == pytest.approx(500 * 1.1 * 1.1)
    assert r.equity == pytest.approx([500, 550, 605])


def test_skip_rules_are_counted():
    thanksgiving_fri = date(2023, 11, 24)                  # early close
    d = SymbolData("SPY", {
        D1: session(D1, 100.0, drop=("12:00",)),         # missing a bar -> skipped
        D2: session(D2, 100.0),                           # previous session D1 is present -> evaluated
        date(2023, 11, 22): session(date(2023, 11, 22)),
        thanksgiving_fri: session(thanksgiving_fri),
    }, synthetic=True)
    r = cm.run(d, D1, D2, costs=NOCOST)
    assert r.skipped == {"early_close": 0, "missing_prev_close": 1, "missing_bars": 0}   # D1: no D0 data
    assert r.sessions == 1
    r2 = cm.run(d, date(2023, 11, 24), date(2023, 11, 24), costs=NOCOST)
    assert r2.skipped["early_close"] == 1 and r2.sessions == 0
    d.days[D0] = session(D0, 100.0)
    r3 = cm.run(d, D1, D1, costs=NOCOST)
    assert r3.skipped["missing_bars"] == 1


def test_missing_final_bar_of_previous_session_means_missing_prev_close():
    d = SymbolData("SPY", {D0: session(D0, 100.0, drop=("15:59",)), D1: session(D1, 100.0)}, synthetic=True)
    assert cm.run(d, D1, D1, costs=NOCOST).skipped["missing_prev_close"] == 1


def test_bar_after_1555_may_be_missing():
    d = two_days({}, drop=("15:57",))
    assert cm.run(d, D1, D1, costs=NOCOST).sessions == 1


def test_buy_and_hold_and_double_costs_report():
    d = SymbolData("SPY", {D0: session(D0, 100.0), D1: session(D1, 100.0, {"15:59": (100, 110, 100, 110)}),
                           D2: session(D2, 99.0)}, synthetic=True)
    bh = cm.buy_and_hold(d, D0, D2, costs=NOCOST)
    assert bh["end_value"] == pytest.approx(495.0) and bh["max_drawdown"] == pytest.approx(99 / 110 - 1)
    rep = cm.report(d, D1, D2, capital=500, loss_limit=25, base=cm.Costs(), feed="synthetic", adjustment=None)
    assert [r["costs"] for r in rep["runs"]] == ["normal costs", "double costs"]
    assert rep["runs"][1]["bps_per_side"] == 2.0 and rep["runs"][1]["slippage_per_share"] == 0.02
    assert "EXCLUDED" in rep["dividends"]
    text = cm.format_report(rep)
    assert "SYNTHETIC" in text and "SPY buy and hold" in text and "Cash (no interest)" in text


def test_cli_on_synthetic_csv(tmp_path, capsys):
    d = two_days({"09:59": (100, 101, 100, 101), "15:30": (100, 100, 100, 100), "15:55": (101, 101, 101, 101)})
    write_symbol_csv(tmp_path / "SPY.csv", d, "SYNTHETIC test bars (feed=iex, adjustment=all)")
    assert cm.read_adjustment(tmp_path / "SPY.csv") == "all"
    out_json = tmp_path / "r.json"
    assert cm.main([str(tmp_path), "--feed", "synthetic", "--start", D1.isoformat(), "--json", str(out_json)]) == 0
    text = capsys.readouterr().out
    assert "included (adjustment=all)" in text and "SYNTHETIC" in text and "no orders" in text
    assert out_json.exists()


def test_module_does_not_import_the_live_worker():
    import ast, inspect
    tree = ast.parse(inspect.getsource(cm))
    mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not any(m and ("live" in m or "aws" in m or "alpaca" in m) for m in mods)


# --------------------------------------------------------------------------- 024ed21 review: reporting gaps

def test_buy_and_hold_unavailable_when_first_open_bar_missing():
    d = SymbolData("SPY", {D0: session(D0, 100.0, drop=("09:30",)), D1: session(D1, 101.0)}, synthetic=True)
    bh = cm.buy_and_hold(d, D0, D1, costs=NOCOST)
    assert bh["status"] == "unavailable" and bh["end_value"] is None and bh["net_return"] is None
    assert "09:30" in bh["reason"]


def test_buy_and_hold_unavailable_when_last_close_missing():
    d = SymbolData("SPY", {D0: session(D0, 100.0), D1: session(D1, 101.0, drop=("15:59",))}, synthetic=True)
    bh = cm.buy_and_hold(d, D0, D1, costs=NOCOST)
    assert bh["status"] == "unavailable" and bh["end_value"] is None and "final close" in bh["reason"]
    assert bh["missing_closes"] == 1 and bh["first_missing_close"] == D1.isoformat()


def test_buy_and_hold_never_substitutes_another_minute():
    # the old code would have used the 15:58 close (200) as the final close
    d = SymbolData("SPY", {D0: session(D0, 100.0),
                           D1: session(D1, 100.0, {"15:58": (100, 200, 100, 200)}, drop=("15:59",))},
                   synthetic=True)
    assert cm.buy_and_hold(d, D0, D1, costs=NOCOST)["end_value"] is None


def test_buy_and_hold_approximate_with_interior_gap_and_coverage():
    d = SymbolData("SPY", {D0: session(D0, 100.0), D1: session(D1, 120.0, drop=("15:59",)),
                           D2: session(D2, 110.0)}, synthetic=True)
    bh = cm.buy_and_hold(d, D0, D2, costs=NOCOST)
    assert bh["status"] == "approximate" and bh["end_value"] == pytest.approx(550.0)
    assert (bh["closes_present"], bh["sessions"], bh["missing_closes"]) == (2, 3, 1)
    assert bh["coverage"] == pytest.approx(2 / 3)
    rep = cm.report(d, D0, D2, capital=500, loss_limit=25, base=cm.Costs(), feed="synthetic", adjustment="all")
    text = cm.format_report(rep)
    assert "Buy and hold: APPROXIMATE" in text and "closes present 2/3" in text


def test_zero_eligible_sessions_is_not_evaluable_not_zero_return():
    d = SymbolData("SPY", {D1: session(D1, 100.0), D2: session(D2, 100.0, drop=("12:00",))}, synthetic=True)
    # D1 has no previous close in the file, D2 is missing a bar: nothing is eligible
    rep = cm.report(d, D1, D2, capital=500, loss_limit=25, base=cm.Costs(), feed="iex", adjustment="all")
    for run_ in rep["runs"]:
        s = run_["strategy"]
        assert s["evaluable"] is False and s["net_return"] is None and s["end_value"] is None
        assert run_["sessions_evaluated"] == 0 and run_["calendar_sessions"] == 2
    text = cm.format_report(rep)
    assert "NOT EVALUABLE" in text and "+0.00%" not in text.split("Cash")[0].split("Closing momentum")[-1]
    assert "can't be judged" in text
