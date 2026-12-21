# paperpilot

Local, simulation-only backtester for a weekly SPY trend rule:

> On the last trading close of each week, hold SPY if the close is above its
> 200-day average, otherwise hold cash. Fill any change at the next session's open.

It compares the rule with buy-and-hold from $500, after trading costs, with a
doubled-cost stress test, consistent dividend treatment, and a separate held-out
test period. No credentials, no broker calls, no deployment. See [docs/brd.md](docs/brd.md).

## Quick start

```bash
pip install -e ".[test]"             # installs tzdata (time zone data, needed on Windows) and pytest
python -m paperpilot                 # runs on the bundled SYNTHETIC demo CSV
python -m pytest
```

## Real SPY data

```bash
python scripts/download_spy.py       # writes data/spy_daily.csv (Yahoo, Stooq fallback)
python -m paperpilot data/spy_daily.csv --test-start 2019-01-02
```

The CSV must match the NYSE trading calendar: a missing session is an error, not a
holiday. The downloader keeps completed sessions only. It needs outbound access to `query1.finance.yahoo.com` or `stooq.com`;
it exits with a clear message if the network blocks them.

## Options

| flag | default | meaning |
|---|---|---|
| `--capital` | 500 | starting dollars, per period |
| `--cost-bps` | 5 | spread + slippage per fill, bps of notional |
| `--commission` | 0 | flat dollars per fill |
| `--stress-factor` | 2 | cost multiplier for the stress test |
| `--test-start` | last 30% | first date of the held-out period |
| `--test-fraction` | 0.3 | held-out share when `--test-start` is omitted |
| `--dividends` | auto | `cash` (credit Dividend column, both accounts), `none` (price only), `auto` |
| `--window` | 200 | moving-average length |
| `--reinvest-dividends` | off | sweep dividend cash into SPY at the next open while holding (both accounts; buys without a signal change) |
| `--extra-closure` | none | declare an unscheduled exchange closure missing from the built-in calendar (repeatable) |
| `--json` | off | machine-readable output including every trade |

## Layout

- `paperpilot/data.py` — CSV loading and validation
- `paperpilot/exchange_calendar.py` — NYSE trading calendar used to validate dates
- `paperpilot/strategy.py` — SMA, week-end detection, weekly signals
- `paperpilot/backtest.py` — account simulation, costs, dividends, period split
- `paperpilot/cli.py` — command line and report
- `scripts/` — synthetic data generator, real-data downloader
- `tests/` — pytest suite
