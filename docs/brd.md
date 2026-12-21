# BRD summary: 200-day-average SPY rule, backtest to automatic paper trading

Phases 1 to 3 below were written for the weekly cadence. Phase 4 (at the end)
moves paper trading to a daily cadence and keeps weekly as an option; where
Phase 4 differs from an earlier requirement, Phase 4 wins.

## Phase 1: weekly 200-day-average SPY backtest (v0.1)

## Purpose
Give a single user a local, reproducible way to judge whether a simple weekly
trend rule on SPY is worth paper-trading, by comparing it with buy-and-hold on
the same data, same capital, same costs and same dividend treatment.

## Scope (this change)
- Local Python CLI (`python -m paperpilot`), stdlib only at runtime.
- Input: daily SPY OHLC CSV (optional `Dividend` column).
- Bundled **synthetic** CSV so the demo runs offline; clearly labeled as synthetic
  in the file header, file name, and a banner in every report produced from it.
- Script to download real SPY daily history from a free, no-credential source
  (Yahoo chart endpoint, Stooq fallback) when the network allows.

**Out of scope:** credentials, broker/exchange API calls, live or paper order
routing, AWS or any cloud deployment, parameter optimisation.

## Business rules
| # | Rule |
|---|------|
| R1 | Starting simulated capital: **$500** (configurable), fresh for each period. |
| R2 | Signal only on the **last trading close of each ISO week** (holiday-shortened weeks use their last actual session). |
| R3 | Close **strictly above** its trailing 200-session simple average → hold SPY; otherwise → hold cash (0% interest). |
| R4 | Any change in position is filled at the **next session's open**. Never at the signal close. |
| R5 | An unchanged signal produces **no trade** and no cost. |
| R6 | Benchmark: buy-and-hold, entering at the first open of each period. |
| R7 | Trading costs on every fill: basis points of notional (default 5 bps for spread + slippage) plus optional flat commission. A position held at period end is charged a hypothetical exit cost, for both accounts. |
| R8 | **Stress test:** the same run with costs doubled (factor configurable). |
| R9 | **Dividends handled identically for both accounts:** either price-only for both, or cash dividends credited on the ex-date to whoever held SPY at the prior close and **kept as cash** (not reinvested). Default: cash mode if the CSV has a `Dividend` column, else price-only. Never use cash mode on dividend-adjusted prices (double counting). |
| R9a | Accounts trade **only on entry or a signal change**. Dividend reinvestment is off by default. The opt-in `--reinvest-dividends` flag applies to both accounts and is the one documented exception: it buys at the next open while holding, without a signal change. |
| R12 | **Data integrity:** CSV dates must match the NYSE trading calendar exactly between the first and last row. A missing regular session (e.g. a normal Friday) is rejected rather than treated as a holiday, since it would move the weekly signal, the fill and the 200-session average. Rows on closed days are rejected. Unscheduled closures the built-in calendar lacks are declared with `--extra-closure`. |
| R13 | **Completed sessions only:** the downloader keeps a session only once it has closed (its New York date is before today, or it is today after 16:15 ET, which also covers 13:00 early closes), and never keeps future-dated rows. |
| R10 | **Held-out test period:** data is split into an earlier in-sample period and a later held-out test period (`--test-start`, default last 30% of tradable sessions). Periods do not overlap, are simulated separately, and are never combined. The in-sample run cannot see any test-period price. |
| R11 | Report per period and cost scenario, for both accounts: **net return** (after all costs) and **max drawdown** (daily closes), plus end value, switches, fills, costs, dividends. |

