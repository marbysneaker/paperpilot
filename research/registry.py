"""Experiment specs and the trial registry (issue #27, strategy-plan A-01).

Research only. Nothing here places orders, reads keys or touches AWS, and this
folder sits outside ``paperpilot/`` on purpose: both Lambdas bundle the whole
``paperpilot/`` package (``infra/lib/paperpilot-stack.ts``), so a change here
never ships a new copy of the bots.

Standard library only (Python 3.10+), which is why specs are JSON.

Commands::

    python -m research.registry check                 # validate every spec and registry line
    python -m research.registry declare SPEC.json     # freeze a spec: append its declaration
    python -m research.registry list                  # one line per experiment, with the trial count

``research/run_experiment.py`` runs a declared spec and appends the run line.
See ``research/PROTOCOL.md`` for the rules.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any

RESEARCH_DIR = Path(__file__).resolve().parent
REGISTRY_PATH = RESEARCH_DIR / "registry.jsonl"
EXPERIMENTS_DIR = RESEARCH_DIR / "experiments"

ID_RE = re.compile(r"^EXP-\d{3}$")
BACKFILL_ID_RE = re.compile(r"^BF-\d{3}$")
FEEDS = {"iex", "sip", "yahoo"}
WINDOW_NAMES = ("development", "last_look")
FAMILIES = {"intraday-orb", "daily-200d", "closing-momentum"}
DECISIONS = {"pending", "adopted", "rejected", "not-adopted", "on-hold", "exploratory",
             "baseline", "superseded"}


class SpecError(ValueError):
    """A spec or registry line that breaks the protocol."""


# --------------------------------------------------------------------------- small checks

def _keys(obj: Any, where: str, required: set[str], optional: frozenset[str] = frozenset()) -> None:
    if not isinstance(obj, dict):
        raise SpecError(f"{where}: expected an object")
    unknown = set(obj) - required - optional
    if unknown:
        raise SpecError(f"{where}: unknown field(s) {sorted(unknown)}")
    missing = required - set(obj)
    if missing:
        raise SpecError(f"{where}: missing field(s) {sorted(missing)}")


def _date(text: Any, where: str) -> date:
    if not isinstance(text, str):
        raise SpecError(f"{where}: expected a YYYY-MM-DD date")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise SpecError(f"{where}: expected a YYYY-MM-DD date, got {text!r}") from None


def _num(v: Any, where: str, *, minimum: float | None = None, maximum: float | None = None,
         integer: bool = False) -> None:
    ok = isinstance(v, int) if integer else isinstance(v, (int, float))
    if isinstance(v, bool) or not ok or not math.isfinite(v):
        raise SpecError(f"{where}: expected a finite {'integer' if integer else 'number'}")
    if minimum is not None and v < minimum:
        raise SpecError(f"{where}: must be at least {minimum}")
    if maximum is not None and v > maximum:
        raise SpecError(f"{where}: must be at most {maximum}")


def _bool(v: Any, where: str) -> None:
    if not isinstance(v, bool):
        raise SpecError(f"{where}: expected true or false")


def _hhmm(v: Any, where: str) -> None:
    if not isinstance(v, str) or not re.fullmatch(r"\d{2}:\d{2}", v):
        raise SpecError(f"{where}: expected HH:MM")
    try:
        t = time.fromisoformat(v)
    except ValueError:
        raise SpecError(f"{where}: {v!r} is not a time of day") from None
    if not time(9, 31) <= t <= time(16, 0):
        raise SpecError(f"{where}: must fall inside regular hours")


def check_window(w: Any, where: str) -> tuple[date, date]:
    """Every window has an explicit start and end date, and the start comes first."""
    _keys(w, where, {"start", "end"})
    start, end = _date(w["start"], f"{where}.start"), _date(w["end"], f"{where}.end")
    if end < start:
        raise SpecError(f"{where}: end {end} is before start {start}")
    return start, end


def check_windows(ws: Any, where: str = "windows") -> dict[str, tuple[date, date]]:
    _keys(ws, where, {"development"}, frozenset({"last_look"}))
    out = {name: check_window(ws[name], f"{where}.{name}") for name in WINDOW_NAMES if name in ws}
    if "last_look" in out and out["last_look"][0] <= out["development"][1]:
        raise SpecError(f"{where}: last_look must start after development ends")
    return out


# --------------------------------------------------------------------------- spec

SPEC_FIELDS = {"id", "title", "hypothesis", "declared", "family", "baseline", "issue", "data",
               "windows", "config", "primary_metric", "decision_rule", "variant_budget_used"}
DATA_FIELDS = {"feed", "adjustment", "dir", "universe", "manifest_sha256"}
CONFIG_FIELDS = {"watchlist", "rule", "scan", "capital", "loss_limit", "costs", "stress_factor",
                 "fallback", "early_exit", "whole_shares", "extra_closures"}
RULE_FIELDS = {"range_minutes", "last_entry", "exit_buffer_minutes", "target_r"}
SCAN_FIELDS = {"lookback", "min_history", "min_price", "min_dollar_volume", "min_rel_volume", "min_gap"}
COST_FIELDS = {"bps", "slippage", "commission"}
# Hashed together: everything that decides a result or how it is judged, including the
# baseline it is compared with and the trial budget it claims. Title and hypothesis are not.
# The data folder's location is hashed with the rest, but the runner checks the files' content
# against data.manifest_sha256, which is what actually freezes the data.
FROZEN_FIELDS = ("family", "baseline", "data", "windows", "config", "primary_metric", "decision_rule",
                 "variant_budget_used")
PRIMARY_METRICS = {"r_per_session"}
DECISION_RULES = {"protocol-v1"}


def check_config(cfg: Any, where: str = "config") -> None:
    """Every setting is spelled out: no defaults, so nothing can drift from what was declared."""
    _keys(cfg, where, CONFIG_FIELDS)
    wl = cfg["watchlist"]
    if not isinstance(wl, list) or not wl or not all(isinstance(s, str) and s.strip() for s in wl):
        raise SpecError(f"{where}.watchlist: expected a non-empty list of symbols")
    _keys(cfg["rule"], f"{where}.rule", RULE_FIELDS)
    _num(cfg["rule"]["range_minutes"], f"{where}.rule.range_minutes", minimum=1, maximum=120, integer=True)
    _hhmm(cfg["rule"]["last_entry"], f"{where}.rule.last_entry")
    _num(cfg["rule"]["exit_buffer_minutes"], f"{where}.rule.exit_buffer_minutes", minimum=1, maximum=60,
         integer=True)
    _num(cfg["rule"]["target_r"], f"{where}.rule.target_r", minimum=0)
    _keys(cfg["scan"], f"{where}.scan", SCAN_FIELDS)
    for k in ("lookback", "min_history"):
        _num(cfg["scan"][k], f"{where}.scan.{k}", minimum=1, integer=True)
    for k in ("min_price", "min_dollar_volume", "min_rel_volume", "min_gap"):
        _num(cfg["scan"][k], f"{where}.scan.{k}")
    _num(cfg["capital"], f"{where}.capital", minimum=1)
    _num(cfg["loss_limit"], f"{where}.loss_limit", minimum=0.01)
    _keys(cfg["costs"], f"{where}.costs", COST_FIELDS)
    for k in COST_FIELDS:
        _num(cfg["costs"][k], f"{where}.costs.{k}", minimum=0)
    _num(cfg["stress_factor"], f"{where}.stress_factor", minimum=1)
    for k in ("fallback", "early_exit", "whole_shares"):
        _bool(cfg[k], f"{where}.{k}")
    ec = cfg["extra_closures"]
    if not isinstance(ec, list):
        raise SpecError(f"{where}.extra_closures: expected a list of dates")
    for i, d in enumerate(ec):
        _date(d, f"{where}.extra_closures[{i}]")


def check_spec(spec: Any) -> dict:
    """Validate a spec. Unknown fields are rejected, so a typo can't silently fall back to a default."""
    _keys(spec, "spec", SPEC_FIELDS)
    if not isinstance(spec["id"], str) or not ID_RE.match(spec["id"]):
        raise SpecError("spec.id: expected EXP-nnn")
    for k in ("title", "hypothesis", "primary_metric", "decision_rule"):
        if not isinstance(spec[k], str) or not spec[k].strip():
            raise SpecError(f"spec.{k}: expected text")
    _date(spec["declared"], "spec.declared")
    if spec["family"] != "intraday-orb":
        raise SpecError("spec.family: only 'intraday-orb' specs can be run so far")
    b = spec["baseline"]
    if b is not None and (not isinstance(b, str) or not (ID_RE.match(b) or BACKFILL_ID_RE.match(b))):
        raise SpecError("spec.baseline: expected null, EXP-nnn or BF-nnn")
    if spec["issue"] is not None:
        _num(spec["issue"], "spec.issue", minimum=1, integer=True)
    _keys(spec["data"], "spec.data", DATA_FIELDS)
    if spec["data"]["feed"] not in FEEDS - {"yahoo"}:
        raise SpecError("spec.data.feed: expected 'iex' or 'sip'")
    for k in ("adjustment", "dir", "universe"):
        if not isinstance(spec["data"][k], str) or not spec["data"][k]:
            raise SpecError(f"spec.data.{k}: expected text")
    m = spec["data"]["manifest_sha256"]
    if m is not None and not (isinstance(m, str) and re.fullmatch(r"[0-9a-f]{64}", m)):
        raise SpecError("spec.data.manifest_sha256: expected null or a sha256 hex digest")
    if spec["primary_metric"] not in PRIMARY_METRICS:
        raise SpecError(f"spec.primary_metric: expected one of {sorted(PRIMARY_METRICS)}")
    if spec["decision_rule"] not in DECISION_RULES:
        raise SpecError(f"spec.decision_rule: expected one of {sorted(DECISION_RULES)}")
    check_windows(spec["windows"], "spec.windows")
    check_config(spec["config"], "spec.config")
    if spec["config"]["scan"]["min_history"] > spec["config"]["scan"]["lookback"]:
        raise SpecError("spec.config.scan.min_history: must not exceed lookback")
    _num(spec["variant_budget_used"], "spec.variant_budget_used", minimum=1, integer=True)
    if spec["decision_rule"] == "protocol-v1" and spec["config"]["stress_factor"] != 2:
        raise SpecError("spec.config.stress_factor: protocol-v1 judges doubled costs, so it must be 2")
    return spec


