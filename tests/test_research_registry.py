"""Experiment specs, the trial registry and the experiment runner (research/, issue #27)."""

import copy
import json
from datetime import date

import pytest

from paperpilot.exchange_calendar import sessions_between
from paperpilot.intraday.bars import write_symbol_csv
from paperpilot.intraday.synthetic import synthetic_universe
from research import registry as reg
from research import run_experiment as rx

SYMBOLS = {"SPY": 600.0, "QQQ": 520.0, "AAPL": 230.0}


def make_spec(**over) -> dict:
    spec = {
        "id": "EXP-001",
        "title": "Test baseline",
        "hypothesis": "The scanner runs end to end on test bars.",
        "declared": "2026-12-30",
        "family": "intraday-orb",
        "baseline": "BF-003",
        "issue": 27,
        "data": {"feed": "iex", "adjustment": "split", "dir": "data/minute-test", "universe": "three-test-names"},
        "windows": {"development": {"start": "2026-10-01", "end": "2026-11-27"},
                    "last_look": {"start": "2026-11-30", "end": "2026-12-18"}},
        "config": {
            "watchlist": ["SPY", "QQQ", "AAPL"],
            "rule": {"range_minutes": 15, "last_entry": "12:00", "exit_buffer_minutes": 5, "target_r": 0},
            "scan": {"lookback": 20, "min_history": 10, "min_price": 5, "min_dollar_volume": 20000000,
                     "min_rel_volume": 1.5, "min_gap": 0},
            "capital": 500, "loss_limit": 25,
            "costs": {"bps": 1, "slippage": 0.01, "commission": 0},
            "stress_factor": 2, "fallback": True, "early_exit": False, "whole_shares": False,
            "extra_closures": [],
        },
        "primary_metric": "r_per_session",
        "decision_rule": "protocol-v1",
        "variant_budget_used": 1,
    }
    spec.update(over)
    return spec


def write_spec(tmp_path, spec, name="EXP-001-test.json"):
    p = tmp_path / "experiments" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(spec), encoding="utf-8")
    return p


@pytest.fixture
def bars_dir(tmp_path):
    """Generated bars, written without the SYNTHETIC label so the runner accepts them as data files."""
    d = tmp_path / "bars"
    for sym, data in synthetic_universe(date(2026, 8, 3), date(2026, 12, 18), SYMBOLS).items():
        write_symbol_csv(d / f"{sym}.csv", data, "test minute bars for the registry tests")
    return d


# --------------------------------------------------------------------------- specs

def test_valid_spec_passes():
    assert reg.check_spec(make_spec())["id"] == "EXP-001"


def test_unknown_field_is_rejected_at_every_level():
    with pytest.raises(reg.SpecError, match="unknown field"):
        reg.check_spec(make_spec(extra=1))
    spec = make_spec()
    spec["config"]["scan"]["min_relvol"] = 1.0  # a typo must not fall back to a default
    with pytest.raises(reg.SpecError, match="unknown field"):
        reg.check_spec(spec)


def test_missing_setting_is_rejected():
    spec = make_spec()
    del spec["config"]["costs"]["slippage"]
    with pytest.raises(reg.SpecError, match="missing field"):
        reg.check_spec(spec)


def test_window_needs_start_and_end_in_order():
    spec = make_spec()
    del spec["windows"]["development"]["end"]
    with pytest.raises(reg.SpecError, match="missing field"):
        reg.check_spec(spec)
    spec = make_spec()
    spec["windows"]["development"] = {"start": "2026-11-01", "end": "2026-10-01"}
    with pytest.raises(reg.SpecError, match="before start"):
        reg.check_spec(spec)
    spec = make_spec()
    spec["windows"]["last_look"] = {"start": "2026-11-01", "end": "2026-12-18"}
    with pytest.raises(reg.SpecError, match="after development ends"):
        reg.check_spec(spec)


