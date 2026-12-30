# paperpilot

Backtester and Alpaca **paper** trader for a SPY trend rule:

> On each signal close, hold SPY if the close is above its 200-day average,
> otherwise hold cash. Fill any change at the next session's open.

The signal close is every trading session's close (**daily** cadence, what the
paper trader uses by default) or the last trading close of each week
(**weekly** cadence, still available with `--cadence weekly`).

The backtest compares the rule with buy-and-hold from $500, after trading costs, with a
doubled-cost stress test, consistent dividend treatment, and a separate held-out
test period. The backtest itself uses no credentials and makes no broker
calls. See [docs/brd.md](docs/brd.md).

Before opening or merging a pull request, read
[CONTRIBUTING.md](CONTRIBUTING.md): the writer merges after one approval of the
exact head commit with green checks, and only a PR that touches AWS keys also
needs marby's approval.

## Quick start

```bash
pip install -e ".[test]"             # installs tzdata (time zone data, needed on Windows) and pytest
python -m paperpilot                 # runs on the bundled SYNTHETIC demo CSV (daily and weekly side by side)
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
| `--cadence` | both | `daily` (signal on every close), `weekly` (week's last close), or `both` side by side |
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
- `paperpilot/strategy.py` — SMA, week-end detection, daily and weekly signals
- `paperpilot/backtest.py` — account simulation, costs, dividends, period split
- `paperpilot/cli.py` — command line and report
- `scripts/` — synthetic data generator, real-data downloader
- `tests/` — pytest suite

## Intraday research: opening-range breakout (day trading, simulation only)

`python -m paperpilot.intraday` backtests a long-only day-trading rule on
one-minute bars. Nothing here places orders; the deployed bot is unchanged.

```bash
python -m paperpilot.intraday --synthetic          # demo on generated, clearly labelled SYNTHETIC bars
python -m paperpilot.intraday data/minute          # real bars: one <SYMBOL>.csv per symbol (see below)
python -m paperpilot.intraday --loss-limit 10 --target-r 2 --json
python -m paperpilot.intraday data/minute --fallback   # also test the looser fallback pick (strict vs fallback reported apart)
python -m paperpilot.intraday data/minute --early-exit # backtest only: also sell once a bar closes back inside the range, same entries, compared side by side
```

- **Rule:** the opening range is the first 15 minutes (09:30 to 09:45 New
  York). The first one-minute close above the range high, before 12:00, is the
  signal. The buy fills at the **next** minute's open, never at the signal
  close. The stop is the range low (a gap through it fills at the worse open).
  Optional profit target in multiples of the risk (`--target-r`). Everything
  is sold by 5 minutes before the close (15:55, or 12:55 on 13:00 half-days).
  Nothing is held overnight. One trade per day.
- **Scanner:** at 09:45 it picks at most one symbol from a fixed watchlist,
  using only data known then: relative opening volume (vs the previous 20
  sessions), gap vs the previous close, price and average dollar-volume
  filters. If nothing qualifies, it sits out the day.
- **Account:** $500 cash account, long only, settled funds only (sales settle
  the next session), fractional shares (`--whole-shares` to turn off).
  Position size is set so a stop-out loses at most `--loss-limit` dollars
  (default $25) after slippage and fees; a gap through the stop can lose more,
  and the report shows the worst trade and worst day.
- **Costs:** `--cost-bps` fees per fill (default 1), `--slippage` dollars per
  share on market and stop fills (default $0.01), `--commission`; a stress run
  multiplies them (`--stress-factor`, default 2).
- **Report:** for an in-sample period and a separate held-out period (default
  last 30%, after 20 sessions of scanner history): net return, max drawdown,
  worst day, trades, win rate, worst trade and costs, for the **scanner**, the
  same rule on **SPY only**, and **buy-and-hold SPY** (price only).
- **Bias warning:** the default watchlist (SPY, QQQ, AAPL, MSFT, NVDA, AMZN,
  META, GOOGL, TSLA, AMD) is today's liquid large caps, which flatters past
  results. Judge the scanner on the held-out period and against SPY-only.

Minute files, one per symbol in `data/minute/` (git-ignored):

```
# REAL minute bars. Source: ...
Timestamp,Open,High,Low,Close,Volume
2026-12-18T14:30:00Z,671.20,671.95,670.88,671.50,812345
```

`Timestamp` is the bar's start minute in UTC (`Z`) or with an offset. Bars
outside regular hours are dropped; bars on closed days are rejected.
`scripts/download_minute_bars.py` (separate change) downloads them from
Alpaca with your paper keys.

## Real SPY results: daily vs weekly vs buy-and-hold

Yahoo data 1993-01-29 to 2026-12-18, $500 per period, 5 bps per fill (base) and
10 bps (2x), cash dividends credited and not reinvested (both accounts). The
held-out test period is 2017-01-11 to 2026-12-18 (the default last 30%), the
same split for every account.

| period | costs | daily rule | weekly rule | buy and hold |
|---|---|---|---|---|
| held-out | base | +139.78%, max DD −22.62%, 62 switches | +157.90%, −20.78%, 34 | +248.47%, −32.21%, 1 |
| held-out | 2x | +132.48%, −23.39%, 62 | +153.56%, −21.25%, 34 | +248.13%, −32.21%, 1 |
| in-sample | base | +392.86%, −29.30%, 165 | +322.48%, −30.79%, 85 | +497.48%, −47.24%, 1 |
| in-sample | 2x | +353.68%, −30.70%, 165 | +304.76%, −31.41%, 85 | +496.94%, −47.24%, 1 |

On the held-out period the daily rule trades about twice as often as the weekly
rule and did worse on both return and drawdown. In-sample it did better. Both
rules trail buy-and-hold on return and have shallower drawdowns. Reproduce with
`python -m paperpilot data/spy_daily.csv`.

## Paper trading (Alpaca Paper)

`python -m paperpilot.paper` (or `paperpilot-paper`) computes the latest signal
with the same locked rule (daily cadence by default; `--cadence weekly` for the
weekly rule) and, **only if the position should change**, proposes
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

### Every trading day, after the close

Run it once between a session's close (after 16:15 New York time, which also
covers 13:00 early closes) and the next session's open, e.g. each evening:

```bash
python -m paperpilot.paper --refresh                    # downloads fresh SPY data, then proposes
python -m paperpilot.paper --dry-run                    # show the proposal only
python -m paperpilot.paper --refresh --cadence weekly   # the weekly rule: run after the week's last close
```

- Holidays: the next order targets the next real session's open (e.g.
  Wednesday's signal before Thanksgiving targets Friday's open). With
  `--cadence weekly`, a week that ends early (e.g. Good Friday) signals on that
  week's last session.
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
  session, a run after the next open, a mid-week run with `--cadence weekly`, synthetic data, open
  orders, other positions, a short position, too little cash, a non-paper URL
  or account.
- **No duplicates:** each signal day has a fixed client order ID
  (`paperpilot-SPY-<signal date>-<buy|sell>`). A rerun for the same day finds
  it and does not resubmit.
- **Log:** every run appends signals, proposals, approvals and orders to
  `logs/paperpilot_log.jsonl` (git-ignored, append-only, never contains keys).

## Automatic daily run on AWS (Alpaca Paper)

`infra/` is an AWS CDK (TypeScript) app that runs the paper trade with
**no human step**, on the **daily** cadence by default (`-c cadence=weekly`
deploys the weekly rule instead):

- **After every close:** EventBridge Scheduler invokes a Python **Lambda**
  every weekday at 17:15 New York time, after the 16:00 close and after any
  13:00 early close. The Lambda acts on the latest completed session if the
  next open hasn't passed. On an exchange holiday (e.g. Thanksgiving) the
  latest completed session is the day before, whose run is already done, so
  the run does nothing. (Weekly cadence: it acts only after the week's last
  session.)
- **Retry before the next open:** every day at 07:15 New York the same Lambda
  tries again, but only if the latest signal's run hasn't finished. A finished
  run is recorded as `DAYDONE` (`WEEKDONE` for weekly) in DynamoDB. If an
  evening run failed (e.g. Yahoo was late), the order still goes in before the
  next open, and reruns cannot duplicate it.
- **Pre-open check every trading day:** weekdays at 08:00 New York, a check
  confirms the latest signal run finished before the open it targets. If not,
  it emails a **MISSED daily run** alert and fires an alarm. It only alerts on
  the morning of the targeted open: on Thanksgiving or Christmas the 08:00
  check stays quiet, because the 07:15 retry on the next trading day can still
  act; that day's check alerts if it didn't.
- When it acts, it downloads fresh SPY data from **Yahoo only**, the same source
  as the backtest. There is no fallback to Stooq: if Yahoo fails, no order is
  placed and you get an alert. It then computes the locked signal and runs the
  **same planner and safety checks as the CLI**. The typed `yes` is replaced
  by automatic approval in the Lambda only; the local CLI still asks.
- **Paper only**, in code and in CDK: the Lambda's base URL is Alpaca's paper
  endpoint, synth fails for any other URL, the code refuses non-paper URLs and
  accounts not starting with `PA`, and there is no live endpoint anywhere.
- Safety, as in the CLI:
  - $500 budget cap (`-c budget=...`)
  - one order per signal, with a fixed client order ID and duplicate checks
  - stale-data and next-open checks, and revalidation before submitting
  - only one run at a time (reserved concurrency 1)
- **Kill switch:** the SSM parameter `/paperpilot/kill-switch`. Only `off` allows
  orders; any other value, or a read error, blocks them. It is checked before
  approval, after revalidation and immediately before submission. **It is
  deployed as `on`**, so nothing trades until you switch it off. A deliberate
  stop (a value other than `off` was read) ends that signal's run quietly. A
  failed read also blocks the order, but alerts you and leaves the run open, so
  the pre-open retry can proceed once a fresh read says `off`.
- **Failed order:** if the signal day's order (same client order ID) was
  rejected, canceled or expired, the run alerts you and never places a
  replacement for that day automatically. The CLI refuses the same way. The
  next session's signal has its own order ID and is evaluated afresh.
- **Busy broker:** reads from Alpaca (account, positions, orders, calendar, bars) are
  retried up to twice, with a short backoff, when Alpaca answers 429 or 5xx or the
  connection is refused or reset. Retries share an 8-second budget per run, so
  they add at most about 8 seconds however many reads fail, and the intraday
  worker starts none unless its Lambda keeps 15 seconds for state writes and
  alerts. Timeouts, TLS errors and a Retry-After that isn't 0 to 2 seconds are
  not retried. Order submits and cancels are sent exactly once and never retried.
- **Keys** live in Secrets Manager (`paperpilot/alpaca-paper`). They are deployed
  as placeholders and read at runtime. The Lambda refuses to trade until you
  replace them. The same secret also holds `EXPECTED_ACCOUNT`, the paper account
  number; both bots read it in the same fetch as the keys and refuse any other
  account.
- **Records:** DynamoDB holds the audit log (every event), signals,
  submitted orders and which signal days are done. Every key includes the run ID,
  and writes never overwrite, so concurrent runs can't clobber each other. No
  S3 is needed: data is downloaded fresh each run.
- **Notifications:** an SNS topic emails each signal's result (signal, order or
  no order; about one email per trading day on the daily cadence) and every
  failure. CloudWatch alarms email you when:
  - the Lambda errors
  - a run doesn't finish cleanly (stale data, Yahoo down, refusal, kill switch)
  - the latest signal run hasn't finished by the 08:00 pre-open check
  - no run has completed in 2 days

### Deploy

Prerequisites: an AWS account, the AWS CLI configured for it (`aws configure`),
Node.js 22+, Python 3 with pip (or Docker), and your Alpaca **paper** keys
(see "Paper trading" above). Local bundling tries `python3`, then
`python`, then `py -3`, so a standard Windows Python install works without Docker.

```bash
cd infra
npm ci
npx cdk bootstrap                                       # once per AWS account/region
npx cdk deploy -c notifyEmail=you@example.com           # optional: -c budget=500 -c cadence=weekly
```

**New AWS account?** Brand-new accounts may be limited to 10 concurrent Lambda
executions, and then the deploy fails with "decreases account's
UnreservedConcurrentExecution below its minimum value of [10]". Request an
increase (Service Quotas → AWS Lambda → Concurrent executions → 1000). Until it
is approved you can deploy with `-c skipReservedConcurrency=true`, which drops
the "never two runs at once" guard: keep the kill switch on, and redeploy
without the flag once the limit is raised.

1. **Confirm the email:** AWS sends a "Subscription Confirmation" email to that
   address. Click the link, or you won't get results or alarms.
2. **Put your paper keys in Secrets Manager.** This avoids writing them to a
   file or your shell history:

   ```bash
   read -rsp "Alpaca PAPER key ID: " K; echo; read -rsp "Alpaca PAPER secret: " S; echo
   aws secretsmanager put-secret-value --secret-id paperpilot/alpaca-paper \
     --secret-string "$(printf '{"APCA_API_KEY_ID":"%s","APCA_API_SECRET_KEY":"%s"}' "$K" "$S")"
   unset K S
   ```

   Or paste them in the AWS console: Secrets Manager → `paperpilot/alpaca-paper`
   → Retrieve secret value → Edit. Keep the two key names. Both bots also need
   a third JSON key, `EXPECTED_ACCOUNT`, whose value is the Alpaca paper account
   number (`PA...`). Add that key in the same secret version as the keys for
   that account. An account switch is an owner-approved migration: both kill
   switches stay ON, old and new accounts are reconciled, and entries stay
   paused until the new worker version and all nine schedule pins are verified.
   See `docs/auto-deploy.md`.
3. **Check the keys without using up a signal:** the Lambda has **no dry-run
   mode**. Check your paper keys locally instead:
   `python -m paperpilot.paper --refresh --dry-run` (with the same keys in
   `.env`). It shows the signal and any proposed order and never submits.

   Invoking the deployed function (`aws lambda invoke ...`) is a **real
   scheduled run**, not a test. Between the close and the next open it acts
   on the latest signal, and if it ends `blocked` (kill switch on) or
   `no_order` it records that signal day as done (`DAYDONE`). The day's own
   runs then skip it, so switching the kill switch off afterwards only takes
   effect from the next session's signal. Only invoke it by hand if you accept
   that, or between 09:30 and 16:15 New York, when it just returns
   `not_signal_window` (that confirms the deployment, not the keys).
4. **Switch it on** (allow paper orders):

   ```bash
   aws ssm put-parameter --name /paperpilot/kill-switch --value off --overwrite
   ```

   **To stop all orders at any time**, run the same command with `--value on`.

From then on it runs by itself after every trading session's close. Each order
is a fractional SPY market order that targets the next session's open. If an
evening run fails, the 07:15 retry tries again automatically. A manual invoke
before the next 09:30 New York open is a real run (see step 3); reruns cannot
duplicate an order.

### Automatic deploys from GitHub

`.github/workflows/deploy.yml` tests and security-scans every pull request and, once you set it up, updates the existing
stacks after each merge to `main`, with a deploy-only role (no root keys). Once you turn it on (`SCHEDULES_FOLLOW_WORKER=on`), it moves the
intraday schedules to each new worker version without switching any of them on or off, never deletes a stack and never writes a kill switch. Setup and limits: [docs/auto-deploy.md](docs/auto-deploy.md).

### Switching an existing weekly deployment to daily

```bash
aws ssm put-parameter --name /paperpilot/kill-switch --value on --overwrite   # pause orders first
git pull                                                                       # this version
cd infra && npm ci
npx cdk diff                                   # expect: CADENCE=daily, schedules renamed/changed, alarms updated
npx cdk deploy -c notifyEmail=you@example.com  # add -c skipReservedConcurrency=true if you still need it
python -m paperpilot.paper --refresh --dry-run # optional local key check; nothing is submitted
aws ssm put-parameter --name /paperpilot/kill-switch --value off --overwrite  # resume, when ready
```

Don't use `aws lambda invoke` as a check after deploying: it is a real run and
can use up that day's signal (see step 3 above). The secret, kill switch value
and DynamoDB table are kept. Signal dates the weekly deployment already
finished (`WEEKDONE`: submitted, no order, or stopped by the kill switch) count
as done for the daily cadence too, so the cutover never re-decides them, e.g.
a Friday buy the kill switch blocked is not placed by Monday's 07:15 retry.

To see what happened, check the emails, or the DynamoDB table (`TableName`
output; items `AUDIT#<date>`, `SIGNAL`, `ORDER`, `DAYDONE` or `WEEKDONE`) and the function's CloudWatch
logs.

