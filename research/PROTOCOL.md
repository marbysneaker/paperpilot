# Research protocol and trial registry (issue #27)

How PaperPilot judges a strategy change, so that a lucky backtest is not mistaken
for an edge. Research only: nothing in `research/` places orders, reads keys or
touches AWS, and this folder sits outside `paperpilot/` so a change here never
ships a new copy of the bots (both Lambdas bundle only `paperpilot/` and
`scripts/download_spy.py`, `infra/lib/paperpilot-stack.ts`).

Adapted from sections 2 and 3 of Kiro's strategy plan (A-01), with the team's
Dec 29 review notes on #27.

## Files

| Path | What it is |
|---|---|
| `research/PROTOCOL.md` | This file. |
| `research/experiments/EXP-<nnn>-<slug>.json` | One spec per experiment, written before the run. |
| `research/registry.jsonl` | The trial registry. One JSON line per declaration, run or back-filled result. Append-only and committed. |
| `research/registry.py` | Validates specs and lines, hashes a spec, appends a declaration. |
| `research/run_experiment.py` | Runs a declared spec and appends the run line. |
| `reports/` | Full JSON reports. Already git-ignored. |

Standard library only, Python 3.10 or later, which is why specs are JSON.

## The rules

1. **Declare before you look.** Write the spec (hypothesis, frozen config,
   feed, windows with start and end dates, baseline, costs, primary metric,
   decision rule) and run `python -m research.registry declare SPEC` before the
   first run. The declaration stores the spec's hash.
2. **No drift.** `run_experiment` takes no strategy flags. Every setting comes
   from the spec, and a spec whose hash differs from its declaration is
   refused. A changed idea is a new experiment with a new id.
3. **Every trial counts.** Failed, abandoned and back-filled variants all stay
   in the registry. A result is only readable next to the number of things
   tried (`python -m research.registry list` prints the count). Each run line
   stores a Sharpe so a deflated or probabilistic Sharpe can be computed for any
   finalist from the trial count.
4. **One last look.** A run on the `last_look` window is logged with
   `"last_look": true`. A second last-look run of the same experiment is
   refused unless `--override-last-look REASON` is given, and the reason is
   written into the registry.
5. **Already seen is not a holdout.** Every period below has been inspected.
   Use it to explore, never as proof.
