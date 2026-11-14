# Native OPEN funding and broker fees

`build_native_open_policy(spec, opening_request, opening_preview, calendar,
now=..., purpose='ENTRY'|'PLAN_REVIEW')` constructs the typed
`NATIVE_OPEN_BROKER_OBSERVED` policy for the current IBKR PAPER adapter.
It retains the exact qualified OPEN request and authentic broker what-if response.
No reverse CLOSE what-if, registered fee schedule or local profile fee calculator
is required or used. New local fee calculations are BACKTEST_ONLY; trading
research also uses broker-reported fees, preserving unknowns. Legacy estimates
remain readable. PLAN_REVIEW evidence cannot authorize ENTRY.

Every short/spread requires the actual native OPEN margin. A paid-long order with
missing native margin is funded by its full gross premium; its original native
margin remains null. Bounded gross payoff, current funds, assignment collateral,
native permission/shape, actual executable quotes, order protection and existing
user risk limits remain required. Native OPEN must be acquired and initially
assessed within its original five-second source window. An already approved fixed
LMT retains its existing writer handoff of at most30seconds, narrowed by the exact
native request, calendar and entry deadline. Claim/send still validate independent
current funds, permissions and writer/guardian protection. Triggered/model entries
and PLAN_REVIEW retain five seconds. Handoff does not renew source freshness;
quote/account clocks and their existing limits are unchanged.

The OPEN broker what-if fee is a current-order estimate, not an actual paid fee,
a future closing estimate or a guarantee. `opening_fee_cash` retains its directly
reported value or null. `closing_fee_cash` and `metrics.total_fee_bound_cash` stay
null. No missing fee is replaced with zero, copied from OPEN into CLOSE, or
multiplied into a speculative future commission reserve.

Metrics explicitly identify `fee_coverage=BROKER_OPEN_ESTIMATE_FUTURE_FEES_UNKNOWN`.
`gross_max_loss_cash` and `max_loss_cash` identify bounded gross price exposure.
Funding and incremental risk include any directly reported OPEN estimate in
addition to price risk, while future fees remain unknown. These metrics cannot
be presented as guaranteed all-in loss or net PnL. Actual costs and net PnL use
native fills and fee-ledger events, retaining unknown fees until broker reports
arrive. Historical fee-policy/metric JSON retains its original replay and hashes.