def load_spec(path: str | Path) -> dict:
    try:
        spec = json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SpecError(f"{path}: not valid JSON ({exc})") from None
    return check_spec(spec)


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def config_sha256(spec: dict) -> str:
    """Hash of every frozen field of a spec (``FROZEN_FIELDS``)."""
    return hashlib.sha256(canonical({k: spec[k] for k in FROZEN_FIELDS})).hexdigest()


def data_manifest_sha256(directory: str | Path, symbols: list[str]) -> str:
    """Hash of the minute files a run reads, in #44's encoding (``research/measurement.py``):
    canonical JSON of ``{SYMBOL: sha256 of SYMBOL.csv}``, so the two hashes compare.

    Only computable where the data lives (marby's desktop): the data is never committed,
    so CI cannot see it.
    """
    digests = {}
    for sym in sorted(set(symbols)):
        h = hashlib.sha256()
        with (Path(directory) / f"{sym}.csv").open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        digests[sym] = h.hexdigest()
    return hashlib.sha256(canonical(digests)).hexdigest()


def spec_symbols(spec: dict) -> list[str]:
    """The files a spec reads: its watchlist plus SPY, the benchmark and clock."""
    watch = {s.strip().upper() for s in spec["config"]["watchlist"]}
    return sorted(watch | {"SPY"})


