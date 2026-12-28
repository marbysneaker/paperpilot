"""Read-only IEX vs SIP check for the 9:45 scanner (issue #28).

The live worker reads IEX bars; the scanner backtest used SIP. This runs the
repo's own scanner and entry rule, unchanged, on each feed's minute bars and
prints, per session, the strict pick and whether an entry signal fires, then
a pass/fail verdict:

- PASS: at least 90% of sessions show the same entry signal (same symbol, or
  no entry on both feeds), and IEX agrees with every live scan given with --live.
- FAIL: under 80% the same, or IEX disagrees with a live scan.
- LOOK INTO IT: 80% to under 90%.
- NOT EVALUABLE: a watchlist symbol is missing from either folder, a --live
  date was not scored (outside the data, the warm-up or --from), or nothing
  was compared.

"Entry signal" means the backtest's next-minute fill would happen; it says
nothing about real fills, which #28 covers separately. Agreement on days
where either feed has an entry is reported next to the headline rate,
because days with no entry on both feeds make the headline look better.

Offline only: no network, no keys, no orders. It reads CSVs from
scripts/download_minute_bars.py and writes nothing.

    python -m scripts.compare_feeds data/feedcheck-sip data/feedcheck-iex \
        --live 2026-12-22=none --live 2026-12-23=none --live 2026-12-24=none
"""

from __future__ import annotations

import argparse
import statistics
from datetime import date
from pathlib import Path

from paperpilot.exchange_calendar import sessions_between
from paperpilot.intraday.bars import SymbolData, load_dir
from paperpilot.intraday.cli import DEFAULT_WATCHLIST
from paperpilot.intraday.strategy import RuleConfig, ScanConfig, candidates, find_entry, opening_range

PASS_AT = 0.90
FAIL_BELOW = 0.80
NONE = "none"


def day_result(universe: dict[str, SymbolData], d: date, rule: RuleConfig, scan: ScanConfig):
    """(strict pick or 'none', traded symbol or 'none', {symbol: candidate})."""
    cands = candidates(universe, d, rule, scan)
    top = cands[0] if cands else None
    sig = find_entry(top.symbol, universe[top.symbol].days[d], d, rule) if top else None
    return (top.symbol if top else NONE), (top.symbol if sig else NONE), {c.symbol: c for c in cands}


def verdict(rate: float, sessions: int, *, live_misses=(), live_unscored=(), missing_symbols=()) -> str:
    if missing_symbols or live_unscored or not sessions:
        return "NOT EVALUABLE"
    if live_misses or rate < FAIL_BELOW:
        return "FAIL"
    return "PASS" if rate >= PASS_AT else "LOOK INTO IT"


def correlation(pairs: list[tuple[float, float]]) -> float | None:
    """Pearson correlation, or None when it can't be computed (too few pairs, a constant series)."""
    if len(pairs) < 3:
        return None
    try:
        return statistics.correlation(*zip(*pairs))
    except statistics.StatisticsError:
        return None


def coverage(data: SymbolData, days: list[date]) -> tuple[int, int]:
    """(sessions with no bars at all, regular-hours minutes present) over ``days``."""
    missing = sum(1 for d in days if not data.days.get(d))
    return missing, sum(len(data.days.get(d) or []) for d in days)


