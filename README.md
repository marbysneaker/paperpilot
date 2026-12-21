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

## Weekly paper trading (Alpaca Paper)

`python -m paperpilot.paper` (or `paperpilot-paper`) computes this week's signal
with the same locked rule and, **only if the position should change**, proposes
one order and waits for you to type `yes` before sending it to **Alpaca Paper**.
It is paper-only by construction: the only accepted endpoint is
`https://paper-api.alpaca.markets`, the account number must be a paper account
(`PA...`), and anything else makes it refuse to start. There is no live endpoint.

### One-time setup

1. Create a free Alpaca account at https://alpaca.markets and open the
   **Paper Trading** dashboard. No funding or bank link is needed for paper.
2. Reset the paper account and set its starting balance to **$500**, so it
   matches the backtest (the `--budget` cap limits buys to $500 either way). Alpaca lets you pick the balance when you reset or
   create a paper account. Close any existing paper positions first:
   paperpilot manages a single SPY position and refuses if others exist.
3. In the paper dashboard, generate **paper** API keys.
4. `cp .env.example .env` and paste the keys into `.env`. `.env` is
   git-ignored; never commit it or paste keys into chats or issues.
   Environment variables `APCA_API_KEY_ID` / `APCA_API_SECRET_KEY` work too.

### Every week, after Friday's close

Run it once between the week's final close (after 16:15 New York time) and the
next session's open, e.g. Friday evening or the weekend:

```bash
python -m paperpilot.paper --refresh    # downloads fresh SPY data, then proposes
python -m paperpilot.paper --dry-run    # show the proposal only
```

- If the week ended early (e.g. Good Friday), the signal uses that week's last session.
- Orders are fractional SPY market orders with `time_in_force=day` that
  **target the next session's open**, like the backtest's next-open fill (the
  actual paper fill price is whatever Alpaca gives at or after that open).
  Sells close the whole SPY position. Long-only.
- **Pilot budget:** a buy spends at most `--budget` dollars (default **$500**),
  and never more than the account's cash less 0.5%. So even Alpaca's default
  $100,000 paper account only buys $500 of SPY.
- **Re-checked after you type yes:** before sending, it re-reads the clock,
  account, cash, positions and open orders. If the targeted open has passed, it
  refuses. If the order would now be different, it shows the new order and asks
  for a fresh `yes`.
- **Kill switch:** `touch KILL_SWITCH` in the repo root (or set
  `PAPERPILOT_KILL_SWITCH=1`) and no order is submitted. It is re-checked right
  before submission. Remove the file to resume.
- **Refusals** (nothing is sent): data not ending at the latest completed
  session, a mid-week run, a run after the next open, synthetic data, open
  orders, other positions, a short position, too little cash, a non-paper URL
  or account.
- **No duplicates:** each signal has a fixed client order ID
  (`paperpilot-SPY-<signal date>-<buy|sell>`). A rerun finds it and does not
  resubmit.
- **Log:** every run appends signals, proposals, approvals and orders to
  `logs/paperpilot_log.jsonl` (git-ignored, append-only, never contains keys).