# --------------------------------------------------------------------------- registry lines

DECLARED_FIELDS = {"kind", "id", "declared_at", "commit", "config_sha256", "issue", "baseline",
                   "title", "variant_budget_used"}
RUN_FIELDS = {"kind", "id", "run_at", "commit", "config_sha256", "data_manifest_sha256", "data_dir_overridden",
              "window", "window_start", "window_end", "last_look", "last_look_prior_uses", "override_reason",
              "exploratory", "exploratory_reason", "account", "sessions", "unknown_sessions", "trades",
              "r_per_session", "trade_r_mean", "trade_r_ci95", "sharpe", "return_base", "return_stressed",
              "max_drawdown_stressed", "metrics", "decision"}
DECISION_FIELDS = {"kind", "id", "decided_at", "decision", "by", "evidence", "notes"}
BACKFILL_FIELDS = {"kind", "id", "title", "family", "variant", "run_on", "feed", "universe",
                   "windows", "results", "trades", "sharpe", "decision", "source", "issues", "notes"}


def check_line(line: Any, where: str = "line") -> dict:
    if not isinstance(line, dict) or "kind" not in line:
        raise SpecError(f"{where}: expected an object with a kind")
    kind = line["kind"]
    if kind == "declared":
        _keys(line, where, DECLARED_FIELDS)
        if not ID_RE.match(str(line["id"])):
            raise SpecError(f"{where}.id: expected EXP-nnn")
        if not re.fullmatch(r"[0-9a-f]{64}", str(line["config_sha256"])):
            raise SpecError(f"{where}.config_sha256: expected a sha256 hex digest")
    elif kind == "run":
        _keys(line, where, RUN_FIELDS)
        if not ID_RE.match(str(line["id"])):
            raise SpecError(f"{where}.id: expected EXP-nnn")
        if line["window"] not in WINDOW_NAMES:
            raise SpecError(f"{where}.window: expected one of {WINDOW_NAMES}")
        _bool(line["last_look"], f"{where}.last_look")
        _bool(line["exploratory"], f"{where}.exploratory")
        if line["last_look"] != (line["window"] == "last_look"):
            raise SpecError(f"{where}: last_look must be true exactly for the last_look window")
        if line["decision"] != "pending":
            raise SpecError(f"{where}.decision: a run line is written as pending; decide in a later line")
    elif kind == "decision":
        _keys(line, where, DECISION_FIELDS)
        if not (ID_RE.match(str(line["id"])) or BACKFILL_ID_RE.match(str(line["id"]))):
            raise SpecError(f"{where}.id: expected EXP-nnn or BF-nnn")
        if line["decision"] not in DECISIONS - {"pending"}:
            raise SpecError(f"{where}.decision: expected one of {sorted(DECISIONS - {'pending'})}")
    elif kind == "backfill":
        _keys(line, where, BACKFILL_FIELDS)
        if not BACKFILL_ID_RE.match(str(line["id"])):
            raise SpecError(f"{where}.id: expected BF-nnn")
        if line["family"] not in FAMILIES:
            raise SpecError(f"{where}.family: expected one of {sorted(FAMILIES)}")
        if line["feed"] not in FEEDS:
            raise SpecError(f"{where}.feed: expected one of {sorted(FEEDS)}")
        if line["decision"] not in DECISIONS:
            raise SpecError(f"{where}.decision: expected one of {sorted(DECISIONS)}")
        if not isinstance(line["windows"], list):
            raise SpecError(f"{where}.windows: expected a list")
        if line["results"] is not None and not line["windows"]:
            raise SpecError(f"{where}.windows: a line with results needs the windows they cover")
        for i, w in enumerate(line["windows"]):
            _keys(w, f"{where}.windows[{i}]", {"label", "start", "end"})
            check_window({"start": w["start"], "end": w["end"]}, f"{where}.windows[{i}]")
        if not isinstance(line["source"], str) or not line["source"].strip():
            raise SpecError(f"{where}.source: say where the result was reported")
    else:
        raise SpecError(f"{where}.kind: expected declared, run, decision or backfill, got {kind!r}")
    return line


