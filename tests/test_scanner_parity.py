"""Issue #45: live scan vs backtest scanner parity on sanitized fixtures.

These tests record agreements and measured disagreements. They do not change
live.do_scan, strategy.candidates, or the deployed worker.
"""

from __future__ import annotations

import json

from research import scanner_parity as sp


def _run(name: str) -> dict:
    return sp.run_fixture(sp.FIXTURES[name]())


def test_baseline_inputs_are_frozen():
    base = sp.baseline_inputs()
    assert base["baseline_commit"] == "3bb2bbaf4f6f1c6b6e9a5a66e60278a460cbcd1f"
    assert base["scan"]["lookback"] == 20
    assert base["scan"]["min_history"] == 10
    assert base["scan"]["min_rel_volume"] == 1.5
    assert base["scan"]["min_dollar_volume"] == 20_000_000.0
    assert base["rule"]["range_minutes"] == 15
    assert base["watchlist_live_default"] == base["watchlist_backtest_default"]
    assert base["worker_fallback_default"] is False
    assert base["config_id_strict"] == sp.config_id(sp.RuleConfig(), sp.ScanConfig(), sp.WATCHLIST, False)


def test_complete_flat_bars_match_features_and_pick():
    row = _run("complete_flat")
    assert row["comparison"]["decision_match"]
    assert row["live"]["pick"] == row["backtest"]["pick"] == "AAA"
    assert row["live"]["pick_type"] == row["backtest"]["pick_type"] == "strict"
    assert row["comparison"]["n_feature_mismatch"] == 0
    live_f = row["live_symbols"]["AAA"]["features"]
    bt_f = row["backtest_symbols"]["AAA"]["features"]
    assert live_f["or_volume"] == bt_f["or_volume"]
    assert live_f["rel_volume"] == bt_f["rel_volume"]
    assert live_f["gap"] == bt_f["gap"]
    assert live_f["dollar_volume"] == bt_f["dollar_volume"]
    assert live_f["prev_close"] == bt_f["prev_close"]


def test_complete_drift_dollar_volume_disagrees_without_changing_the_pick():
    row = _run("complete_drift")
    assert row["comparison"]["decision_match"]
    assert row["live"]["pick"] == "AAA"
    live_dv = row["live_symbols"]["AAA"]["features"]["dollar_volume"]
    bt_dv = row["backtest_symbols"]["AAA"]["features"]["dollar_volume"]
    assert live_dv != bt_dv
    assert live_dv > bt_dv  # rising closes: 15-minute close * volume exceeds the minute sum
    assert row["live_symbols"]["AAA"]["features"]["rel_volume"] == row["backtest_symbols"]["AAA"]["features"]["rel_volume"]
    assert row["live_symbols"]["AAA"]["features"]["gap"] == row["backtest_symbols"]["AAA"]["features"]["gap"]


def test_dollar_volume_edge_can_change_the_pick():
    row = _run("dollar_volume_edge")
    live_dv = row["live_symbols"]["AAA"]["features"]["dollar_volume"]
    bt_dv = row["backtest_symbols"]["AAA"]["features"]["dollar_volume"]
    assert live_dv >= 20_000_000.0 > bt_dv
    assert row["live"]["pick"] == "AAA" and row["live"]["pick_type"] == "strict"
    assert row["backtest"]["pick"] is None
    assert row["live_symbols"]["AAA"]["reason"] == sp.QUALIFIED
    assert row["backtest_symbols"]["AAA"]["reason"] == sp.FAILED_DOLLAR
    assert not row["comparison"]["decision_match"]


def test_opening_range_volume_matches_when_history_is_complete():
    row = _run("complete_flat")
    for sym in sp.WATCHLIST:
        assert row["live_symbols"][sym]["features"]["or_volume"] == row["backtest_symbols"][sym]["features"]["or_volume"]
        assert row["live_symbols"][sym]["features"]["or_history_n"] == 20
        assert row["backtest_symbols"][sym]["features"]["or_history_n"] == 20