def test_hash_ignores_wording_but_not_settings():
    a = make_spec()
    b = make_spec(title="Reworded", hypothesis="Reworded too")
    assert reg.config_sha256(a) == reg.config_sha256(b)
    c = copy.deepcopy(a)
    c["config"]["scan"]["min_rel_volume"] = 1.0
    assert reg.config_sha256(a) != reg.config_sha256(c)
    d = copy.deepcopy(a)
    d["windows"]["development"]["end"] = "2026-11-20"
    assert reg.config_sha256(a) != reg.config_sha256(d)


# --------------------------------------------------------------------------- declarations

def test_declare_is_idempotent_and_refuses_a_changed_spec(tmp_path):
    registry = tmp_path / "registry.jsonl"
    p = write_spec(tmp_path, make_spec())
    first = reg.declare(p, registry, commit="abc")
    assert reg.declare(p, registry, commit="abc") == first
    assert len(reg.read_registry(registry)) == 1
    spec = make_spec()
    spec["config"]["loss_limit"] = 10
    write_spec(tmp_path, spec)
    with pytest.raises(reg.SpecError, match="new id"):
        reg.declare(p, registry)


def test_registry_rejects_bad_lines_and_duplicate_ids(tmp_path):
    registry = tmp_path / "registry.jsonl"
    registry.write_text('{"kind": "run", "id": "EXP-001"}\n', encoding="utf-8")
    with pytest.raises(reg.SpecError, match="missing field"):
        reg.read_registry(registry)
    line = json.loads(reg.REGISTRY_PATH.read_text(encoding="utf-8").splitlines()[0])
    registry.write_text(json.dumps(line) + "\n" + json.dumps(line) + "\n", encoding="utf-8")
    with pytest.raises(reg.SpecError, match="more than once"):
        reg.read_registry(registry)


def test_check_all_catches_a_spec_edited_after_declaration(tmp_path):
    registry = tmp_path / "registry.jsonl"
    p = write_spec(tmp_path, make_spec())
    reg.declare(p, registry, commit="abc")
    assert reg.check_all(registry, tmp_path / "experiments") == []
    edited = make_spec()
    edited["config"]["capital"] = 1000
    write_spec(tmp_path, edited)
    assert any("changed after" in m for m in reg.check_all(registry, tmp_path / "experiments"))


# --------------------------------------------------------------------------- committed registry

def test_committed_registry_and_specs_are_consistent():
    assert reg.check_all() == []


def test_backfill_covers_every_variant_already_run():
    lines = reg.read_registry()
    variants = {(ln["family"], ln["variant"], ln["feed"]) for ln in lines if ln["kind"] == "backfill"}
    for want in [("daily-200d", "daily", "yahoo"), ("daily-200d", "weekly", "yahoo"),
                 ("intraday-orb", "strict", "iex"), ("intraday-orb", "strict+fallback", "iex"),
                 ("intraday-orb", "early-exit", "iex"), ("intraday-orb", "range-width", "iex"),
                 ("intraday-orb", "loss-cooldown", "iex"), ("intraday-orb", "loss-cooldown", "sip"),
                 ("intraday-orb", "volume-gate-diagnostic", "iex"), ("intraday-orb", "strict", "sip"),
                 ("intraday-orb", "strict+fallback", "sip"), ("intraday-orb", "200d-split", "sip"),
                 ("closing-momentum", "v1", "sip"), ("closing-momentum", "v2", "sip")]:
        assert want in variants, want
    assert reg.trial_count(lines) >= 16


# --------------------------------------------------------------------------- runner

def test_run_refuses_an_undeclared_or_changed_spec(tmp_path, bars_dir):
    registry = tmp_path / "registry.jsonl"
    p = write_spec(tmp_path, make_spec())
    with pytest.raises(reg.SpecError, match="not declared"):
        rx.run(p, "development", data_dir=bars_dir, registry_path=registry)
    reg.declare(p, registry, commit="abc")
    spec = make_spec()
    spec["config"]["fallback"] = False
    write_spec(tmp_path, spec)
    with pytest.raises(reg.SpecError, match="no longer matches"):
        rx.run(p, "development", data_dir=bars_dir, registry_path=registry)


