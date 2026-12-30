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
| `research/registry.jsonl` | The trial registry. One JSON line per declaration, run, decision or back-filled result. Append-only and committed. |
| `research/registry.py` | Validates specs and lines, hashes a spec, appends a declaration. |
| `research/run_experiment.py` | Runs a declared spec and appends the run line. Scoring is #44's `research/measurement.py`. |
| `reports/` | Full JSON reports. Already git-ignored. |

Standard library only, Python 3.10 or later, which is why specs are JSON.

## The rules

1. **Declare before you look.** Write the spec (hypothesis, frozen config,
   feed, windows with start and end dates, baseline, costs, primary metric,
   decision rule, variant budget) and freeze its data: run
   `python -m research.registry manifest SPEC` where the data lives and put the
   printed hash in `data.manifest_sha256`. Then run
   `python -m research.registry declare SPEC` before the first run. The
   declaration stores the hash of every frozen field, the baseline and the
   variant budget included.
2. **No drift.** `run_experiment` takes no strategy flags. Every setting comes
   from the spec, and a spec whose hash differs from its declaration is
   refused. A changed idea is a new experiment with a new id.
3. **Frozen code and data.** Before scoring, the runner checks that the
   checkout is clean and that `paperpilot/` and the research scoring code are
   unchanged since the declaration's commit, and that the data's hash matches
   the declared `data.manifest_sha256`. A spec without a declared manifest can
   only be run as exploratory. The data is hashed again after scoring. A run that fails a check is refused, unless it is given
   `--exploratory REASON`, which logs it as exploratory: it can inform, never
   decide.
4. **Every trial counts.** Failed, abandoned and back-filled variants all stay
   in the registry. A result is only readable next to what was tried, so
   `python -m research.registry list` prints three counts: experiment ids,
   the variant budget the specs declare, and scored runs. A deflated Sharpe
   needs the number of independent trials, which is a judgement made from
   these counts, not one of them. Each run line stores a Sharpe for it.
5. **One last look.** A run on the `last_look` window is logged with
   `"last_look": true`. A second last-look run of the same experiment is
   refused unless `--override-last-look REASON` is given, and that run is
   logged as exploratory. Every run line also counts the earlier last looks,
   by any experiment, on overlapping dates (`last_look_prior_uses`), because
   each one wears the window down.
6. **Already seen is not a holdout.** Every period below has been inspected.
   Use it to explore, never as proof.
7. **The final evaluation is forward paper only**, after a freeze (#46). A
   historical last look is a secondary check, never the go-live evidence.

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
| SIP minute, ten names | 2016-02-02 to 2020-12-31 scored (warm-up from 2016-01-04) | BF-011 to BF-014 |
| SIP minute, SPY | 2021 to 2023 | BF-016 (closing-hour momentum v2) |
| SIP minute, ten names | 2024 to 2026 (Phase 5; exact dates not recorded) | Phase 5 scanner backtest |
| IEX and SIP minute, ten names | 2026-07-30 to 2026-12-24 | BF-003 to BF-010 |

## Metrics in a run line

Scoring is #44's measurement layer (`research/measurement.py`), so there is
one definition of each metric. Its coverage policy is strict: a session where
any watchlist name lacks full minute bars, on the day or in the scanner's
lookback, is unknown, never a skip. Any unknown session nulls the whole-window
figures, and the observed-only figures stay labelled as conditional. The
headline fields are at the spec's stressed costs, because the decision rule
judges doubled costs; `metrics` holds #44's full summary at base and 2x.

| Field | Definition |
|---|---|
| `r_per_session` | R on a session with a trade, 0 on a known session without one, null if any session is unknown. **Primary metric.** |
| `trade_r_mean`, `trade_r_ci95` | R per trade, using #44's cost-aware planned loss (entry, modeled stop slippage and both fees), with a 95% week-block bootstrap interval, seed 27. |
| `unknown_sessions` | Sessions without full coverage. |
| `sharpe` | Annualised Sharpe of session returns, null if any session is unknown. |
| `return_base`, `return_stressed`, `max_drawdown_stressed` | Whole-window figures, null if any session is unknown. |
| `config_sha256` | Hash of the spec's frozen fields (family, baseline, data with its manifest, windows, config, primary metric, decision rule, variant budget). |
| `data_manifest_sha256` | The files' hash in #44's encoding: canonical JSON of `{SYMBOL: sha256 of SYMBOL.csv}` over the watchlist and SPY. Only computable where the data lives (marby's desktop): the data is never committed, so CI cannot check it. |
| `exploratory`, `exploratory_reason` | Set when a freeze check failed or a second last look was allowed. |

Baselines and paired differences (random pick, fixed symbol, same-minute SPY)
are in #44's `research/measurement.py` report. Early-exit specs are refused
for now, because #44 has no early-exit replay yet.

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
appending a `decision` line (`id`, `decided_at`, `decision`, `by`, `evidence`,
`notes`), never by editing one. protocol-v1 requires `stress_factor` 2, and
`r_per_session` is the only primary metric it supports.

## Registry and GitHub issues

The registry is the single record of what was run and how it came out. Issues
hold the plan and the discussion. Each spec names its issue (`"issue": 29`),
and an issue's experiment is finished when the registry has its decision. Link
the experiment id from the issue, and don't copy results into the issue.

## Back-filled results

`BF-001` to `BF-017` record every variant run before the registry existed, all
of them exploratory evidence: daily and weekly 200-day, the strict scanner on
IEX and on SIP, the IEX vs SIP feed check and volume-gate comparison, the
fallback pick, early exit, range width, the loss cooldown (both periods), the
2016 to 2020 SIP runs, the 200-day split, and closing-hour momentum v1 and v2.
Each line says where the result was reported. Figures are copied as reported,
not rerun. `BF-017` adds the volume-gate figures that `BF-006` lacked, as a
later line rather than an edit. `BF-015` (momentum v1) has no figures, because
nobody has a verified v1 result.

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
  "data": {"feed": "iex", "adjustment": "split", "dir": "data/minute-iex", "universe": "top50-dv20-v1",
           "manifest_sha256": "<printed by python -m research.registry manifest SPEC>"},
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
python -m research.registry manifest research/experiments/EXP-001-wide-baseline.json   # where the data lives
python -m research.registry declare research/experiments/EXP-001-wide-baseline.json
python -m research.run_experiment research/experiments/EXP-001-wide-baseline.json --window development
python -m research.run_experiment research/experiments/EXP-001-wide-baseline.json --window last_look
python -m research.registry list                        # every trial and the count
```
