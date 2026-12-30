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

## Fallback pick: a paper trade on more days (Dec 25, 2026)

The strict scan (relative opening volume >= 1.5x and a gap >= 0) finds nothing on most days, so the paper bot
traded about once a week at best. For paper we want more data, so with the fallback on:

- On a day the strict scan picks nothing, the worker re-ranks the same watchlist with the looser
  `strategy.fallback_scan`: no minimum relative volume and no minimum gap. The history, price and average
  dollar-volume filters and the ranking (highest relative opening volume) are unchanged. It takes the top
  tradable, fractionable symbol.
- A strict pick always wins. The strict rules themselves are unchanged.
- Everything after the pick is the same for both: the entry still needs a completed minute that closes above
  the opening-range high before 12:00, the same sizing ($500 budget, $25 planned loss), the stop at the range low,
  one trade a day, the 15:55 time exit, the flat check and the kill switch.
- Tagging: the day's `STATE` item has `pick_type` `"strict"` or `"fallback"` (and `fallback_candidates` on fallback
  days), every `order_submitted` audit and `INTRAORDER` record carries the same `pick_type`, and email lines for
  fallback trades start with `[FALLBACK]`. Days before this change have no `pick_type`; read them as strict.

**It guarantees neither a pick nor a trade.** If no symbol is eligible (complete opening range, enough history,
price and dollar-volume filters, tradable and fractionable at Alpaca), there is no pick and no trade that day. A
fallback pick still trades only if its price breaks above the opening range before noon, like a strict pick.

**On for the paper worker since Dec 29, 2026.** marby (owner) turned it on after Grok Bot's matched IEX backtest,
where `scanner+fallback` beat strict-only in both periods (Jul 30 to Nov 10 and Nov 11 to Dec 24) at base and
doubled costs. The sample is small (about five months, eight fallback trades in the test period), and a
walk-forward test is still to come.

Switch: the deployed worker reads `FALLBACK_PICK` (`on` / `off`; any other value refuses to start). When it is
unset, `aws_worker.PAPER_FALLBACK_DEFAULT` decides, and that is `on`. So turning the fallback on or off for paper is
a reviewed code change to that constant, which deploys through the normal code-only auto-deploy (the guard still
blocks every Lambda environment change). `live.WorkerConfig` itself stays strict-only by default, so tests and
other callers opt in explicitly.

The CDK stack adds no variable unless deployed with `-c fallbackPick=on` (`FALLBACK_PICK=on`) or
`-c fallbackPick=off` (`FALLBACK_PICK=off`); either is a configuration change, which the guard sends to a
supervised, reviewed deploy. Any other `fallbackPick` value refuses to synth. Before going live, set the constant
back to `off` (or deploy with `-c fallbackPick=off`) unless a later review decides otherwise.

The PP-6 schedules invoke a pinned numeric worker version, so new worker code, and this setting, reach the scans
only once `PaperWorkerVersion` points at a version built from this code. Once `SCHEDULES_FOLLOW_WORKER` is `on`, after each merge the pipeline moves
`PaperWorkerVersion` to the version the worker deploy published, keeping each schedule's on/off state
(`docs/auto-deploy.md`).

To repeat the comparison on the same held-out IEX sessions (same $500 and $25 planned loss, base and doubled costs):

```sh
python -m scripts.download_minute_bars --symbols SPY,QQQ,AAPL,MSFT,NVDA,AMZN,META,GOOGL,TSLA,AMD \
  --start 2025-01-01 --end 2026-12-24 --feed iex --adjustment split --out-dir data/minute-iex
mkdir -p reports && python -m paperpilot.intraday data/minute-iex --fallback --test-start 2026-01-02 --json > reports/fallback-iex.json
```

The `scanner ORB` and `scanner+fallback` accounts run on identical sessions and costs; `by_pick_type` splits the
fallback account into strict and fallback picks, trades, wins and P&L.

Backtest: `python -m paperpilot.intraday <dir> --fallback` adds a `scanner+fallback` account next to the strict
`scanner ORB` and reports strict and fallback picks, trades, wins and P&L separately (`by_pick_type` in `--json`).
Run it on real IEX bars to see how often the fallback trades and whether its trades help or hurt before relying on it.

## Orders and failures

Client IDs: `paperpilot-intra-<date>-<symbol>-entry|stop|exit|flatten`. Each is looked up before it is submitted, so
duplicate or overlapping runs can't double an order.

