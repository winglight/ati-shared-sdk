# Option product boundary

For option research, review, admission, execution and protection, ordinary stock
positions, orders and strategies are absent from the option product domain.
Do not require stock liquidation, order cancellation, strategy shutdown, stock
risk-baseline valuation or stock reconciliation to enable options.

Only `owner_domain='OPTIONS'` claims count toward option risk and pending
cash/buying-power allocations. New option admission must not expire, release,
rewrite or otherwise operate on ordinary-product claims. Historical ordinary
risk baselines do not consume the option loss budget. Existing option positions,
unresolved option orders, owned lots, option claims and native option protection
remain authoritative. Same-domain concurrent requests still share one serialized
capacity check.

Account available funds and buying power remain the actual broker observations.
They are not relabeled, increased or reconstructed as if the native cash account
were different. Preserve broker-native financial refusals, account identity,
source clocks and all original ledgers. Option delivery obligations remain in
their original option lifecycle ledger; ordinary stock strategies never become
owners of option orders or fills.

`INDEPENDENT_FLAT_ACCOUNT` is a retained legacy settings-proof label. Its
flatness check covers option inventory, option orders and option owned lots;
it does not impose stock-account flatness or require a stock inventory source.
