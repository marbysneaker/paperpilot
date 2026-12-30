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
        "data": {"feed": "iex", "adjustment": "split", "dir": "data/minute-test", "universe": "three-test-names",
                 "manifest_sha256": None},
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


def test_nonfinite_or_out_of_range_settings_are_rejected():
    for path, bad in [(("config", "capital"), float("nan")), (("config", "loss_limit"), float("inf")),
                      (("config", "rule", "range_minutes"), 0), (("config", "rule", "last_entry"), "25:00"),
                      (("config", "rule", "last_entry"), "08:00"), (("config", "stress_factor"), 3),
                      (("config", "fallback"), 1)]:
        spec = make_spec()
        node = spec
        for k in path[:-1]:
            node = node[k]
        node[path[-1]] = bad
        with pytest.raises(reg.SpecError):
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
    # what it is compared with and the budget it claims are part of the declaration too
    assert reg.config_sha256(a) != reg.config_sha256(make_spec(baseline="BF-007"))
    assert reg.config_sha256(a) != reg.config_sha256(make_spec(variant_budget_used=3))
    e = copy.deepcopy(a)
    e["data"]["manifest_sha256"] = "0" * 64
    assert reg.config_sha256(a) != reg.config_sha256(e)


def test_only_supported_metric_and_rule():
    with pytest.raises(reg.SpecError, match="primary_metric"):
        reg.check_spec(make_spec(primary_metric="net_return"))
    with pytest.raises(reg.SpecError, match="decision_rule"):
        reg.check_spec(make_spec(decision_rule="looks-good"))


def test_manifest_uses_the_measurement_encoding(bars_dir):
    from research import measurement as ms
    import hashlib
    want = ms.canonical_hash({s: hashlib.sha256((bars_dir / f"{s}.csv").read_bytes()).hexdigest()
                              for s in sorted(SYMBOLS)})
    assert reg.data_manifest_sha256(bars_dir, list(SYMBOLS)) == want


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
    assert reg.trial_counts(lines)["experiments"] >= 16


# --------------------------------------------------------------------------- runner

CLEAN = lambda commit: ("abc", [])  # noqa: E731  a clean checkout at the declared commit


def declared(tmp_path, spec=None, name="EXP-001-test.json", bars=None):
    """Declare a spec, with its data manifest frozen from ``bars`` when given."""
    registry = tmp_path / "registry.jsonl"
    spec = spec or make_spec()
    if bars is not None:
        spec["data"]["manifest_sha256"] = reg.data_manifest_sha256(bars, reg.spec_symbols(spec))
    p = write_spec(tmp_path, spec, name)
    reg.declare(p, registry, commit="abc")
    return p, registry


def go(p, registry, window="development", **kw):
    kw.setdefault("code_check", CLEAN)
    return rx.run(p, window, registry_path=registry, draws=200, **kw)


def test_run_refuses_an_undeclared_or_changed_spec(tmp_path, bars_dir):
    registry = tmp_path / "registry.jsonl"
    p = write_spec(tmp_path, make_spec())
    with pytest.raises(reg.SpecError, match="not declared"):
        go(p, registry, data_dir=bars_dir)
    reg.declare(p, registry, commit="abc")
    spec = make_spec()
    spec["config"]["fallback"] = False
    write_spec(tmp_path, spec)
    with pytest.raises(reg.SpecError, match="no longer matches"):
        go(p, registry, data_dir=bars_dir)


def test_run_uses_the_window_dates_and_logs_a_line(tmp_path, bars_dir):
    p, registry = declared(tmp_path, bars=bars_dir)
    line = go(p, registry, data_dir=bars_dir)
    assert line["window_start"] == "2026-10-01" and line["window_end"] == "2026-11-27"
    assert line["sessions"] == len(sessions_between(date(2026, 10, 1), date(2026, 11, 27)))
    assert line["unknown_sessions"] == 0 and line["account"] == "combined"
    assert line["last_look"] is False and line["exploratory"] is False and line["decision"] == "pending"
    assert line["data_dir_overridden"] is True and len(line["data_manifest_sha256"]) == 64
    assert set(line["metrics"]) == {"base", "2x"}
    assert line["r_per_session"] == line["metrics"]["2x"]["r_per_session"]
    assert reg.read_registry(registry)[-1] == line


def test_missing_bars_null_the_window_figures(tmp_path, bars_dir):
    qqq = bars_dir / "QQQ.csv"
    rows = qqq.read_text(encoding="utf-8").splitlines(keepends=True)
    qqq.write_text("".join(r for r in rows if not r.startswith("2026-10-15")), encoding="utf-8")
    p, registry = declared(tmp_path, bars=bars_dir)
    line = go(p, registry, data_dir=bars_dir)
    assert line["unknown_sessions"] >= 1
    assert line["r_per_session"] is None and line["return_stressed"] is None