def test_sparse_history_or_counts_a_short_day_on_live_only():
    row = _run("sparse_history_or")
    assert row["live_symbols"]["AAA"]["features"]["or_history_n"] == 20
    assert row["backtest_symbols"]["AAA"]["features"]["or_history_n"] == 19
    assert row["live_symbols"]["AAA"]["features"]["rel_volume"] != row["backtest_symbols"]["AAA"]["features"]["rel_volume"]
    # Default min_history is 10, so the pick still matches on this tape.
    assert row["comparison"]["decision_match"]


def test_late_open_minute_still_stamps_the_live_15min_bar_at_0930():
    row = _run("late_open_history")
    assert row["live_symbols"]["AAA"]["features"]["or_history_n"] == 20
    assert row["backtest_symbols"]["AAA"]["features"]["or_history_n"] == 19
    assert row["comparison"]["decision_match"]


def test_missing_or_window_drops_or_volume_on_both_paths_and_keeps_dollar_volume():
    row = _run("missing_or_window_history")
    for path in ("live_symbols", "backtest_symbols"):
        feats = row[path]["AAA"]["features"]
        assert feats["or_history_n"] == 19
        assert feats["dollar_history_n"] == 20
    assert row["comparison"]["n_feature_mismatch"] == 0
    assert row["comparison"]["decision_match"]


def test_missing_history_session_lookback_reach_disagrees_at_min_history_20():
    row = _run("missing_history_session")
    assert row["live_symbols"]["AAA"]["features"]["or_history_n"] == 19
    assert row["backtest_symbols"]["AAA"]["features"]["or_history_n"] == 20
    assert row["live_symbols"]["AAA"]["reason"] == sp.INSUFFICIENT_HISTORY
    assert row["backtest_symbols"]["AAA"]["reason"] == sp.QUALIFIED
    assert row["live"]["pick"] is None
    assert row["backtest"]["pick"] == "AAA"
    assert not row["comparison"]["decision_match"]


def test_untradable_and_nonfractionable_are_live_only_eligibility_checks():
    for name in ("untradable_top", "nonfractionable_top"):
        row = _run(name)
        assert row["backtest"]["pick"] == "AAA"
        assert row["live"]["pick"] is None
        assert row["live"]["skipped"]["AAA"] == "not tradable or not fractionable at Alpaca"
        assert row["live_symbols"]["AAA"]["reason"] == sp.INELIGIBLE
        assert row["backtest_symbols"]["AAA"]["reason"] == sp.QUALIFIED
        assert "no tradable/fractionable flag" in row["backtest"]["eligibility"]


def test_denied_feed_is_not_a_failed_filter():
    row = _run("denied_data")
    assert row["live"]["result"]["status"] == "error"
    assert row["live_symbols"]["AAA"]["reason"] == sp.DENIED
    assert row["backtest_symbols"]["AAA"]["reason"] == sp.DENIED
    assert row["live"]["pick"] is None and row["backtest"]["pick"] is None
    assert row["journal"]["data_status"] == sp.DENIED
    assert row["journal"]["skipped_reason"] == sp.DENIED


def test_unavailable_history_is_insufficient_history_not_a_rel_volume_fail():
    row = _run("unavailable_history")
    assert row["live"]["pick"] is None and row["backtest"]["pick"] is None
    assert row["live_symbols"]["AAA"]["reason"] == sp.INSUFFICIENT_HISTORY
    assert row["backtest_symbols"]["AAA"]["reason"] == sp.INSUFFICIENT_HISTORY
    assert row["journal"]["data_status"] == sp.UNAVAILABLE


def test_missing_opening_bar_and_sparse_today_are_incomplete_range_on_both_paths():
    missing = _run("missing_opening_bar")
    assert missing["live_symbols"]["AAA"]["reason"] == sp.INCOMPLETE_OR
    assert missing["backtest_symbols"]["AAA"]["reason"] == sp.INCOMPLETE_OR
    assert missing["live"]["skipped"]["AAA"] == "incomplete opening range"
    assert missing["comparison"]["decision_match"]
    sparse = _run("sparse_today_or")
    assert sparse["live_symbols"]["AAA"]["reason"] == sp.INCOMPLETE_OR
    assert sparse["backtest_symbols"]["AAA"]["reason"] == sp.INCOMPLETE_OR
    assert sparse["comparison"]["decision_match"]


