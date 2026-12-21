# PP-5: Live intraday worker (Alpaca Paper)

`paperpilot-intraday-paper` is the Lambda function the PP-6 schedules invoke. It runs the
PP-1 opening-range breakout live on the Alpaca **paper** account, with a $500 budget and a $25 daily loss limit.
It deploys with its **kill switch on** (no entries), and this change deploys nothing.

Code: `paperpilot/intraday/live.py` (logic), `aws_worker.py` (Lambda/AWS wiring),
`market_data.py` (read-only bars). CDK: `infra/lib/intraday-worker-stack.ts`.

## Event contract (PP-6)

`{"workflow": "paperpilot-intraday-paper-v1", "mode": ..., "scheduled_at": "<UTC>"}`. Before any side effect, the worker
rejects, with an alert, an unknown workflow or mode, an event more than 90 s old or 30 s in the future, or a mode at a
minute it isn't scheduled for. Exchange holidays are no-ops.

| Mode | New York | What the worker does |
| --- | --- | --- |
| `scan` | 09:45 | Ranks the watchlist with the backtest scanner (bars before 09:45 only). Records the pick, or no pick, plus the opening-range high and low. Skips symbols that aren't tradable/fractionable. **Places no order.** |
| `monitor` | 09:46–15:54 | Entry check on the latest **completed** bar, then protection: fill handling, stop placement, stop watch. No-op from the exit minute onward (half-days). |
| `exit` | 12:55 / 15:55 | Only at the real close minus 5 min. Cancels this strategy's entry/stop, then sells this strategy's shares at market. |
| `flat_check` | 13:10 / 16:10 | Only at the real close plus 10 min. **Cancels** this strategy's open orders for the day, **submits a sale** of any shares the strategy still holds (queued for the next open, since the market is closed), and **alerts** with a CloudWatch metric. Other positions are listed in the alert and left untouched. |
| `missed_scan` | 10:00 | Alerts (metric `ScanMissing`) when no scan record exists for the session. |

The close time comes from the built-in NYSE calendar and must match Alpaca's `/v2/calendar`; on a mismatch the run refuses and alerts.

## Entry rule (one rule, identical to the backtest)

The design's "buy if the 09:45 bar closed above the range high" and PP-6's "never enter from a forming bar" agree here.
At minute *m*, the worker evaluates only the bar that started at *m−1*, which completed at *m*. The rule is
`strategy.signal_state`, the same function the backtest's `find_entry` now calls:
the bar starts at or after 09:45, before 12:00, and closes above the opening-range high. The buy goes out at *m*, i.e. at
bar *m*'s open, which is the backtest's fill. So the earliest entry is the 09:45 bar evaluated at 09:46, buying at the 09:46 open.
The 09:45 scan itself never buys.

If a delivery is missed and the first signal bar is older than *m−1*, the backtest would already have filled, so the
worker doesn't chase the move: no entry that day, and an alert.

Sizing is `backtest.size_position`, applied to the marketable limit price, which is the worst-case entry: shares = min(settled cash within $500, risk-limited
so a stop at the opening-range low loses ≤ $25 after costs). Fractional shares, floored to 6 decimal places.

## Orders and failures

Client IDs: `paperpilot-intra-<date>-<symbol>-entry|stop|exit|flatten`. Each is looked up before it is submitted, so
duplicate or overlapping runs can't double an order.

- Entry: a DAY limit at the signal close + 20 bps. A partial fill is cancelled after 2 min and the stop is sized to the filled quantity.
  An entry with nothing filled is cancelled after 2 min. A rejected entry alerts, and there is no trade that day.
- Stop: a DAY stop at the opening-range low for the filled quantity. If the price is already at or below it, or the stop is
  rejected or cancelled while the position is open, the worker sells at market at once and alerts.
- The worker only ever sells shares *it* bought today: its filled buys minus its filled sells, capped at the position.
  It refuses to enter if the account already holds the symbol or has open orders in it.

## Safety

- Paper only: the paper URL is required in code and in a CDK validation. The account number must start with `PA`,
  and must equal `EXPECTED_ACCOUNT` if that is set. A blocked account is refused.
- Kill switch: the SSM parameter `/paperpilot/intraday/kill-switch` deploys as `on`. Only `off` allows **new entries**,
  and an unreadable switch blocks them. Stops, exits and flat checks always run.
- Lock: a DynamoDB session lock (`INTRA#<date>`/`LOCK`, 55 s TTL) serialises overlapping minutes. A busy monitor
  minute is skipped quietly, because the next minute retries; a busy exit, flat check or missed-scan alerts. State is written with an
  optimistic version check.
- Alerts (SNS email): every run that does something, every problem, and unexpected exceptions (re-raised for the
  Lambda Errors alarm). Async failures go to the SNS on-failure destination. Alarms cover Errors, Throttles, `WorkerProblem`,
  `ScanMissing`, `FlatCheckExposure` and `EventRejected`.
- Async invoke: 0 retries, 60 s maximum event age, on both the function and the published version. Never replay an old event.

## Deploy (not done here; needs the owner's explicit go)

```sh
cd infra && npm ci && npm test
npx cdk deploy --app "npx ts-node --prefer-ts-exts bin/paperpilot-intraday-worker.ts" PaperPilotIntradayWorker \
  -c notifyEmail=you@example.com -c skipReservedConcurrency=true   # optional: -c expectedAccount=PA...
```

It reuses the daily stack's `paperpilot/alpaca-paper` secret (same paper account). The outputs `PaperWorkerName` and
`PaperWorkerVersion` go into PP-6's parameters. Then confirm the SNS email, check that all nine schedules are disabled,
enable the protective schedules (monitor, exits, flat checks, missed scan) and the scan, and switch the kill switch `off` last.

Note: the daily 200-day bot trades SPY on the same account. While it holds SPY the worker refuses to enter SPY,
and it never sells shares it didn't buy.

## Known limits

- IEX bars (the free feed) are thinner than SIP; the scan's relative volume is computed on the same feed for today and for history.
- A gap through the stop can lose more than $25, the same as in the backtest.
- The live fill is the market price within a few seconds of the minute's open, not exactly the open.