## Assumptions
- Fractional shares; no taxes; no cash interest; no margin or shorting.
- The 200-day average needs 200 sessions of history; the first tradable session is the one after the first week-end with a full average. The held-out period's average may use earlier prices (history, not a fitted parameter).
- "Last session of the week" is known from the trading calendar (the next session's date), not from future prices; data completeness is enforced by R12.
- Built-in NYSE calendar: regular holiday rules from 1990 plus known unscheduled closures (1994, 2001, 2004, 2007, 2012, 2018, 2025).

## Acceptance (automated tests)
- No same-close fills: every signal fill is at the next session's open price and date.
- Future prices cannot change past targets; scrambling test-period data leaves in-sample results unchanged.
- Holiday-shortened weeks (Good Friday, Monday holidays, one-session weeks, New Year week) signal on the correct session.
- Unchanged signals trade zero times; one flip trades exactly once more.
- Doubled costs roughly double costs paid without changing trade timing.
- Dividend treatment applies equally to both accounts and switches off for both; with reinvestment off (default) neither account buys without a signal change; with it on, both sweep at the next open.
- A missing normal Friday is rejected (loader and backtest); real holiday weeks are accepted; rows on holidays are rejected.
- A mocked mid-session download drops today's live bar; early-close days and New York vs UTC time are handled.

## Success criteria for moving to paper trading (later change)
Held-out net return after **doubled** costs is competitive with buy-and-hold
and max drawdown is meaningfully shallower, on **real** SPY data. Synthetic
results do not count.

## Phase 2: Alpaca Paper step (v0.2)

Backtest on real SPY (Yahoo, 1993-01-29 to 2026-12-18; held-out 2017-01-11 to
2026-12-18): the rule returned +157.90% (max DD −20.78%) vs buy-and-hold
+248.47% (−32.21%) at base cost; +153.56% vs +248.13% at doubled cost. The stop
rule ("return per unit of drawdown") was not defined precisely: on total
return ÷ max DD it fails narrowly, on annualized return ÷ max DD it passes. The
owner chose to proceed to paper trading.

| # | Requirement |
|---|-------------|
| P1 | Local command computes this week's signal with the locked rule (R2, R3) and proposes at most one order, only when the position should change. |
| P2 | Nothing is submitted without the user typing exactly `yes`. |
| P3 | Paper only, enforced in code: base URL must be `https://paper-api.alpaca.markets` and the account number must start with `PA`; otherwise refuse. No live endpoint anywhere. |
| P4 | Keys only from environment variables or a git-ignored `.env`; `.env.example` holds placeholders; keys are never printed or logged. |
| P5 | Deterministic client order ID per signal plus checks of existing orders and positions, so reruns cannot duplicate. |
| P6 | Kill switch (`KILL_SWITCH` file or `PAPERPILOT_KILL_SWITCH=1`) blocks all submissions, re-checked right before submitting. |
| P7 | Stale-data check: data ends at the latest completed session, which is the last session of its week, and the next open has not passed; synthetic data refused. |
| P8 | Append-only JSONL log of signals, proposals, approvals and orders. |
| P9 | Fractional SPY, long-only, one position; buys capped at the pilot budget (default $500) and at account cash less 0.5%; sells close the whole position; market orders, `time_in_force=day`, targeting the next open. |
| P11 | After approval, re-check that the targeted open has not passed and re-read account, cash, positions and open orders; refuse if the open passed, and show and re-ask if the order changed. |
| P10 | Tests use a mocked Alpaca client; no real credentials or network calls. |

## Phase 3: automatic weekly run on AWS (v0.3)

The owner asked for PaperPilot to run automatically. Deployed by the owner with AWS CDK; nothing is deployed by this change itself.

| # | Requirement |
|---|-------------|
| A1 | EventBridge Scheduler invokes a Python Lambda weekdays at 17:15 America/New_York. The Lambda acts only when the latest completed session is the last NYSE session of its ISO week (holiday-shortened weeks included) and the next open has not passed; otherwise it is a no-op with a heartbeat. |
| A2 | The Lambda refreshes data, computes the locked signal and runs the same planner and safety checks as the CLI (P3, P5, P7, P9, P11), with automatic approval instead of a typed yes. The interactive CLI keeps the typed yes. |
| A3 | Paper only in code and CDK: the Lambda's base URL is the paper endpoint (synth-time validation), PA account check, no live endpoint or setting anywhere. |
| A4 | Keys in Secrets Manager (deployed as placeholders; the Lambda refuses until replaced), read at runtime. Never logged or emailed. |
| A5 | Kill switch: the SSM parameter `/paperpilot/kill-switch`, deployed `on`. Only `off` allows orders; read errors fail closed. Checked before approval, after revalidation and immediately before submission. |
| A6 | DynamoDB audit log (all events), signals and orders; put-only. |
| A7 | SNS email of each weekly result and every failure; CloudWatch alarms for Lambda errors, unclean weekly runs and 4 days without a completed run. |
| A8 | One run at a time (reserved concurrency 1). Reruns are safe through the fixed client order ID. |
| A9 | Missed weekly run is detected: a weekday 08:00 New York pre-open check alerts (email and alarm) if no finished signal run (`WEEKDONE`) exists for the week before the open it targets, including holiday-shortened weeks. |
| A10 | The automatic run uses Yahoo only (the backtest's source). If Yahoo fails or the data isn't from Yahoo, no order and an alert; no silent fallback to Stooq. |
| A11 | Audit keys include the run ID and puts are conditional, so concurrent runs cannot overwrite records. |
| A12 | Weekend retries on Saturday and Sunday at 10:15 New York act only if this week's signal run hasn't finished and the next open hasn't passed; duplicate-order protection applies. Finished means submitted, no order needed, or a kill-switch value other than `off` was actually read. An unreadable kill switch still blocks the order, but is alerted and leaves the week open for a retry that needs a fresh read of `off`. |
| A13 | If this week's order (same client order ID) was rejected, canceled or expired, the run reports it as needing attention (alert, week not finished) and never places a replacement automatically; the CLI refuses the same way. |

## Phase 4: daily cadence (v0.4)

The owner asked PaperPilot to decide every trading day instead of weekly. The
rule itself is unchanged (R3, R4); only which closes are signal closes changes.

Backtest on real SPY (same data and held-out split as Phase 2; $500 per period;
cash dividends, not reinvested; switches = entry + signal changes):

| period | costs | daily rule | weekly rule | buy and hold |
|---|---|---|---|---|
| held-out 2017-01-11 to 2026-12-18 | base | +139.78% / −22.62% / 62 | +157.90% / −20.78% / 34 | +248.47% / −32.21% / 1 |
| held-out | 2x | +132.48% / −23.39% / 62 | +153.56% / −21.25% / 34 | +248.13% / −32.21% / 1 |
| in-sample 1993-11-15 to 2017-01-10 | base | +392.86% / −29.30% / 165 | +322.48% / −30.79% / 85 | +497.48% / −47.24% / 1 |
| in-sample | 2x | +353.68% / −30.70% / 165 | +304.76% / −31.41% / 85 | +496.94% / −47.24% / 1 |

(net return / max drawdown / switches). On the held-out period the daily rule
did worse than the weekly rule on both return and drawdown; in-sample it did
better. The owner chose daily for paper trading.

| # | Requirement |
|---|-------------|
| D1 | Cadence is an option everywhere: `daily` signals on every session's close, `weekly` on the week's last session (R2). Backtest default: both side by side (`--cadence both`); paper CLI and Lambda default: `daily`. Weekly stays available. |
| D2 | The backtest reports daily, weekly and buy-and-hold on the same in-sample and held-out periods (the split is computed from the weekly cadence, so it is identical for every account), at base and stressed costs. |
| D3 | Daily: a change seen on close *i* is filled at the open of session *i + 1* (the next real session across holidays); an unchanged signal trades nothing (R4, R5). |
| D4 | Paper step (P1, P7): the latest completed session is the signal session; the order targets the next session's open, which must not have passed. The weekly-only "last session of its week" check applies only with `--cadence weekly`. All other safety checks are unchanged (P2 to P6, P8 to P11; A2 to A6, A8, A10, A11). |
| D5 | The client order ID stays `paperpilot-SPY-<signal date>-<buy|sell>`, so it is unique per signal day; reruns for the same day cannot duplicate. A rejected/canceled/expired order is never replaced for that day (A13); the next session's signal is evaluated afresh. |
| D6 | Lambda (A1): runs after every session's close, weekdays 17:15 New York, which is after the 16:00 close and any 13:00 early close. On a holiday the latest completed session is the previous one, whose run is already done, so the run is a no-op. `CADENCE` (`daily` default, `weekly` with `-c cadence=weekly`) is validated in CDK and in the Lambda. |
| D7 | Done records (A9, A12): `DAYDONE/<signal date>` for daily, `WEEKDONE/<signal date>` for weekly; same meaning of finished. A done record under either cadence finishes that signal date for both, so a cadence cutover never re-decides a date already finished (e.g. a weekly run stopped by the kill switch is not placed by a daily retry). |
| D8 | Retries (replacing A12's weekend retries): every day 07:15 New York, before the next 09:30 open, acting only if the latest signal's run hasn't finished. |
| D9 | Missed-run detection (A9): the 08:00 New York pre-open check runs every weekday and alerts if the latest signal has no done record and targets today's open (New York date); on a holiday it stays quiet and the targeted day's check decides. The "no completed run" alarm (A7) tightens from 4 days to 2, since the retry runs every day. |
| D10 | The Lambda has no dry-run mode. A manual invoke is a real run that can finish the current signal day; the local `--dry-run` is the way to check keys. |

## Phase 5: intraday research (v0.5, simulation only)

The owner wants a more aggressive, day-trading approach and to retire the
200-day rule. Sprint 1 builds and tests the strategy before any live change.

| # | Requirement |
|---|-------------|
| I1 | One-minute bars per symbol (UTC or offset timestamps); regular hours only (09:30 to 16:00, 13:00 on NYSE half-days); bars on closed days, out-of-order bars and inconsistent prices are rejected. Synthetic data is labelled in the file and in every report. |
| I2 | Long-only opening-range breakout: 15-minute range; signal on a one-minute close above the range high before 12:00; fill at the next minute's open, never the signal close; stop at the range low (gap-through fills at the open); optional target in R; exit by close minus 5 minutes; flat every night; one trade per day. |
| I3 | Scanner at 09:45 picks at most one symbol from a fixed watchlist using only data known then (relative opening volume vs 20 prior sessions, gap, price and dollar-volume filters); no pick, no trade. |
| I4 | Cash account: settled funds only (T+1), no margin, no shorting. No day-trade count (FINRA replaced the PDT rule in June 2026). |
| I5 | Position size: the smaller of settled cash and the size at which a stop-out loses the daily loss limit after costs (default $25, owner to confirm). Worst trade and worst day are reported. |
| I6 | Costs on every fill (bps, per-share slippage, commission) and a doubled-cost stress run. |
| I7 | In-sample and held-out periods simulated separately from $500; the in-sample run cannot see held-out data. Report net return, max drawdown, worst day, trades, win rate, costs for the scanner, the same rule on SPY only, and buy-and-hold SPY. |
| I8 | No orders and no AWS changes in this phase. The live intraday Lambda (design in PP-3) follows only after real-data results are reviewed. |
