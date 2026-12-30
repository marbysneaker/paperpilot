# Frozen reference sizing audit (#30)

Depends on #44's offline measurement module, not on deployed worker code.
The audit replays identical reference entry, stop and exit templates across
the risk grid, separately for strict and combined modes and base/2x costs.
Cash is compounded independently in each lane; entry and exit decisions
are never changed to accommodate a different size. Quantity is recomputed
against available cash and the fixed dollar risk cap.

Using the synthetic spec in `research/measurement.md`, run:

```sh
python -m research.measurement reports/spec.json --synthetic --sizing-audit --gap-shock-per-share 1
python -m pytest tests/test_research_measurement.py tests/test_sizing_audit.py -q
```

The $1 additional stop gap above is just an illustrative synthetic stress,
not a recommended assumption. Preregister the actual shock, draw count,
window and finite variant family in #27 before any real-data run. Use
`--data` with a verified manifest rather than `--synthetic`, and keep the
result ledger private. The report contains a digest of spec and sizing
mode/shock together. No fresh evaluation while #27/#28/#45 coverage and
fill semantics are unresolved.

## Risk lanes

- $500 starting account, caps $2.50, $5, $10, $12.50, $25, $35 and $50.
- $2,000 starting account, $50 cap; compare with $500/$12.50 (both 2.5%).
- $35/$50 at $500 are explicitly aggressive stress cases. Five hypothetical
  full $50 cap losses cost $250, half the account; actual reference sizing
  may bind on cash instead, and gaps can exceed planned risk.

Each possible entry records starting equity, limit by risk versus cash,
tie, rounding removed, refused min-notional entries, planned stop loss
(including both fees and sell slippage), loss as fraction of equity,
actual simulated exit and after-cost P&L/R. Reference simulation permits
fractional shares unless whole-share mode is selected; it does not
implement the live worker's buying-power buffer, rounded limit/stop,
fractional precision, uncertain/partial fill and missed-entry behavior.
Those need broker/order evidence and #28/#45 before comparing live risk.
A stop-out is not a hard cap. No unknown fill or missing session is zero.
Report percentile distributions, realized losses beyond plan, counts,
conditional R, dollars, return, max drawdown and observed losing streak.

Week-resampled stress samples whole observed calendar-week blocks with
replacement and re-sizes after each simulated P&L on the same sampled
sequence for every capital/risk lane. Holiday weeks differ in length;
min/max sampled path lengths and fractions crossing 10/25/50% loss of
starting capital (ever and ending) are reported. These are conditional
historical stress fractions, **not** real-world predicted probabilities.
Do not resample windows with unknown days, or fewer than two weeks.
A separate hypothetical shock worsens stop exit price by the declared
dollars/share, recalculates exit fees, never changes the stop or planned
denominator, and compounds subsequent cash under the same cap.

No risk recommendation from synthetic tests. After frozen realistic
measurement, compare downside and net dollars/returns, not just raw R.
Previously observed 2026 and 2016–2020 data remain exploratory. No runtime
changes, orders or deployment-setting changes.
