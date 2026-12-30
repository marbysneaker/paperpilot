# PP-45: Scanner feature parity and journal evidence

Offline acceptance package for issues #15 and #28, and the parity gate before
#14. This module sits beside `research/measurement.py` (#44), outside the
packaged `paperpilot/` tree. It records what the live 09:45 scan and the
backtest scanner do with the same sanitized one-minute bars. It does not
change worker aggregation, schedules, screening rules, deployed configuration,
AWS, broker orders, or secrets.

Reproduce:

```bash
python -m research.scanner_parity
python -m pytest -q tests/test_scanner_parity.py
```

## Frozen baseline (before #14)

| Input | Value |
| --- | --- |
| Baseline commit | `3bb2bbaf4f6f1c6b6e9a5a66e60278a460cbcd1f` (`main` at the start of #45) |
| Rule | `range_minutes=15`, `last_entry=12:00`, `exit_buffer_minutes=5`, `target_r=0` |
| Scan | `lookback=20`, `min_history=10`, `min_price=5`, `min_dollar_volume=20_000_000`, `min_rel_volume=1.5`, `min_gap=0` |
| Watchlist | live and backtest defaults: SPY, QQQ, AAPL, MSFT, NVDA, AMZN, META, GOOGL, TSLA, AMD |
| Fixture watchlist | SPY, AAA, BBB (sanitized names) |
| `WorkerConfig.fallback_pick` | `False` (paper deploy uses `PAPER_FALLBACK_DEFAULT`; not changed here) |
| Config id, fixture watchlist, strict / fallback | `a51561369b5a24f4` / `3d1850ae097cec9f` |
| Scan as-of | 09:45 America/New_York |
| Source feed | `fixture-1min` (synthetic). Live worker feed remains IEX; not re-read here. |

The harness calls `live.handle` / `live.do_scan` and `strategy.candidates` /
`pick_with_fallback` unchanged. Live history is 15-minute bars aggregated from
the same minutes the backtest reads.

Observed live feature values come from the arguments of the
`evaluate_candidate` calls the worker actually made, keyed by symbol and by
strict or fallback pass. A later refetch is not used. Symbols the worker never
evaluated keep unknown features. Outcomes come from worker STATE: pick,
`pick_type`, candidates, fallback candidates, and skip reasons.

## What matched

On complete, constant-price minutes (`complete_flat`):

- Opening-range volume, prior close, gap, relative volume, dollar volume,
  history counts, rank/tie-break, strict pick `AAA`.
- Missing 09:30 bar, sparse opening range (five minutes), and a missing 09:44
  bar: both paths skip or keep the same names.
- Late 09:44 arrival: the fixture data client withholds 09:44 on the first
  fetch; after one 2-second retry, inside `data_wait`, the bar arrives and both
  paths see 15 opening-range bars. If 09:44 never arrives, live keeps 14 bars
  and the backtest file still has 15, so relative volume disagrees.
- Half-day scan on 2026-12-24: same pick (`AAA` / strict).
- Rank tie: both pick `AAA` over `BBB`.
- Quiet tape: both no-pick with fallback off; both fallback-pick `AAA` with
  fallback on.
- Quiet tape with full bars and history: both no-pick. That is a comparable
  `no_pick`.
- Denied feed, live-only denial, live scan error, missing history, live-only
  missing opening bars, and backtest-only missing opening bars are
  **unavailable**. A worker `no_pick` on missing data is recorded as the scan
  outcome, but it is not a comparable decision match.
- Partial-bar cases (missing 09:30, sparse opening range, missing 09:44) stay
  comparable coverage cases.
- A prior day with **no** 09:30–09:44 bars: both drop that day from opening-range
  volume history and both keep it in dollar-volume history (`or_history_n=19`,
  `dollar_history_n=20`). That live quirk is shared with the backtest.

A shared `evaluate_candidate` call is not what produced these matches. The
matches hold only where the two paths also built the same inputs.

## Measured disagreements

These are recorded, not patched. Live and backtest screening stay as they are.

1. **Dollar volume (15-minute close × volume vs one-minute sum).**  
   On `complete_drift`, AAA live dollar volume `410241750.00` vs backtest
   `409975050.00`. Relative volume and gap still match, so the pick stays
   `AAA`. On `dollar_volume_edge`, live `20009644.43` (passes the $20M floor)
   vs backtest `19996403.09` (fails). Live picks `AAA`; the backtest picks
   nothing.

2. **History bar completeness.**  
   Backtest `opening_range` needs a 09:30 minute and at least seven
   opening-range minutes. Live history uses 15-minute bars and only checks that
   the first 15-minute bar is stamped 09:30. On `sparse_history_or` (four
   opening minutes) and `late_open_history` (first minute 09:31), live counts
   20 opening-range history days and the backtest counts 19. Relative volume
   moves (AAA `3.114` vs `3.0` on the sparse day). Default `min_history=10`
   still picks `AAA` on both paths.

3. **Lookback window.**  
   Live lookback is the previous 20 **calendar** sessions. The backtest
   lookback is the previous 20 sessions **present in that symbol's file**, so
   it can reach further back. On `missing_history_session` with
   `min_history=20`, live has 19 opening-range days and no pick; the backtest
   reaches an older session, has 20 days, and picks `AAA`.

4. **Asset eligibility.**  
   Live drops a ranked name that is not tradable or not fractionable
   (`live.py` `first_tradable`). The backtest has no such check. On
   `untradable_top` and `nonfractionable_top`, the backtest picks `AAA` and
   live records no pick with skip reason `not tradable or not fractionable at
   Alpaca`.

## Denied or unavailable data vs a failed filter

| Case | Live | Backtest (same information) | Class |
| --- | --- | --- | --- |
| Data client HTTP 403 | scan `error`, no STATE write | no pick | `denied_data` |
| Today present, history missing | `no_pick` | no pick | `insufficient_history` / `unavailable_data` |
| Rel volume below 1.5 | name absent from candidates | name absent | `failed_filter_rel_volume` |
| Dollar volume below $20M | name absent | name absent | `failed_filter_dollar_volume` |
| Ranked but not tradable | skip reason on STATE | still picked | `ineligible_asset` (live only) |

`evaluate_candidate` still returns `None` without a reason code. The harness
reconstructs the reason for the journal design; the worker is not changed.

## Stale signals

On `stale_signal`, the scan picks `AAA` on both paths. A monitor at 09:47 after
a 09:45 breakout returns `missed_entry`. That is a fill-path outcome for #28,
not a failed scan filter. This PR does not change the fill model.

## Historical vs live eligibility

- Live eligibility is the broker `tradable` and `fractionable` flags **at scan
  time**.
- Historical minute files have no point-in-time membership, halt, or
  fractionable flag. The backtest universe is the watchlist as given.
- Today's flags are not historical membership. This note does not invent
  delistings, IPO dates, or past fractionable status.

## Historical / paper evidence

Unavailable in this checkout:

- `data/minute/` and `data/feedcheck-*` are git-ignored and were not present.
- Live scan STATE / audit records for matched sessions were not available
  offline.
- #15 journal writes do not exist; that issue stays a design.

Needed before a permitted historical/paper comparison:

1. Matched SIP and IEX one-minute bars for the live watchlist.
2. Read-only live scan STATE/audit rows for those sessions (pick, candidates,
   skipped).
3. Point-in-time tradable/fractionable flags, or an explicit statement that
   they are unknown.
4. The #15 journal, once assigned; until then the reconciliation record below
   is the offline stand-in.

No broker calls, keys, or AWS reads were used.

## Read-only reconciliation record (#15 alignment)

The harness emits `scan_parity_reconciliation` records. The worker does not
write them. Proposed #15 fields:

| #15 field | Reconciliation field |
| --- | --- |
| timestamp / session | `session`, `as_of` |
| algorithm version | `commit`, `baseline_commit`, `config_id` |
| symbol | `symbols[].symbol` |
| data feed / quality | `source_feed`, `data_status` |
| opening-range metrics | `expected` / `observed` `or_volume`, `or_bars` |
| relative volume, gap, dollar volume, prior close | `expected` (backtest) vs `observed` (live) |
| qualification and reason | `backtest_reason`, `live_reason`, `live_skipped` |
| rank | `rank_expected`, `rank_observed` |
| selected symbol, pick type | `pick_expected` / `pick_observed`, `pick_type_*` |
| skipped / no-pick | `skipped_reason` |
| thresholds | `thresholds` |

Parity disagreement measurement:

- Decision class is `strict`, `fallback`, `no_pick`, `denied_data`, `error`,
  or `unknown`. Only the first three are comparable.
- `decision_match`: both sides comparable, same class, same pick
- Fallback ranks, reasons, and features are compared only when **both** paths
  actually ran the fallback pass. A strict pick with fallback enabled does not
  run fallback. Live runs fallback after a strict eligibility failure; the
  backtest does not, because it has no eligibility check.
- `rank_match`: same strict ranked list, and same fallback ranked list only
  when both fallback passes ran
- `parity_match`: decision and ranking parity only. It is not full
  feature/reason parity.
- `n_feature_mismatch` and `n_reason_mismatch` are counted separately
- Unavailable sessions do not enter the match denominator

Fixture run on the frozen baseline: 30 sessions, 24 comparable, 19 decision
matches, 5 decision mismatches (`dollar_volume_edge`, `missing_history_session`,
`untradable_top`, `nonfractionable_top`, `eligibility_then_fallback`), 18
parity matches (the extra parity miss is `fallback_order_split`), 6 unavailable
(`denied_data`, `denied_live_only`, `scan_error`, `unavailable_history`,
`live_no_data`, `backtest_no_data`), deterministic repeat of the journal
record.

## Out of scope

- No change to `live.py`, `strategy.py`, worker aggregation, or screening.
- No #14 universe expansion.
- No #28 fill-model work beyond classifying `missed_entry` apart from a scan
  filter.
- No #15 worker journal write.