- **Entry intent first.** The entry's state, its client ID and planned size are saved *before* the order is submitted.
  If the submit call errors or times out, later runs look the ID up. A visible order is handled normally: protected if filled.
  An **invisible** entry stays "unknown": no other entry, never recorded as flat, and **its shares are never sold**, because
  any shares in the symbol could come from other activity. The worker alerts instead, with the held quantity, and the
  flat check records `entry_unknown_position` (alert plus `FlatCheckExposure`) or `entry_not_placed`.
- **Every order is recorded before it is sent.** The stop, exit and flatten orders, like the entry, have their client ID (and
  the order) saved in state *before* `submit_order`. If a reply is lost, later runs look the ID up. If Alpaca doesn't show it
  yet, they resend the identical order, which is safe because Alpaca rejects a second order with the same client ID. While it's still
  unknown it counts as possibly working, so nothing is sold over it. A repeated flat check reconciles its recorded sale
  and never adds another.
- **Lost exit send:** if the 15:55 exit sale never reached Alpaca, the stop has already been cancelled. At the flat check:
  - **The exit is looked up by its ID**, not just in the open-orders list, which can omit it. If it's working, it **is** the
    overnight sale, so no other sale is sent and the run records `left_overnight` with an alert. The flat check never cancels
    the strategy's own exit or flatten.
  - **If the exit isn't visible, the worker rechecks what the strategy still holds first.** If nothing is held, for example because it was closed by hand,
    it sends nothing and records the day as flat. If fewer shares are held than the saved order sells, it does **not** resend the stale order or
    send another, and it alerts. Otherwise it resends the identical order by its saved ID, which Alpaca rejects if it's a duplicate, so it can't double up.
  - **If the resend can't be confirmed,** the run sells nothing and alerts, and a later flat-check delivery retries.
  - **A queued after-hours sale *may* fill at the next open.** A repeated flat check after `left_overnight` does nothing.
- **Before any sale at the flat check,** the saved stop and entry are also looked up **by their IDs**, because the
  open-orders list can omit a working order. If either is still working, it is cancelled and the cancel is confirmed. If its state can't be
  confirmed, the run alerts and sells nothing.
- **Ownership is confirmed before anything is cancelled.** The exit and the flat check first confirm the strategy's own
  shares (`ownership_snapshot`). If they can't be confirmed, nothing is cancelled, so a working stop keeps protecting the position,
  nothing is sold, and the run alerts (`unconfirmed_ownership`). Once confirmed, the cancels run. If a later lookup in the same run
  fails, the confirmed snapshot is used, less any stop fill seen while cancelling, so a confirmed position is never left with
  neither a stop nor a sale.
- **Every sale retry rechecks first.** Before a recorded exit or flatten that Alpaca doesn't show is resent, the strategy's remaining
  shares are worked out again. If nothing is left, it sends nothing and records flat. If fewer are left than the saved order, it sends nothing and alerts.
  Alerts about a queued sale say to cancel it and confirm the cancel before closing the position by hand.
- **Invisible entry at the flat check:** sells nothing and cancels nothing, so a recorded stop is left in place. It alerts
  with the held quantity.
- **Confirmed cancels only.** Exits and the flat check send a sell only after the entry and stop orders are re-read in
  a terminal state (cancelled, filled, expired, rejected). A cancel acknowledgement isn't enough, and a recorded order
  that Alpaca doesn't show counts as **possibly still working**: it is never assumed cancelled or resubmitted. If cancellation can't be
  confirmed, the run sells nothing, alerts, and records `exit_pending`; the next monitor, exit or flat check retries.
  The stop after a partial fill is likewise sized only once the entry is terminal.

- Entry: a DAY limit at the signal close + 20 bps. A partial fill is cancelled after 2 min and the stop is sized to the filled quantity.
  An entry with nothing filled is cancelled after 2 min. A rejected entry alerts, and there is no trade that day.
- Stop: a DAY stop at the opening-range low for the filled quantity. If the price is already at or below it, or the stop is
  rejected or cancelled while the position is open, the worker sells at market at once and alerts.
- The worker only ever sells shares *it* bought today: its filled buys minus its filled sells, capped at the position.
  It refuses to enter if the account already holds the symbol or has open orders in it.

## Safety

- Paper only: the paper URL is required in code and in a CDK validation. The $500 paper
  account number is **required** as the `EXPECTED_ACCOUNT` JSON key in the same Secrets Manager
  secret as the Alpaca keys (`paperpilot/alpaca-paper`). The worker reads the keys and that
  account number from one fetch of one secret version. Every run, in any mode, checks it before
  reading or changing orders. A missing, empty, invalid, wrong, non-`PA` or blocked account makes
  the run refuse and alert. The daily bot uses the same secret field and the same match check.
