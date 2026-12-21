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

## Automatic weekly run on AWS (Alpaca Paper)

`infra/` is an AWS CDK (TypeScript) app that runs the weekly paper trade with
**no human step**:

- **EventBridge Scheduler** invokes a Python **Lambda** every weekday at 17:15
  New York time. The Lambda acts only when the latest completed session is the
  **last NYSE session of its week** (normally Friday; Thursday when Friday is a
  holiday, e.g. Thu 2026-12-24) and the next open hasn't passed. Other weekdays
  are quiet no-ops that only record a heartbeat.
- **Weekend retries:** Saturday and Sunday at 10:15 New York, the same Lambda
  tries again, but only if this week's signal run hasn't finished. A finished
  run is recorded as `WEEKDONE` in DynamoDB. If Friday's run failed, the order
  still goes in before Monday's open, and reruns cannot duplicate it.
- **Pre-open check:** weekdays at 08:00 New York, a check confirms this week's
  signal run finished before the open it targets. If not, it emails a
  **MISSED weekly run** alert and fires an alarm. That way a skipped Friday (or
  holiday Thursday) can't be hidden by the next weekday's heartbeat.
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
  stop (a value other than `off` was read) ends the week quietly. A failed read
  also blocks the order, but alerts you and leaves the week open, so a later
  retry can proceed once a fresh read says `off`.
- **Failed weekly order:** if this week's order (same client order ID) was
  rejected, canceled or expired, the run alerts you and never places a
  replacement automatically. The CLI refuses the same way.
- **Keys** live in Secrets Manager (`paperpilot/alpaca-paper`). They are deployed
  as placeholders and read at runtime. The Lambda refuses to trade until you
  replace them.
- **Records:** DynamoDB holds the audit log (every event), weekly signals,
  submitted orders and which weeks are done. Every key includes the run ID,
  and writes never overwrite, so concurrent runs can't clobber each other. No
  S3 is needed: data is downloaded fresh each run.
- **Notifications:** an SNS topic emails each weekly result (signal, order or
  no order) and every failure. CloudWatch alarms email you when:
  - the Lambda errors
  - a weekly run doesn't finish cleanly (stale data, Yahoo down, refusal, kill switch)
  - this week's signal run hasn't finished by the 08:00 pre-open check
  - no run has completed in 4 days

### Deploy

Prerequisites: an AWS account, the AWS CLI configured for it (`aws configure`),
Node.js 22+, Python 3 with pip (or Docker), and your Alpaca **paper** keys
(see "Weekly paper trading" above). Local bundling tries `python3`, then
`python`, then `py -3`, so a standard Windows Python install works without Docker.

```bash
cd infra
npm ci
npx cdk bootstrap                                       # once per AWS account/region
npx cdk deploy -c notifyEmail=you@example.com           # optional: -c budget=500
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
   → Retrieve secret value → Edit. Keep the two key names.
3. **Check it:** `aws lambda invoke --function-name <FunctionName output> out.json && cat out.json`.
   - Outside the weekly window this returns `not_signal_window`.
   - Inside it (Friday evening through Monday 09:30 New York), it reads your
     account and either reports no order or proposes one and stops with
     `blocked`, because the kill switch is still `on`. Both confirm the keys work.
4. **Switch it on** (allow paper orders):

   ```bash
   aws ssm put-parameter --name /paperpilot/kill-switch --value off --overwrite
   ```

   **To stop all orders at any time**, run the same command with `--value on`.

From then on it runs by itself after each week's last session. Each order is a
fractional SPY market order that targets the next session's open. If a weekly
run fails, the weekend retries try again automatically. You can also invoke
the function yourself any time before Monday 09:30 New York; reruns cannot
duplicate an order.

To see what happened, check the emails, or the DynamoDB table (`TableName`
output; items `AUDIT#<date>`, `SIGNAL`, `ORDER`, `WEEKDONE`) and the function's CloudWatch
logs.

Remove everything with `npx cdk destroy`. The DynamoDB table and the secret are
kept (delete them in the console if you want them gone).