def compare(sip: dict[str, SymbolData], iex: dict[str, SymbolData], *, start: date | None = None,
            live: dict[date, str] | None = None, rule: RuleConfig | None = None,
            scan: ScanConfig | None = None, symbols: list[str] | None = None) -> dict:
    rule, scan, live = rule or RuleConfig(), scan or ScanConfig(), live or {}
    wanted = sorted(symbols or set(sip) | set(iex))
    missing_symbols = {f: [x for x in wanted if x not in u] for f, u in (("sip", sip), ("iex", iex))}
    missing_symbols = {f: v for f, v in missing_symbols.items() if v}
    present = [x for x in wanted if x in sip and x in iex]
    sip = {x: sip[x] for x in present}
    iex = {x: iex[x] for x in present}
    if "SPY" not in present:
        days, sip_only, iex_only, absent_both = [], [], [], []
    else:
        spy_sip, spy_iex = set(sip["SPY"].dates), set(iex["SPY"].dates)
        days = sorted(spy_sip & spy_iex)
        # Only sessions with SPY bars on both feeds are compared; surface the rest.
        sip_only, iex_only = sorted(spy_sip - spy_iex), sorted(spy_iex - spy_sip)
        seen = spy_sip | spy_iex
        absent_both = [d for d in sessions_between(min(seen), max(seen)) if d not in seen]
    # Skip the scanner's warm-up, as the backtest does.
    days = [d for i, d in enumerate(days) if i >= scan.lookback and (start is None or d >= start)]
    rows, relv, or_bp = [], [], []
    scored = set(days)
    live_unscored = sorted(d for d in live if d not in scored)
    for d in days:
        ps, ts, cs = day_result(sip, d, rule, scan)
        pi, ti, ci = day_result(iex, d, rule, scan)
        lv = live.get(d)
        rows.append({"date": d, "sip_pick": ps, "iex_pick": pi, "sip_trade": ts, "iex_trade": ti, "live": lv,
                     "same": ts == ti and (lv is None or lv == pi)})
        for sym in set(cs) & set(ci):
            relv.append((cs[sym].rel_volume, ci[sym].rel_volume))
        for sym in present:
            bs, bi = sip[sym].days.get(d), iex[sym].days.get(d)
            rs = opening_range(bs, d, rule) if bs else None
            ri = opening_range(bi, d, rule) if bi else None
            if rs and ri:
                or_bp.append(abs(rs.high - ri.high) / rs.high * 1e4)
    n = len(rows)
    same_trade = sum(r["sip_trade"] == r["iex_trade"] for r in rows)
    same_pick = sum(r["sip_pick"] == r["iex_pick"] for r in rows)
    active = [r for r in rows if r["sip_trade"] != NONE or r["iex_trade"] != NONE]
    active_same = sum(r["sip_trade"] == r["iex_trade"] for r in active)
    live_misses = [r["date"] for r in rows if r["live"] is not None and r["live"] != r["iex_pick"]]
    rate = same_trade / n if n else 0.0
    return {
        "symbols": present, "missing_symbols": missing_symbols, "live_unscored": live_unscored,
        "spy_sip_only": sip_only, "spy_iex_only": iex_only, "absent_both": absent_both,
        "coverage": {f: {x: coverage(u[x], days) for x in present} for f, u in (("sip", sip), ("iex", iex))},
        "sessions": n, "rows": rows, "same_trade": same_trade, "same_pick": same_pick,
        "active_days": len(active), "active_same": active_same,
        "rate": rate, "live_misses": live_misses,
        "verdict": verdict(rate, n, live_misses=live_misses, live_unscored=live_unscored,
                           missing_symbols=missing_symbols),
        "picks": (sum(r["sip_pick"] != NONE for r in rows), sum(r["iex_pick"] != NONE for r in rows)),
        "trades": (sum(r["sip_trade"] != NONE for r in rows), sum(r["iex_trade"] != NONE for r in rows)),
        "or_high_bp": (statistics.median(or_bp), max(or_bp)) if or_bp else None,
        "rel_volume_corr": correlation(relv),
        "rel_volume_pairs": len(relv),
    }