def read_registry(path: str | Path = REGISTRY_PATH) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    lines = []
    for n, raw in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SpecError(f"{p.name} line {n}: not valid JSON ({exc})") from None
        lines.append(check_line(obj, f"{p.name} line {n}"))
    ids = [ln["id"] for ln in lines if ln["kind"] in ("backfill", "declared")]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise SpecError(f"{p.name}: declared or back-filled more than once: {dupes}")
    return lines


def append_line(line: dict, path: str | Path = REGISTRY_PATH) -> None:
    """Append-only: a line is never rewritten. A later line can supersede it."""
    check_line(line)
    with Path(path).open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(line, sort_keys=False, ensure_ascii=False) + "\n")


def declaration(lines: list[dict], exp_id: str) -> dict | None:
    return next((ln for ln in lines if ln["kind"] == "declared" and ln["id"] == exp_id), None)


def trial_counts(lines: list[dict]) -> dict:
    """How much has been tried, counted three ways, because no single count is the trial total.

    ``experiments`` counts ids (back-filled and declared). ``declared_variant_budget`` sums what
    each spec says it used. ``runs`` counts scored runs. A deflated Sharpe needs the number of
    independent trials, which is a judgement made from these, not one of them.
    """
    return {"experiments": len({ln["id"] for ln in lines if ln["kind"] in ("backfill", "declared")}),
            "declared_variant_budget": sum(ln["variant_budget_used"] for ln in lines if ln["kind"] == "declared"),
            "runs": sum(ln["kind"] == "run" for ln in lines),
            "exploratory_runs": sum(ln["kind"] == "run" and ln["exploratory"] for ln in lines)}


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def git_commit(root: Path = RESEARCH_DIR.parent) -> str | None:
    """The checked-out commit, read from .git without running git; None if unknown."""
    head = root / ".git" / "HEAD"
    try:
        ref = head.read_text(encoding="ascii").strip()
        if ref.startswith("ref: "):
            target = root / ".git" / ref[5:]
            if target.exists():
                return target.read_text(encoding="ascii").strip()
            packed = root / ".git" / "packed-refs"
            for row in packed.read_text(encoding="ascii").splitlines():
                if row.endswith(" " + ref[5:]):
                    return row.split()[0]
            return None
        return ref
    except OSError:
        return None


