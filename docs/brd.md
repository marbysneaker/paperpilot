# BRD summary: weekly 200-day-average SPY backtest (v0.1)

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
| R9 | **Dividends handled identically for both accounts:** either price-only for both, or cash dividends credited on the ex-date to whoever held SPY at the prior close, swept back into SPY at the next open while the account's target is "hold SPY". Default: cash mode if the CSV has a `Dividend` column, else price-only. Never use cash mode on dividend-adjusted prices (double counting). |
| R10 | **Held-out test period:** data is split into an earlier in-sample period and a later held-out test period (`--test-start`, default last 30% of tradable sessions). Periods do not overlap, are simulated separately, and are never combined. The in-sample run cannot see any test-period price. |
| R11 | Report per period and cost scenario, for both accounts: **net return** (after all costs) and **max drawdown** (daily closes), plus end value, switches, fills, costs, dividends. |

## Assumptions
- Fractional shares; no taxes; no cash interest; no margin or shorting.
- The 200-day average needs 200 sessions of history; the first tradable session is the one after the first week-end with a full average. The held-out period's average may use earlier prices (history, not a fitted parameter).
- "Last session of the week" is known from the trading calendar (the next session's date), not from future prices.

## Acceptance (automated tests)
- No same-close fills: every signal fill is at the next session's open price and date.
- Future prices cannot change past targets; scrambling test-period data leaves in-sample results unchanged.
- Holiday-shortened weeks (Good Friday, Monday holidays, one-session weeks, New Year week) signal on the correct session.
- Unchanged signals trade zero times; one flip trades exactly once more.
- Doubled costs roughly double costs paid without changing trade timing.
- Dividend treatment applies equally to both accounts and switches off for both.

## Success criteria for moving to paper trading (later change)
Held-out net return after **doubled** costs is competitive with buy-and-hold
and max drawdown is meaningfully shallower, on **real** SPY data. Synthetic
results do not count.
