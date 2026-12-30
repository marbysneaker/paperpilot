# Offline measurement harness (#44)

This module is outside the packaged `paperpilot/` tree. It reads local
data only, does not call Alpaca/AWS, and does not change a strategy, schedule,
or deployment setting. It is a reference measurement layer, **not** the
validated fill or scanner parity model (#28/#45). Do not use it to promote a
strategy until #27, #28, #30, #45 and #46 are agreed and a fresh window is frozen.

## Run a synthetic smoke test

Save the following as a private local `spec.json` (e.g. under ignored
`reports/`). These parameters are for the synthetic fixture only.

```json
{
  "commit": "synthetic-fixture",
  "feed": "synthetic",
  "window_start": "2026-12-14",
  "window_end": "2026-12-16",
  "watchlist": ["SPY", "AAPL", "MSFT"],
  "rule": {"range_minutes": 15, "last_entry": "12:00", "target_r": 0},
  "scan": {"lookback": 2, "min_history": 2, "min_dollar_volume": 0},
  "costs": {"bps": 1, "slippage": 0.01, "commission": 0},
  "capital": 500,
  "loss_limit": 25,
  "whole_shares": false,
  "fixed_symbol": "SPY",
  "seeds": [7, 13, 29],
  "bootstrap_seed": 99,
  "draws": 1000,
  "duration_tolerance": 15,
  "trial_family": ["synthetic smoke test"],
  "data_manifest_sha256": null
}
```

From the repo root, `python -m research.measurement reports/spec.json --synthetic`.
To test: `python -m pytest tests/test_research_measurement.py -q`.

For authorized real-data studies, the registry must first freeze the actual
checkout revision (full SHA), feed, sorted universe, inclusive session dates,
costs, actual data manifest hash, and finite trial family. Run with
`--data <local-directory>` instead of `--synthetic`. The manifest is the
canonical SHA-256 of a JSON mapping symbol to SHA-256 of the full corresponding
CSV bytes: `canonical_hash({symbol: file_digest, ...})`. The tool rejects a
different declared revision or data hash. Keep the checkout clean; the recorded
revision is not a proof that uncommitted modifications were absent. Never
commit actual market data, individual real-data ledger exports or credentials.
Save JSON output locally in ignored reports. The report records the exact
spec, config digest, manifest, declared family and all actual account/cost
lanes. #27 should own the registry/backfill; this is not a competing registry.

## Measures and controls

- Calendar session rows are filled, no pick, no signal, size refused or
  missing. No-trade R is 0 only when observed. Unknown evidence is null; overall
  return, drawdown, R per session and Sharpe are null if coverage is incomplete.
  Observed-only statistics continue with conditional simulated cash and are
  explicitly labelled, not a full-period return. The conservative shared
  coverage mask requires every minute for every name and all preceding
  lookback sessions. This is intentionally strict, particularly for IEX
  thin/absent bars; it is not evidence that a missing minute was a missed
  trade. The mask censors comparisons, never changes which name gets ranked.
  #28/#45 must define the validated coverage/fill policy before real evaluation.
- Each account uses the same reference signal, next available bar open,
  cash-based sizing and exit semantics with independent compounded cash.
  The one-position flat-at-close T+1 model makes prior day's sale proceeds
  available next session. R = net P&L / modeled stop loss for the actual
  reference-model share size, including entry slippage in fill price, exit
  slippage and both fees. A gap through a stop may be < -1R. Show dollars,
  returns, drawdown, counts, time held, worst loss and costs alongside R.
- Strict vs combined; fixed-symbol always and fixed-symbol only on strict
  pick days; seeded uniform random from strict qualifiers, all liquidity-
  eligible names, and all eligible names on strict pick days. Random draws
  use a stable sorted pool and date-keyed seed at scan time, never future
  prices/returns or whether a breakout occurred. Random eligible across all
  sessions vs combined isolates ranking in the broader pool; random eligible
  on strict-pick days vs strict controls opportunity frequency but not
  qualification. All seed outcomes and their quantiles are reported, never
  the best seed alone. Small seed sets give coarse percentiles.
- Paired differences on identical sessions (strict or combined minus
  benchmark), in net dollars, session return, and R. Calendar-week cluster
  bootstrap samples whole observed paired weeks with replacement, fixed seed,
  95% percentile interval for mean differences; uncertainty is conditional
  on observed paired sessions and is not proof of future profit. One observed
  week yields no interval. A trade-conditioned R interval uses only filled
  trades and reports missing sessions separately. A retrospective matched
  subset requires both filled and holding times within the declared
  tolerance; report omitted pairs. This is descriptive, not an executable
  control. Return per dollar-hour against equal-notional SPY bought/sold at
  the same minute opens is another retrospective exposure control. Actual
  intrabar stop timing is unknown.
- SPY price-only buy and hold uses the reference model's first open/last
  close and costs. Cash context is flat, no interest. Optional
  `--spy-total-returns <JSON>` maps explicit date to gross close-to-close
  total return with dividends reinvested. It is a separate contextual
  benchmark (different endpoint and cost conventions), null if incomplete;
  the input hash is recorded. No dividend estimate is invented.
- Base and doubled costs. No live changes or promotion decision. Real data
  windows already inspected remain exploratory. #27 must log the earlier
  results (including closing-hour momentum, range-width, cooldown, older SIP
  baseline, 200-day split, and other studies) and specify the untouched
  evaluation; do not run new parameter variants on the final evaluation.