def declare(spec_path: str | Path, path: str | Path = REGISTRY_PATH, commit: str | None = None) -> dict:
    """Freeze a spec. Declaring the same spec again is a no-op; a changed spec needs a new id."""
    spec = load_spec(spec_path)
    digest = config_sha256(spec)
    lines = read_registry(path)
    prior = declaration(lines, spec["id"])
    if prior is not None:
        if prior["config_sha256"] != digest:
            raise SpecError(f"{spec['id']} is already declared with a different config "
                            f"({prior['config_sha256'][:12]} vs {digest[:12]}); give the changed spec a new id")
        return prior
    line = {"kind": "declared", "id": spec["id"], "declared_at": utc_now(),
            "commit": commit if commit is not None else git_commit(), "config_sha256": digest,
            "issue": spec["issue"], "baseline": spec["baseline"], "title": spec["title"],
            "variant_budget_used": spec["variant_budget_used"]}
    append_line(line, path)
    return line


def check_all(registry: str | Path = REGISTRY_PATH, experiments: str | Path = EXPERIMENTS_DIR) -> list[str]:
    """Problems with the committed registry and specs; empty when everything is consistent."""
    problems: list[str] = []
    try:
        lines = read_registry(registry)
    except SpecError as exc:
        return [str(exc)]
    specs = {}
    for p in sorted(Path(experiments).glob("EXP-*.json")):
        try:
            spec = load_spec(p)
        except SpecError as exc:
            problems.append(f"{p.name}: {exc}")
            continue
        if not p.name.startswith(spec["id"] + "-"):
            problems.append(f"{p.name}: file name must start with its id {spec['id']}")
        specs[spec["id"]] = spec
    for ln in lines:
        if ln["kind"] == "declared":
            spec = specs.get(ln["id"])
            if spec is None:
                problems.append(f"{ln['id']}: declared in the registry but no spec in experiments/")
            elif config_sha256(spec) != ln["config_sha256"]:
                problems.append(f"{ln['id']}: spec changed after it was declared")
        elif ln["kind"] == "run" and declaration(lines, ln["id"]) is None:
            problems.append(f"{ln['id']}: run line without a declaration")
        elif ln["kind"] == "decision" and not any(
                x["id"] == ln["id"] and x["kind"] in ("declared", "backfill") for x in lines):
            problems.append(f"{ln['id']}: decision for an id that was never declared or back-filled")
    return problems


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m research.registry", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="validate the registry and every spec")
    d = sub.add_parser("declare", help="freeze a spec by appending its declaration")
    d.add_argument("spec")
    sub.add_parser("list", help="one line per experiment, with the trial counts")
    m = sub.add_parser("manifest", help="print the data hash to put in a spec's data.manifest_sha256")
    m.add_argument("spec")
    m.add_argument("--data-dir", help="where the files are, if not at the spec's data.dir")
    args = p.parse_args(argv)
    try:
        if args.cmd == "check":
            problems = check_all()
            for msg in problems:
                print(f"problem: {msg}", file=sys.stderr)
            if not problems:
                print("registry and specs OK")
            return 1 if problems else 0
        if args.cmd == "manifest":
            spec = load_spec(args.spec)
            directory = Path(args.data_dir) if args.data_dir else RESEARCH_DIR.parent / spec["data"]["dir"]
            try:
                print(data_manifest_sha256(directory, spec_symbols(spec)))
            except OSError as exc:
                raise SpecError(f"cannot read the data: {exc}") from None
            return 0
        if args.cmd == "declare":
            line = declare(args.spec)
            print(f"{line['id']} declared, config {line['config_sha256'][:12]}")
            return 0
        lines = read_registry()
        for ln in lines:
            if ln["kind"] == "backfill":
                print(f"{ln['id']}  {ln['decision']:<12} {ln['title']}")
            elif ln["kind"] == "declared":
                print(f"{ln['id']}  declared     {ln['title']}")
            elif ln["kind"] == "decision":
                print(f"{ln['id']}  decided      {ln['decision']}")
            else:
                tag = " exploratory" if ln["exploratory"] else ""
                print(f"{ln['id']}  run {ln['window']:<11} r/session {ln['r_per_session']}{tag}")
        print("counts: " + ", ".join(f"{k} {v}" for k, v in trial_counts(lines).items()))
        return 0
    except SpecError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
