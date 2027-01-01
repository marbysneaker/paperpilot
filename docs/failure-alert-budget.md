# PP #57 — failure email budget

## What changes
- Both daily and intraday PAPER Lambdas use the same dedicated DynamoDB table
  `paperpilot-failure-alert-budget` (one small item per New York **calendar date**;
  market-day boundaries therefore handle DST, holidays and after-close runs).
  A strongly consistent read + conditional put reserves one notification slot
  before publish. Conflicting writers reread; ambiguous writes or exhaustion
  fail closed. Expired rows are removed by TTL after 14 days.
- Five routine failure attempts, four reserved distinct critical attempts, one cap
  summary: at most ten **application SNS publish attempts per reservation day**
  across both workers. First occurrence alerts if its pool has capacity; repeated
  routine problems wait an hour; repeated critical incidents do not consume more
  reserved slots without observed recovery. Recovery is logged, clears the
  active fingerprint, and does not reset the budget. One summary after a pool is
  exhausted records suppression count as of that reservation; subsequent counts
  remain in the table and structured log/metric. Different static worker,
  operation and category distinguish root causes; no order IDs, credentials,
  variable timestamps or arbitrary exception text are put in the fingerprint or
  new failure emails. SDK retries are disabled for the publish and budget calls.
  No refund/retry after ambiguous response. If time, table, or publish is
  unavailable, retain observable failure and suppress email. A critical event
  beyond the cap still emits structured status and existing worker alarms.
- Successful scan/order/signal emails are not counted as failure alerts. Existing
  trading, account checks, schedules, exits, state/audit, and independent alarm
  behavior are unchanged. The intraday Lambda async `OnFailure` destination
  previously sent a second SNS email per unexpected error, bypassing any Python
  cap. The proposed destination is a retained, encrypted private SQS queue,
  14-day retention; no consumer, no replay. A CloudWatch queue-depth alarm
  reports transition into an incident. Existing alarms still send their own
  state transitions, and delivery failure alerts are independent. This is NOT a
  guarantee of exactly ten delivered emails: SNS delivery duplicates,
  independent alarms, older pinned worker versions and healthy notices are
  outside the application reservation cap.
- Operational checks: CloudWatch worker errors/WorkerProblem and structured
  FailureAlertObserved/Reserved/Suppressed/BudgetUnavailable/PublishFailed/
  Recovered records; suppression metrics in each existing namespace; read the
  budget row's counters and the failure queue (authorized operator only,
  never replay). Existing audit/state remains the source for reconciliation.
  Message content may include sensitive details in AWS-managed destination
  payloads or existing logs; keep access private. New reports contain only
  controlled categories and counts.

## Required deployment review
This is a one-time infrastructure migration, not an ordinary code-only update.
The PR adds a narrowly scoped preliminary CDK diff rule and an exact final
change-set guard: previous and proposed full templates must differ only by the
reviewed retained table, queue, TLS-only deny policy, queue alarm, two precise
table operations/queue operations on exact ARNs, and the code/publication
changes. Both worker failure destinations must move from SNS to that queue;
the qualifier and output must follow the new retained-old/new version pair.
Any additional resource, IAM, environment, retry or parameter change is blocked.
The exception is only for new additions absent in the previous template; it
cannot authorize subsequent edits to those resources. The normal guard
continues to validate code and version changes, after the proven migration
deltas are projected away. Both stack previews must pass first. CI requires
daily before intraday in DEPLOY_STACKS during migration.

Independent exact-head review and green CI are required before merge under the
existing paper-only cadence. No keys, switches, account or risk changes.
After automated rollout, verify table TTL, retention and narrowly scoped IAM;
queue encryption, no event source or replay, same SNS topic and alarm actions;
new worker version and all nine numeric schedule pins/states. If the live
change-set shape doesn't match the tested one, the guard must stop; investigate
the actual mismatch, never disable the guard or use root. Preserve old version
and table/queue for investigation; if rollback is needed, review the exact
rollback change sets and account for old SNS destination behavior. No real
trade or manual worker invoke during verification; use mock failure tests plus
next scheduled scan, then inspect logs/metrics and reconcile paper status.
No actual AWS changes are made by creating the PR.

## Cost
At 400 failing invocations/day x 22 days, roughly 8,800 read and conditional
write requests/month, usually under a few cents at on-demand request rates
(small bounded rows; more WCU as incident list grows). Retention is 14 days,
one row/day. SQS similarly small. Three extra CloudWatch metrics per namespace
may cost around $1.80/month before free allocation, plus one queue alarm,
log ingestion, PITR and any existing charges; validate in AWS Pricing/Cost
Explorer. No always-on compute.
