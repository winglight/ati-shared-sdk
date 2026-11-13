# Registered Pine source execution (BUG-718)

`execution.sourceExecutionContract` opts into the registered default variant of
the recovered EMA trend/pullback source. Its source-record hash and exact Pine
code hash are separate identities. Other inputs, trailing/VWAP variants, other
instruments and live tick execution are not accepted by this version.

This is a historical standard-OHLC owner, not a general Pine interpreter or a
claim of live `calc_on_every_tick` equivalence. It owns Pine-style EMA/RSI and
Wilder ATR state, fixed source quantity/fees, close processing, reversal and the
paired ATR bracket. The registered source EE rule is an exact owner marker;
it cannot coexist with legacy enabled exit rules or execute through the generic
EE evaluator. Legacy strategies keep their existing semantics.

History requires provider-verified origin, source version and source manifest
hash. RMA and source positions must not restart at an arbitrary scoring window.
A fresh run begins at the source origin (a request may start earlier); continuation
uses a checkpoint with the same complete binding. An earlier history prefix
cannot be reduced to indicator-only warmup and a new flat account.

Previously active protection is matched before evaluating the completed bar.
New brackets use the pre-fill position snapshot. The source did not request
`calc_on_order_fills`, so initial entries and reversal-created positions do not
receive an invented immediate bracket. ATR can widen or narrow both sides.
Chicago 09:30–16:00 is an entry gate, not a forced session liquidation rule.

Entry commission is paid immediately. A still-open position remains marked to
market at the terminal bar, with its prepaid fee separately reconciled. Reports
must not rebuild terminal equity from closed trades alone or silently flatten.

Unproved equal-distance OHLC dual-hit ordering and newly marketable close-order
queue cases fail closed. The separate prepared cash-only report interface still
requires flat positions and is not advertised as supporting this source.

Tests use synthetic bars and deterministic reference formulas. No 2026 holdout,
external strategy generation, research dispatch, trading or deployment is part
of this code change. External TradingView order-trace comparison remains a
separate validation step; unit tests are not a claim of bitwise engine parity.
