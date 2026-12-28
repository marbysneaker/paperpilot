"""Read-only IEX vs SIP check for the 9:45 scanner (issue #28).

The live worker reads IEX bars; the scanner backtest used SIP. This runs the
repo's own scanner and entry rule, unchanged, on each feed's minute bars and
prints, per session, the strict pick and whether an entry signal fires, then
a pass/fail verdict:

- PASS: at least 90% of sessions show the same trade (same symbol, or no trade
  on both feeds), and IEX agrees with every live scan given with --live.
- FAIL: under 80% the same, or IEX disagrees with a live scan.
- LOOK INTO IT: 80% to under 90%.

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


def compare(sip: dict[str, SymbolData], iex: dict[str, SymbolData], *, start: date | None = None,
            live: dict[date, str] | None = None, rule: RuleConfig | None = None,
            scan: ScanConfig | None = None) -> dict:
    rule, scan, live = rule or RuleConfig(), scan or ScanConfig(), live or {}
    symbols = sorted(set(sip) & set(iex))
    sip = {s: sip[s] for s in symbols}
    iex = {s: iex[s] for s in symbols}
    days = sorted(set(sip["SPY"].dates) & set(iex["SPY"].dates))
    # Skip the scanner's warm-up, as the backtest does.
    days = [d for i, d in enumerate(days) if i >= scan.lookback and (start is None or d >= start)]
    rows, relv, or_bp = [], [], []
    for d in days:
        ps, ts, cs = day_result(sip, d, rule, scan)
        pi, ti, ci = day_result(iex, d, rule, scan)
        lv = live.get(d)
        rows.append({"date": d, "sip_pick": ps, "iex_pick": pi, "sip_trade": ts, "iex_trade": ti, "live": lv,
                     "same": ts == ti and (lv is None or lv == pi)})
        for sym in set(cs) & set(ci):
            relv.append((cs[sym].rel_volume, ci[sym].rel_volume))
        for sym in symbols:
            bs, bi = sip[sym].days.get(d), iex[sym].days.get(d)
            rs = opening_range(bs, d, rule) if bs else None
            ri = opening_range(bi, d, rule) if bi else None
            if rs and ri:
                or_bp.append(abs(rs.high - ri.high) / rs.high * 1e4)
    n = len(rows)
    same_trade = sum(r["sip_trade"] == r["iex_trade"] for r in rows)
    same_pick = sum(r["sip_pick"] == r["iex_pick"] for r in rows)
    live_misses = [r["date"] for r in rows if r["live"] is not None and r["live"] != r["iex_pick"]]
    rate = same_trade / n if n else 0.0
    if not n:
        verdict = "NOT EVALUABLE"
    elif live_misses or rate < FAIL_BELOW:
        verdict = "FAIL"
    elif rate >= PASS_AT:
        verdict = "PASS"
    else:
        verdict = "LOOK INTO IT"
    return {
        "symbols": symbols, "sessions": n, "rows": rows, "same_trade": same_trade, "same_pick": same_pick,
        "rate": rate, "live_misses": live_misses, "verdict": verdict,
        "picks": (sum(r["sip_pick"] != NONE for r in rows), sum(r["iex_pick"] != NONE for r in rows)),
        "trades": (sum(r["sip_trade"] != NONE for r in rows), sum(r["iex_trade"] != NONE for r in rows)),
        "or_high_bp": (statistics.median(or_bp), max(or_bp)) if or_bp else None,
        "rel_volume_corr": statistics.correlation(*zip(*relv)) if len(relv) > 2 else None,
        "rel_volume_pairs": len(relv),
    }


def render(res: dict) -> str:
    n = res["sessions"]
    out = [f"symbols: {', '.join(res['symbols'])}"]
    if not n:
        return "\n".join(out + ["sessions compared: 0", "verdict: NOT EVALUABLE"])
    rows = res["rows"]
    out += [
        f"sessions compared: {n} ({rows[0]['date']} to {rows[-1]['date']})",
        f"same trade (symbol, or no trade on both): {res['same_trade']}/{n} = {res['rate']:.1%}",
        f"same strict pick: {res['same_pick']}/{n} = {res['same_pick'] / n:.1%}",
        f"days with a pick: SIP {res['picks'][0]}, IEX {res['picks'][1]}",
        f"days with a trade: SIP {res['trades'][0]}, IEX {res['trades'][1]}",
    ]
    if res["or_high_bp"]:
        out.append(f"opening-range high, IEX vs SIP: median {res['or_high_bp'][0]:.1f} bp apart, "
                   f"worst {res['or_high_bp'][1]:.1f} bp")
    if res["rel_volume_corr"] is not None:
        out.append(f"relative volume where both feeds passed: correlation {res['rel_volume_corr']:.2f} "
                   f"(n={res['rel_volume_pairs']})")
    if res["live_misses"]:
        out.append("IEX disagrees with the live scan on: " + ", ".join(str(d) for d in res["live_misses"]))
    out.append(f"verdict: {res['verdict']} (pass: >= {PASS_AT:.0%} same trade and IEX matches every live scan; "
               f"fail: < {FAIL_BELOW:.0%} or a live mismatch)")
    out += ["", "date        sip_pick iex_pick sip_trade iex_trade live"]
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
    p.add_argument("--live", action="append", default=[], metavar="DATE=SYMBOL|none",
                   help="a live 9:45 scan result to check IEX against (repeatable)")
    args = p.parse_args(argv)
    watch = [s for s in DEFAULT_WATCHLIST
             if (Path(args.sip_dir) / f"{s}.csv").exists() and (Path(args.iex_dir) / f"{s}.csv").exists()]
    if "SPY" not in watch:
        p.error("both folders need SPY.csv (download both feeds first)")
    res = compare(load_dir(args.sip_dir, watch), load_dir(args.iex_dir, watch), start=args.start,
                  live=parse_live(args.live))
    print(render(res))
    return 0 if res["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