def test_missing_last_or_bar_and_late_arrival_still_form_the_range():
    for name in ("missing_last_or_bar", "late_arrival"):
        row = _run(name)
        assert row["live_symbols"]["AAA"]["features"]["or_bars"] == 14
        assert row["backtest_symbols"]["AAA"]["features"]["or_bars"] == 14
        assert row["comparison"]["decision_match"]
        assert row["live"]["pick"] == "AAA"


def test_missing_last_session_bar_keeps_the_same_prior_close():
    row = _run("missing_last_session_bar")
    assert row["live_symbols"]["AAA"]["features"]["prev_close"] == row["backtest_symbols"]["AAA"]["features"]["prev_close"]
    assert row["comparison"]["decision_match"]


def test_half_day_scan_matches_the_pick_and_still_shows_dollar_volume_drift():
    row = _run("half_day")
    assert row["day"] == "2026-12-24"
    assert row["comparison"]["decision_match"]
    assert row["live"]["pick"] == "AAA"
    assert row["live_symbols"]["AAA"]["features"]["dollar_volume"] != row["backtest_symbols"]["AAA"]["features"]["dollar_volume"]


def test_rank_tie_break_is_symbol_order_on_both_paths():
    row = _run("rank_tie_break")
    assert row["live"]["ranked"][:2] == ["AAA", "BBB"]
    assert row["backtest"]["ranked"][:2] == ["AAA", "BBB"]
    assert row["live"]["pick"] == row["backtest"]["pick"] == "AAA"


def test_strict_and_fallback_picks_match_on_a_quiet_tape():
    quiet = _run("no_pick_strict")
    assert quiet["live"]["pick"] is None and quiet["backtest"]["pick"] is None
    assert quiet["live"]["pick_type"] is None and quiet["backtest"]["pick_type"] is None
    fb = _run("fallback_quiet")
    assert fb["live"]["pick"] == fb["backtest"]["pick"] == "AAA"
    assert fb["live"]["pick_type"] == fb["backtest"]["pick_type"] == "fallback"


def test_stale_signal_is_not_a_failed_scan_filter():
    row = _run("stale_signal")
    assert row["comparison"]["decision_match"]
    assert row["live"]["pick"] == "AAA"
    stale = row["stale_signal"]
    assert stale["class"] == sp.STALE_SIGNAL
    assert stale["live_monitor"]["status"] == "missed_entry"
    assert stale["scan_reason"] == sp.QUALIFIED
    assert "failed scan filter" in stale["note"]


def test_journal_record_aligns_proposed_issue_15_fields():
    row = _run("complete_flat")
    rec = row["journal"]
    for key in ("record_type", "session", "as_of", "commit", "baseline_commit", "config_id",
                "source_feed", "data_status", "thresholds", "pick_expected", "pick_observed",
                "pick_type_expected", "pick_type_observed", "skipped_reason", "symbols", "parity"):
        assert key in rec
    assert rec["record_type"] == "scan_parity_reconciliation"
    assert rec["source_feed"] == "fixture-1min"
    assert rec["as_of"].endswith("Z")
    aaa = next(s for s in rec["symbols"] if s["symbol"] == "AAA")
    assert set(aaa["expected"]) >= {"or_volume", "rel_volume", "gap", "dollar_volume", "prev_close"}
    assert set(aaa["observed"]) >= {"or_volume", "rel_volume", "gap", "dollar_volume", "prev_close"}
    assert rec["parity"]["decision_match"] is True
    # Sanitized: fixture account id is not written into the journal record.
    blob = json.dumps(rec)
    assert "PA1234" not in blob
    assert "APCA" not in blob


def test_parity_output_is_deterministic():
    a = _run("complete_drift")
    b = _run("complete_drift")
    assert json.dumps(a["journal"], sort_keys=True, default=str) == json.dumps(b["journal"], sort_keys=True, default=str)
    report = sp.run_all(["complete_flat", "untradable_top"])
    assert report["summary"]["deterministic"] is True
    assert report["summary"]["historical_paper_evidence"]["status"] == "unavailable"


def test_harness_does_not_place_orders():
    row = _run("complete_flat")
    assert row["live"]["result"]["status"] == "picked"
    # FixtureBroker.submit_order raises if the scan path tries to trade.
