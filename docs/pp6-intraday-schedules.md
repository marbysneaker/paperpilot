# PP-6: Intraday scheduler for Alpaca Paper

Separate CDK entry point and stack. It neither changes the current daily bot nor
creates a trading worker, Alpaca credentials, or a kill switch. It defines
disabled schedules, least-privilege delivery permissions, and a delivery-failure
queue with an email alarm. The reviewed PP-5 worker is a prerequisite for activating
the stack. A paper-like Lambda name does not prove that the worker is paper-only.

## Offline validation

From `infra/` (uses the same pinned CDK dependencies as the daily stack):

```sh
npm ci
npm test
npm run synth -- --app "npx ts-node --prefer-ts-exts bin/paperpilot-intraday.ts" PaperPilotIntradaySchedules
```

Under separate deployment approval, use that same explicit CDK app and stack with
`PaperWorkerName`, `PaperWorkerVersion`, and `AlertEmail` CloudFormation parameters.
The worker must be a dedicated `paperpilot-intraday-paper` function (optional suffix),
in the same account and region, pinned to a published numeric version. Confirm the
SNS subscription. Before activating anything, verify all schedules are disabled,
the existing daily stack is unchanged, and the worker's paper endpoint, intended
$500 paper account identity, entry kill switch and explicit risk cap are enforced.

## Rollback and operator checks

Use the personal AWS profile and confirm its account and region before any
approved deployment. Preview the change set or run CDK diff against only
`PaperPilotIntradaySchedules`, never against the daily stack. After deployment,
list schedules in `paperpilot-intraday-paper` and confirm all nine are disabled;
verify the alert subscription and independently validate the worker's failure
alerts before enabling schedules.

Each schedule's state is a stack parameter (`ScanState`, `MonitorOpenState`, ...,
`MissedScanCheckState`), `ENABLED` or `DISABLED`, default `DISABLED`. Once `SCHEDULES_FOLLOW_WORKER` is `on`, after every worker
deploy the merge pipeline moves `PaperWorkerVersion` to the new worker version and passes
each schedule's live state back unchanged (`docs/auto-deploy.md`, "The intraday schedules
follow the worker"), so it never switches one on or off. A deploy by hand that leaves the
state parameters out uses their previous values, or `DISABLED` on the first deploy:
reconcile exposure first if you deploy by hand.

For rollback, block new entries with the intraday worker's kill switch. Confirm
the block, then reconcile and verify all strategy orders and positions are flat
in the intended paper account before disabling the protective schedules.
Never destroy the schedule stack as a substitute for closing a position. If a
delivery fails, inspect the encrypted queue and worker logs, but do not redrive
the old event. The queue is retained on stack deletion for incident review.

## Worker contract and timing

Event payload: `workflow: paperpilot-intraday-paper-v1`, `mode`, and
`scheduled_at` (Scheduler's substituted UTC timestamp). The worker must reject
unknown schema/modes, stale trading events, and invalid calendar/time combinations
before any side effect, and be idempotent across duplicate or overlapping events.
EventBridge Scheduler has [60-second delivery precision](https://docs.aws.amazon.com/scheduler/latest/UserGuide/schedule-types.html);
this does not guarantee execution at the simulation's next-minute opening price.

| Mode | Weekday times in New York | Worker responsibility |
| --- | --- | --- |
| `scan` | 09:45 | Select at most one symbol; never enter from a forming bar. |
| `monitor` | Every minute 09:46–15:54 | Enforce the entry cutoff; then watch only eligible PaperPilot exposure. On half-days, no-op from the exit threshold onward. |
| `exit` | 12:55 and 15:55 | No-op at the wrong close; reconcile and close only this strategy's paper position, never the entire account. |
| `flat_check` | 13:10 and 16:10 | Check only the matching close; alert on remaining exposure or open orders. Do not assume an after-hours market order can flatten it. |
| `missed_scan` | 10:00 | Alert if an exchange session has no scan record. |

All modes no-op on exchange holidays. Use exchange close time, not a presumed
weekday close. The scan/monitor can overlap other modes at certain minutes; PP-5
must provide a shared session lock and order reconciliation. The Scheduler does
not retry a failed handoff. Its dead-letter queue captures delivery failures, not
errors inside an asynchronously invoked Lambda. Before activation, prove the exact
version has bounded asynchronous event age/retries, independent worker failure
alerts, idempotency, safe early-close exits and a confirmed account-level rollback
plan. Never redrive an old trading event. Keep entries blocked until protective
exit/check schedules and notifications are verified. Do not disable protective
schedules while strategy orders or positions are still open.

No AWS deployment or trading is needed to test or review this stack.