def test_run_uses_the_window_dates_and_logs_a_line(tmp_path, bars_dir):
    registry = tmp_path / "registry.jsonl"
    p = write_spec(tmp_path, make_spec())
    reg.declare(p, registry, commit="abc")
    line = rx.run(p, "development", data_dir=bars_dir, registry_path=registry, commit="abc")
    assert line["window_start"] == "2026-10-01" and line["window_end"] == "2026-11-27"
    assert line["sessions"] == len(sessions_between(date(2026, 10, 1), date(2026, 11, 27)))
    assert line["last_look"] is False and line["decision"] == "pending"
    assert len(line["data_manifest_sha256"]) == 64
    assert reg.read_registry(registry)[-1] == line


def test_second_last_look_needs_a_logged_override(tmp_path, bars_dir):
    registry = tmp_path / "registry.jsonl"
    p = write_spec(tmp_path, make_spec())
    reg.declare(p, registry, commit="abc")
    first = rx.run(p, "last_look", data_dir=bars_dir, registry_path=registry, commit="abc")
    assert first["last_look"] is True and first["override_reason"] is None
    with pytest.raises(reg.SpecError, match="already had its last look"):
        rx.run(p, "last_look", data_dir=bars_dir, registry_path=registry)
    again = rx.run(p, "last_look", data_dir=bars_dir, registry_path=registry, commit="abc",
                   override_reason="data bug fixed in the downloader")
    assert again["override_reason"] == "data bug fixed in the downloader"
    with pytest.raises(reg.SpecError, match="only applies"):
        rx.run(p, "development", data_dir=bars_dir, registry_path=registry, override_reason="no")


def test_window_must_be_covered_by_the_data(tmp_path, bars_dir):
    registry = tmp_path / "registry.jsonl"
    spec = make_spec()
    spec["windows"] = {"development": {"start": "2026-08-10", "end": "2026-11-27"}}
    p = write_spec(tmp_path, spec)
    reg.declare(p, registry, commit="abc")
    with pytest.raises(reg.SpecError, match="scanner needs 20"):
        rx.run(p, "development", data_dir=bars_dir, registry_path=registry)
    spec2 = make_spec(id="EXP-002")
    spec2["windows"] = {"development": {"start": "2026-10-01", "end": "2026-12-31"}}
    p2 = write_spec(tmp_path, spec2, "EXP-002-test.json")
    reg.declare(p2, registry, commit="abc")
    with pytest.raises(reg.SpecError, match="before its last session"):
        rx.run(p2, "development", data_dir=bars_dir, registry_path=registry)


def test_synthetic_bars_are_refused(tmp_path):
    d = tmp_path / "synthetic"
    for sym, data in synthetic_universe(date(2026, 8, 3), date(2026, 12, 18), SYMBOLS).items():
        write_symbol_csv(d / f"{sym}.csv", data, "SYNTHETIC minute bars")
    registry = tmp_path / "registry.jsonl"
    p = write_spec(tmp_path, make_spec())
    reg.declare(p, registry, commit="abc")
    with pytest.raises(reg.SpecError, match="synthetic"):
        rx.run(p, "development", data_dir=d, registry_path=registry)


def test_cli_has_no_strategy_flags():
    with pytest.raises(SystemExit):
        rx.main(["spec.json", "--window", "development", "--min-rel-volume", "1.0"])


def test_trade_r_and_week_block_interval():
    class T:
        def __init__(self, pnl, shares, entry, stop):
            self.pnl, self.shares, self.entry_price, self.stop = pnl, shares, entry, stop
    assert rx.trade_r(T(10.0, 10, 100.0, 99.0)) == pytest.approx(1.0)
    assert rx.trade_r(T(-5.0, 10, 100.0, 100.0)) is None
    days = tuple(date(2026, 11, d) for d in (2, 3, 9, 10, 16, 17))
    lo, hi = rx.week_block_ci([1.0, 1.0, 0.0, 0.0, -1.0, -1.0], days, draws=2000)
    assert -1.0 <= lo <= 0.0 <= hi <= 1.0
    assert rx.week_block_ci([1.0], days[:1]) is None