6. **The only clean holdout is forward paper** after a freeze (#46).

## Windows

Every spec gives each window an explicit start and end date. The scanner's
history comes from sessions before the start, so the data must hold at least
`lookback` sessions before it, and must reach the window's last session.

| Window | Use |
|---|---|
| `development` | Running and choosing variants; walk-forward folds. |
| `last_look` (optional) | One confirmation run per chosen variant. Never used to choose. |
| Forward paper | After the freeze in #46. The only clean holdout. |

Proposed dates, to fix once B-02 (#14) measures how far back Alpaca's IEX
history goes:

| Window | Dates | Note |
|---|---|---|
| Development | First IEX date through 2025-12-31 | Expected to start in 2020 (IEX history on Alpaca is thought to begin then; to be measured). Shorter than three years means wider intervals. |
| Last look | 2026-01-02 through 2026-12-24 | Not clean for the current ten names and rule: 2026 has been inspected. Cleaner for a wider universe and for new rules. |

### Periods already inspected

| Data | Dates | Seen in |
|---|---|---|
| SPY daily (Yahoo) | 1993-01-29 to 2026-12-18, every year | BF-001, BF-002, Grok Bot's Dec 27 rerun from 2019 |
| SIP minute, ten names | 2016 to 2020 | BF-011 to BF-014 |
| SIP minute, SPY | 2021 to 2023 | BF-016 (closing-hour momentum v2) |
| SIP minute, ten names | 2024 to 2026 (Phase 5; exact dates not recorded) | Phase 5 scanner backtest |
| IEX and SIP minute, ten names | 2026-07-30 to 2026-12-24 | BF-003 to BF-010 |

## Metrics in a run line

All R figures are at the spec's stressed costs, because the decision rule
judges doubled costs.

| Field | Definition |
|---|---|
| `mean_r` | Mean of R per trade: `pnl / (shares x (entry_price - stop))`. |
| `r_per_session` | R on a session with a trade, 0 without one. **Primary metric.** |
| `ci_low`, `ci_high` | 95% bootstrap interval on `r_per_session`, resampling whole ISO weeks, 10,000 draws, seed 27. Null with fewer than two weeks. |
| `trade_rate` | Trades divided by sessions. |
| `sharpe` | Annualised Sharpe of the account's session returns. |
| `net_return`, `net_return_stressed`, `max_drawdown` | As the backtest reports them. |
| `config_sha256` | Hash of the spec's frozen fields (family, data, windows, config, primary metric, decision rule). |
| `data_manifest_sha256` | Hash of each minute file's name and content. Only computable where the data lives (marby's desktop): the data is never committed, so CI cannot check it. |

The richer metrics and baselines (random pick, watchlist average, paired
differences) belong to #44 and will be added to run lines there.

## Decision rule (`protocol-v1`)

A variant replaces its baseline only if all three hold:

1. On the development window, at doubled costs, the 95% interval of the paired
   difference in R per session (variant minus baseline, same sessions) is above
   zero.
2. The difference has the same sign in most calendar years of the window.
3. On the last-look window, the difference is zero or better. Checked once and
   logged.

Anything else is recorded and dropped. Turning a variant on in paper is still
marby's decision.

A run line is written with `"decision": "pending"`. The decision is recorded by
appending a later line, never by editing one.

## Registry and GitHub issues

The registry is the single record of what was run and how it came out. Issues
hold the plan and the discussion. Each spec names its issue (`"issue": 29`),
and an issue's experiment is finished when the registry has its decision. Link
the experiment id from the issue, and don't copy results into the issue.

## Back-filled results

`BF-001` to `BF-016` record every variant run before the registry existed:
daily and weekly 200-day, the strict scanner on IEX and on SIP, the IEX vs SIP
feed check and volume-gate comparison, the fallback pick, early exit, range
width, the loss cooldown (both periods), the 2016 to 2020 SIP runs, the 200-day
split, and closing-hour momentum v1 and v2. Each line says where the result
was reported. Figures are copied as reported, not rerun. Two lines have no
figures yet (`BF-006` volume gate, `BF-015` momentum v1): add them in a later
line when found.

## Spec format

```json
{
  "id": "EXP-001",
  "title": "Wide universe baseline",
  "hypothesis": "A point-in-time top-50 universe gives a strict pick on most sessions without lowering R per trade.",
  "declared": "2027-01-04",
  "family": "intraday-orb",
  "baseline": "BF-003",
  "issue": 14,
  "data": {"feed": "iex", "adjustment": "split", "dir": "data/minute-iex", "universe": "top50-dv20-v1"},
  "windows": {
    "development": {"start": "2020-08-03", "end": "2025-12-31"},
    "last_look": {"start": "2026-01-02", "end": "2026-12-24"}
  },
  "config": {
    "watchlist": ["SPY", "QQQ", "AAPL"],
    "rule": {"range_minutes": 15, "last_entry": "12:00", "exit_buffer_minutes": 5, "target_r": 0},
    "scan": {"lookback": 20, "min_history": 10, "min_price": 5, "min_dollar_volume": 20000000,
             "min_rel_volume": 1.5, "min_gap": 0},
    "capital": 500, "loss_limit": 25,
    "costs": {"bps": 1, "slippage": 0.01, "commission": 0},
    "stress_factor": 2, "fallback": false, "early_exit": false, "whole_shares": false,
    "extra_closures": []
  },
  "primary_metric": "r_per_session",
  "decision_rule": "protocol-v1",
  "variant_budget_used": 1
}
```

Every field is required and unknown fields are rejected, so a typo cannot fall
back to a default. The dates above are an example, not the fixed windows.

## Commands

```sh
python -m research.registry check                       # CI runs this through the tests
python -m research.registry declare research/experiments/EXP-001-wide-baseline.json
python -m research.run_experiment research/experiments/EXP-001-wide-baseline.json --window development
python -m research.run_experiment research/experiments/EXP-001-wide-baseline.json --window last_look
python -m research.registry list                        # every trial and the count
```