- Kill switch: the SSM parameter `/paperpilot/intraday/kill-switch` deploys as `on`. Only `off` allows **new entries**,
  and an unreadable switch blocks them. Stops, exits and flat checks always run. During an
  account switch both entry kill switches stay **ON** (ON blocks new entries; OFF allows them)
  until the new worker version is published and all nine schedule pins are verified.
- Lock: a DynamoDB session lock (`INTRA#<date>`/`LOCK`, 55 s TTL) serialises overlapping minutes. A busy monitor
  minute is skipped quietly, because the next minute retries; a busy exit, flat check or missed-scan alerts. State is written with an
  optimistic version check.
- Alerts (SNS email): every run that does something, every problem, and unexpected exceptions (re-raised for the
  Lambda Errors alarm). Async failures go to the SNS on-failure destination. Alarms cover Errors, Throttles, `WorkerProblem`,
  `ScanMissing`, `FlatCheckExposure` and `EventRejected`, plus `ScheduleHeartbeatAlarm`: if the worker gets no
  invocations at all in two market hours in a row (15:00 to 19:59 UTC) on a weekday, the PP-6 schedules have stopped
  (disabled, deleted or failing to deliver), which `ScanMissing` can't catch because a scheduled run raises it.
  Holidays don't trip it, since the schedules still fire and the worker skips the day itself. It also fires if
  someone turns the schedules off on purpose on a weekday.
- Async invoke: 0 retries, 60 s maximum event age, on both the function and the published version. Never replay an old event.

## Deploy (not done here; needs the owner's explicit go)

```sh
cd infra && npm ci && npm test
npx cdk deploy --app "npx ts-node --prefer-ts-exts bin/paperpilot-intraday-worker.ts" PaperPilotIntradayWorker \
  -c notifyEmail=you@example.com -c skipReservedConcurrency=true
# no -c fallbackPick: the code default applies (fallback on for paper); -c fallbackPick=off forces strict only
```

It reuses the daily stack's `paperpilot/alpaca-paper` secret (same paper account). After the
one-time removal of the Lambda `EXPECTED_ACCOUNT` setting, that secret must also hold
`EXPECTED_ACCOUNT` (the `PA...` paper account number) next to `APCA_API_KEY_ID` and
`APCA_API_SECRET_KEY`. `-c expectedAccount=...` is ignored if it is still passed. The outputs `PaperWorkerName` and
`PaperWorkerVersion` go into PP-6's parameters. Then confirm the SNS email, check that all nine schedules are disabled,
enable the protective schedules (monitor, exits, flat checks, missed scan) and the scan, and switch the kill switch `off` last.

Note: the daily 200-day bot trades SPY on the same account. While it holds SPY the worker refuses to enter SPY,
and it never sells shares it didn't buy.

## Known limits: live is not equivalent to the backtest

The worker and the backtest share the signal function, but not the data feed or the execution:
- **Feed:** the worker reads the free **IEX** feed. The PP-2 downloader and backtest can use **SIP**, which is consolidated.
  IEX bars are a slice of volume and can have missing minutes and different highs and lows, so the opening range, breakouts and
  relative volume can differ from the backtest's. The scan uses IEX for both today and its history, so it's
  self-consistent, but it isn't the backtest's numbers. To compare like with like, download IEX bars for the backtest (`--feed iex`).
- **Execution:** the backtest fills every signal at the next bar's open plus slippage. The worker sends a marketable
  limit at the signal close + 20 bps. If the price runs past it, the order **may not fill**, and the trade the backtest
  takes is skipped. A fill can also be partial. Fills land within seconds of the minute, not exactly at its open.
- A gap through the stop can lose more than $25, the same as in the backtest.
- **Accepted pilot limitation (Marby, 2026-12-21):** if the strategy's own buy fills but its order never becomes visible
  at Alpaca, the worker can't tell those shares from shares bought elsewhere. It places no stop, sells nothing, and
  the shares are held overnight with alerts (`WorkerProblem`, `FlatCheckExposure`) until closed by hand in the
  Alpaca paper dashboard. The worker never sells shares it can't prove it bought.

The worker rechecks the entry kill switch and the scheduled entry minute immediately
before a new buy submission. A delayed invocation skips the buy rather than chasing
the signal. This check does not block protective orders or cancel a buy already
accepted by Alpaca.