def test_freeze_problems_refuse_unless_logged_as_exploratory(tmp_path, bars_dir):
    p, registry = declared(tmp_path, bars=bars_dir)
    dirty = lambda commit: ("def", ["code changed since the declaration: paperpilot/intraday/strategy.py"])  # noqa: E731
    with pytest.raises(reg.SpecError, match="code changed"):
        go(p, registry, data_dir=bars_dir, code_check=dirty)
    line = go(p, registry, data_dir=bars_dir, code_check=dirty, exploratory_reason="checking a fix")
    assert line["exploratory"] is True and "checking a fix" in line["exploratory_reason"]
    assert "code changed" in line["exploratory_reason"] and line["commit"] == "def"


def test_data_must_match_the_declared_manifest(tmp_path, bars_dir):
    p, registry = declared(tmp_path, bars=bars_dir)
    go(p, registry, data_dir=bars_dir)
    aapl = bars_dir / "AAPL.csv"
    aapl.write_text(aapl.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(reg.SpecError, match="declared manifest"):
        go(p, registry, data_dir=bars_dir)


def test_no_declared_manifest_means_exploratory_only(tmp_path, bars_dir):
    p, registry = declared(tmp_path)
    with pytest.raises(reg.SpecError, match="no data manifest"):
        go(p, registry, data_dir=bars_dir)
    line = go(p, registry, data_dir=bars_dir, exploratory_reason="first look before freezing data")
    assert line["exploratory"] is True and "no data manifest" in line["exploratory_reason"]


def test_second_last_look_needs_a_logged_override(tmp_path, bars_dir):
    p, registry = declared(tmp_path, bars=bars_dir)
    first = go(p, registry, "last_look", data_dir=bars_dir)
    assert first["last_look"] is True and first["last_look_prior_uses"] == 0 and not first["exploratory"]
    with pytest.raises(reg.SpecError, match="already had its last look"):
        go(p, registry, "last_look", data_dir=bars_dir)
    again = go(p, registry, "last_look", data_dir=bars_dir, override_reason="data bug fixed in the downloader")
    assert again["override_reason"] == "data bug fixed in the downloader"
    assert again["exploratory"] is True and again["last_look_prior_uses"] == 1
    with pytest.raises(reg.SpecError, match="only applies"):
        go(p, registry, data_dir=bars_dir, override_reason="no")


def test_other_experiments_last_looks_are_counted(tmp_path, bars_dir):
    p, registry = declared(tmp_path, bars=bars_dir)
    go(p, registry, "last_look", data_dir=bars_dir)
    spec2 = make_spec(id="EXP-002")
    spec2["data"]["manifest_sha256"] = reg.data_manifest_sha256(bars_dir, reg.spec_symbols(spec2))
    p2 = write_spec(tmp_path, spec2, "EXP-002-test.json")
    reg.declare(p2, registry, commit="abc")
    assert go(p2, registry, "last_look", data_dir=bars_dir)["last_look_prior_uses"] == 1


def test_early_exit_specs_are_refused_until_scored(tmp_path, bars_dir):
    spec = make_spec()
    spec["config"]["early_exit"] = True
    p, registry = declared(tmp_path, spec, bars=bars_dir)
    with pytest.raises(reg.SpecError, match="early_exit"):
        go(p, registry, data_dir=bars_dir)


def test_window_must_be_covered_by_the_data(tmp_path, bars_dir):
    spec = make_spec()
    spec["windows"] = {"development": {"start": "2026-08-10", "end": "2026-11-27"}}
    p, registry = declared(tmp_path, spec, bars=bars_dir)
    with pytest.raises(reg.SpecError, match="scanner needs 20"):
        go(p, registry, data_dir=bars_dir)
    spec2 = make_spec(id="EXP-002")
    spec2["windows"] = {"development": {"start": "2026-10-01", "end": "2026-12-31"}}
    spec2["data"]["manifest_sha256"] = reg.data_manifest_sha256(bars_dir, reg.spec_symbols(spec2))
    p2 = write_spec(tmp_path, spec2, "EXP-002-test.json")
    reg.declare(p2, registry, commit="abc")
    with pytest.raises(reg.SpecError, match="last session"):
        go(p2, registry, data_dir=bars_dir)


def test_synthetic_bars_are_refused(tmp_path):
    d = tmp_path / "synthetic"
    for sym, data in synthetic_universe(date(2026, 8, 3), date(2026, 12, 18), SYMBOLS).items():
        write_symbol_csv(d / f"{sym}.csv", data, "SYNTHETIC minute bars")
    p, registry = declared(tmp_path)
    with pytest.raises(reg.SpecError, match="synthetic"):
        go(p, registry, data_dir=d)


def test_decision_lines_are_separate_and_checked(tmp_path):
    registry = tmp_path / "registry.jsonl"
    reg.append_line({"kind": "decision", "id": "EXP-009", "decided_at": "2026-12-30T00:00:00Z",
                     "decision": "rejected", "by": "Dot", "evidence": "run line 3", "notes": ""}, registry)
    assert any("never declared" in m for m in reg.check_all(registry, tmp_path / "none"))
    with pytest.raises(reg.SpecError, match="expected one of"):
        reg.check_line({"kind": "decision", "id": "EXP-009", "decided_at": "x", "decision": "pending",
                        "by": "Dot", "evidence": "", "notes": ""})


def test_cli_has_no_strategy_flags():
    with pytest.raises(SystemExit):
        rx.main(["spec.json", "--window", "development", "--min-rel-volume", "1.0"])