Remove everything with `npx cdk destroy`. The DynamoDB table and the secret are
kept (delete them in the console if you want them gone).


## Live intraday paper worker (PP-5)

The `paperpilot-intraday-paper` Lambda runs the intraday breakout on Alpaca **paper** when the PP-6 schedules invoke it, with a $500 budget and a $25 daily loss limit. Its kill switch starts on. On days the strict scan finds nothing, it takes a looser, tagged "fallback" pick (on for paper since Dec 29, 2026; `PAPER_FALLBACK_DEFAULT` in `paperpilot/intraday/aws_worker.py`). See [docs/pp5-intraday-worker.md](docs/pp5-intraday-worker.md) for the event contract, the entry rule (identical to the backtest), the fallback pick, failure handling and deploy steps. A merge to `main` deploys a new worker version automatically (see [docs/auto-deploy.md](docs/auto-deploy.md)); it never turns the kill switch off or switches a schedule on.

A private, read-only dashboard for the owner's phone (issue #17) lives in `paperpilot/dashboard`, `web/dashboard` and `infra/lib/dashboard-stack.ts`. It only reads the bots' tables, kill switches and alarms; see [docs/pp17-dashboard.md](docs/pp17-dashboard.md). The auto-deploy creates and updates it once its `DASHBOARD_*` variables are set (see [docs/auto-deploy.md](docs/auto-deploy.md)).

## SPY closing-hour momentum v2 (offline backtest)

A separate, offline-only backtest of the strategy the group locked on 2026-12-22. It has no broker, no orders and no
AWS, and it doesn't touch the live worker. See [docs/closing-momentum-v2.md](docs/closing-momentum-v2.md) for the
locked rules and the exact download and run commands for 2021–2023 on the SIP and IEX feeds.