def render(res: dict) -> str:
    n = res["sessions"]
    out = [f"symbols: {', '.join(res['symbols'])}"]
    for feed, syms in res["missing_symbols"].items():
        out.append(f"MISSING from {feed}: {', '.join(syms)}")
    if res["live_unscored"]:
        out.append("live dates NOT scored (outside the data, warm-up or --from): "
                   + ", ".join(str(d) for d in res["live_unscored"]))
    if not n:
        return "\n".join(out + ["sessions compared: 0", f"verdict: {res['verdict']}"])
    rows = res["rows"]
    active = res["active_days"]
    for label, key in (("SPY sessions only in SIP (not compared)", "spy_sip_only"),
                       ("SPY sessions only in IEX (not compared)", "spy_iex_only"),
                       ("calendar sessions missing from both feeds", "absent_both")):
        found = res[key]
        out.append(f"{label}: {len(found)}" + (" (" + ", ".join(str(d) for d in found) + ")" if found else ""))
    out += [
        f"sessions compared: {n} ({rows[0]['date']} to {rows[-1]['date']}), matched sessions only",
        f"same entry signal (symbol, or none on both): {res['same_trade']}/{n} = {res['rate']:.1%}",
        f"same entry on days either feed has one: {res['active_same']}/{active}"
        + (f" = {res['active_same'] / active:.1%}" if active else ""),
        f"same strict pick: {res['same_pick']}/{n} = {res['same_pick'] / n:.1%}",
        f"days with a pick: SIP {res['picks'][0]}, IEX {res['picks'][1]}",
        f"days with an entry signal: SIP {res['trades'][0]}, IEX {res['trades'][1]}",
    ]
    for feed in ("sip", "iex"):
        cov = res["coverage"][feed]
        gaps = {x: m for x, (m, _) in cov.items() if m}
        out.append(f"{feed.upper()} minutes: {sum(b for _, b in cov.values()):,}; sessions with no bars: "
                   + (", ".join(f"{x} {m}" for x, m in gaps.items()) if gaps else "none"))
    if res["or_high_bp"]:
        out.append(f"opening-range high, IEX vs SIP: median {res['or_high_bp'][0]:.1f} bp apart, "
                   f"worst {res['or_high_bp'][1]:.1f} bp")
    if res["rel_volume_corr"] is None:
        out.append("relative volume correlation: unavailable")
    else:
        out.append(f"relative volume where both feeds passed: correlation {res['rel_volume_corr']:.2f} "
                   f"(n={res['rel_volume_pairs']})")
    if res["live_misses"]:
        out.append("IEX disagrees with the live scan on: " + ", ".join(str(d) for d in res["live_misses"]))
    out.append(f"verdict: {res['verdict']} (pass: >= {PASS_AT:.0%} same entry signal and IEX matches every "
               f"live scan; fail: < {FAIL_BELOW:.0%} or a live mismatch; not evaluable: missing symbol or "
               f"unscored live date)")
    out += ["", "date        sip_pick iex_pick sip_entry iex_entry live"]
    for r in rows:
        flag = "" if r["same"] else "  <-- differs"
        out.append(f"{r['date']}  {r['sip_pick']:8} {r['iex_pick']:8} {r['sip_trade']:9} {r['iex_trade']:9} "
                   f"{r['live'] or ''}{flag}")
    return "\n".join(out)


def parse_live(items: list[str]) -> dict[date, str]:
    live = {}
    for item in items:
        day, _, sym = item.partition("=")
        if not sym:
            raise ValueError(f"--live wants DATE=SYMBOL or DATE=none, got {item!r}")
        live[date.fromisoformat(day)] = sym.strip().upper() if sym.strip().lower() != NONE else NONE
    return live


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("sip_dir", nargs="?", default="data/feedcheck-sip")
    p.add_argument("iex_dir", nargs="?", default="data/feedcheck-iex")
    p.add_argument("--from", dest="start", type=date.fromisoformat, default=None,
                   help="first session to compare (default: after the scanner's warm-up)")
    p.add_argument("--symbols", default=",".join(DEFAULT_WATCHLIST),
                   help="symbols that must be in both folders (default: the live watchlist)")
    p.add_argument("--live", action="append", default=[], metavar="DATE=SYMBOL|none",
                   help="a live 9:45 scan result to check IEX against (repeatable)")
    args = p.parse_args(argv)
    watch = [x.strip().upper() for x in args.symbols.split(",") if x.strip()]

    def load(folder: str) -> dict[str, SymbolData]:
        have = [x for x in watch if (Path(folder) / f"{x}.csv").exists()]
        return load_dir(folder, have) if have else {}

    res = compare(load(args.sip_dir), load(args.iex_dir), start=args.start, live=parse_live(args.live),
                  symbols=watch)
    print(render(res))
    return 0 if res["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
