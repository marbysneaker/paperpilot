# SPY closing-hour momentum v2: offline backtest

This is a backtest only. It never connects to a broker, places no orders, uses no AWS, and doesn't touch the live
intraday worker (`paperpilot/intraday/live.py`). The code is in `paperpilot/intraday/closing_momentum.py`.

The idea comes from Gao, Han, Li and Zhou (2018, *Journal of Financial Economics*). They found that SPY's return
from the previous close through the first half hour predicted its last half-hour return. The group locked the rules
below on 2026-12-22, before looking at any 2021–2023 data. They must not change after the results are seen.

## Locked rules (New York time)

| Rule | Detail |
|---|---|
| **Instrument** | SPY only, long only, fractional shares. $500 starting cash. At most one entry a session, with no leverage, shorts or re-entry. |
| **Signal** | The 09:59 minute bar (09:59–10:00) closes above the previous regular session's close, which is the close of that session's last minute bar. Both prices come from the same file, so they carry the same adjustment. Otherwise the day is spent in cash. |
| **Entry** | Buy at the 15:30 bar's open. The fill is that open plus slippage. |
| **Size** | The smaller of two amounts: (a) what available cash buys, including the entry fee; (b) the size that keeps the planned stop loss, plus the planned entry and exit fees and slippage, within $25. |
| **Stop** | 1% below the actual fill. It is checked on the entry bar after its open and on every bar through 15:54. If a bar's low reaches the stop, the sale fills at the stop, or at that bar's open if the bar opened below the stop, less slippage. |
| **Exit** | At the 15:55 bar's open, less slippage, if the stop wasn't hit. |
| **Skipped sessions** | Early-close sessions. Sessions without the previous session's close (its last minute bar). Sessions missing any minute bar from 09:30 through 15:55. The same rule applies on both feeds, and each count is reported. |
| **Costs** | Per side, 1 bp of notional plus $0.01 a share, and a second run with both doubled. |
| **Benchmarks** | **SPY buy-and-hold** over the same sessions: buys with all cash at the first session's 09:30 open, marks at each close, and sells at the last close, with costs. **Cash**: $500, no interest. |

**Reporting gaps, never filled in:**

- **Buy-and-hold endpoints.** Buy-and-hold never uses a different minute in place of a missing one.
  - If the first session's 09:30 bar or the last session's final close is missing, buy-and-hold is reported as
    **UNAVAILABLE** with no number.
  - If closes are missing in between, the end value is still exact, but buy-and-hold is marked **APPROXIMATE**
    because the drawdown skips those days.
  - The report shows how many closes are present out of how many sessions, and the first missing date.
- **No eligible sessions.** If every session on a feed is skipped, the strategy is reported as **NOT EVALUABLE**
  with no return, rather than +0.00%.

The equity carries from session to session. In a cash account, one trade a session means yesterday's sale has
settled by the next session's 15:30 entry.

**Dividends.** Download with `--adjustment all` (splits and dividends). Then an ex-dividend morning doesn't look like
a drop against the previous close, and buy-and-hold includes dividends. With `split` data, the report says that
dividends are EXCLUDED. Within a session, all-adjusted prices differ from actual prices by one constant factor, so
returns are exact. The $0.01-a-share slippage is applied per adjusted share, which slightly overstates costs for
older years.

## Running it on your PC

The first session to trade is 2021-01-04. Its previous close is 2020-12-31, so the download starts on that day;
the `--start 2021-01-01` flag keeps 2020-12-31 as a reference price only. Run from the PaperPilot folder, with your
paper keys in the local `.env`:

```
git pull --ff-only
python -m scripts.download_minute_bars --symbols SPY --start 2020-12-31 --end 2023-12-31 --feed sip --adjustment all --out-dir data/cm-v2-sip
python -m scripts.download_minute_bars --symbols SPY --start 2020-12-31 --end 2023-12-31 --feed iex --adjustment all --out-dir data/cm-v2-iex
python -m paperpilot.intraday.closing_momentum data/cm-v2-sip --feed sip --start 2021-01-01 --end 2023-12-31 --json reports/cm-v2-sip.json
python -m paperpilot.intraday.closing_momentum data/cm-v2-iex --feed iex --start 2021-01-01 --end 2023-12-31 --json reports/cm-v2-iex.json
```

Each run prints normal and double costs. For each run, the report gives:

- net return, ending value and maximum drawdown
- trades, win rate, stop-outs and the worst trade
- fees and slippage
- the number of skipped sessions, by reason
- SPY buy-and-hold and cash over the same sessions

Post the printed reports, not the `.env` file.

**IEX coverage.** IEX is a single exchange and often has no trade in a given minute. Many IEX sessions may be skipped
under the missing-bar rule. That rule is fixed in advance, so the count is reported rather than worked around.

## Tests

`tests/test_closing_momentum.py` uses hand-built SYNTHETIC bars only. It covers:

- the signal bar, entry and exit minutes
- a stop set from the fill, a gap through the stop, a stop hit on the entry bar, and no stop check on 15:55
- both size limits
- compounding across sessions
- each skip rule
- the benchmarks and double costs
- the command line
- a check that the module imports nothing from the live worker, AWS or Alpaca
