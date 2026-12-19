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

## Frozen economics parity guard

The immutable Cloud `f4be918d` fixture predates the source execution owner
(`80afbcf`) and passive causal observation (`728d4c0`). The close-method AST
guard initially omitted these reviewed extensions, producing one false failure
even though its legacy numerical parity cases passed. The guard now checks the
exact source-protection time condition, causal receipt call, and prepaid-fee
settlement, including their neighboring statements, before comparing every
remaining AST node with the unchanged fixture. It neither skips the method nor
replaces the frozen baseline. Production execution code is unchanged.

Source stop/target exits may share entry time only when the bar is not earlier
than entry; other reasons and pre-entry times retain the ordinary time guard.
Closed-trade PnL includes both commissions, while cash adds back the already-paid
entry fee to avoid charging it twice. Missing or mismatched prepaid checkpoints
are rejected. Full/chunked source replay and passive-observer comparisons cover
these behaviors. Mutation cases additionally verify that changing the fee
arithmetic, time/reason restrictions, receipt arguments/order, or legacy PnL
calculation still fails the AST guard.

The companion execution-schema and session-policy parity checks also predated
later opt-in policies. The complete reviewed addition of 14 optional fields and
19 definitions is pinned in
`tests/fixtures/historical_execution_schema_extensions.json`; the test combines
it with the untouched legacy schema and compares the entire result. Legacy
default serialized values still compare exactly with the legacy model. Session
checks pin source close, fixed-session clock selection and deadline-open pricing
before comparing the remaining original AST. Mutation tests reject extra schema
fields, loosened definitions/defaults and widened session conditions.

An updated stop or target that is marketable on the close fills at that close
when the source submits no competing reversal. If the source has submitted an
opposite market entry on that close, it closes the old lot and opens one
opposite lot at the same close. The refreshed protection belongs to the old
entry, so it does not fill again or attach to the new lot. Previously active
protection still matches before the completed-bar evaluation, and unproved
equal-distance OHLC dual-hit ordering still fails closed.
The separate prepared cash-only report interface still
requires flat positions and is not advertised as supporting this source.

Tests use synthetic bars and deterministic reference formulas. No 2026 holdout,
external strategy generation, research dispatch, trading or deployment is part
of this code change. A standalone TradingView test on MNQ 5m observed all 24
combinations of held side, stop/target, equality/one tick through, and
opposite/none/same-side signal. All eight opposite cases closed by the new
entry ID at the bar close and left one opposite lot. The 16 controls closed
by the protection ID at the bar close and ended flat. Every observed old
lot closed once with its original one-contract quantity and two $0.50 fees.
The independent v5 probe in
`tests/fixtures/pine_close_queue_probe_v5.pine` exposes held direction, stop or
target, equal or crossed trigger, and the presence or direction of the second
entry. The test bar and the order IDs identify whether the competing orders
settled on the same close. It uses only closed historical bars.

## ORB/VWAP close reference (BUG-1099)

`ati_shared_sdk.common.pine_orb_source` evaluates the frozen default Pine v5
source on standard, completed one-minute NQ or MNQ bars. Supply the exact
source hash, full chart history origin, exchange trading day, and actual
position and average fill price after standing orders match. The decision
includes both named ATR exits at the pre-fill average, the market entry, and
the time or session close requests. A direct reversal retains the source's
hold timer until a flat position is observed.

The local reference replay emits same-close entry and reversal fills on
unambiguous bars. It stops at competing close orders, tick-rounding cases that
could change fills, and equal-distance dual touches. The published MNQ
report contains bracket exits only. It does not establish the order between
an opposite entry, its new bracket, and a coincident close request on NQ.
This reference is not registered as a Studio execution owner.

`compare_native_trace` compares a separate native report with that reference.
Supply the symbol exactly as recorded by the chart, Pine code hash, 1m
timeframe, replay origin and last candle from both sources. Each native row
identifies the order ID, entry or exit side, price, quantity and candle-open
label. Preserve the reported order within each candle and split a direct
reversal into its one-contract closing and opening legs. A match means every
supplied leg agrees at this resolution. A different or missing leg reports
its first position in the sequence, and unproved broker paths stop the replay.

## VSA Absorption next-open reference (BUG-974)

`PineVsaReferenceReplay` evaluates the default published script `wPuAT5a1`
on completed MNQ five-minute candles. Supply the chart's full history from
its recorded origin and the verified Pine source SHA-256. The whole-chart
entry point checks all candle opens against separately supplied chart
intervals. Unexpected holiday candles and missing regular candles stop
the replay. Signal detection uses the current volume against the
20-value moving average, directional volume against its five-value moving
average, the prior candle's delta comparison, and the current candle
direction. The published code computes a spread filter separately and leaves
it out of both entry conditions.

Market orders wait for the next observed bar open. A direct reversal emits
two one-contract legs at that open with the new entry ID. Both source exits
are recomputed at each close from that candle's low or high and close. The
active bracket belongs to its entry ID. It uses the prices from the prior
close, including for a new lot entered at the open, and leaves the two sides
of a completed lot's bracket behind. The candle label and open/intrabar
phase are available for comparing against an independent trade export.

The VSA reference uses the SDK protective order price grid. Native MNQ
examples include buy stops at 17029.00 (January 18, 2024) and 17748.50
(April 25, 2024), a sell stop at 18738.25 (July 30, 2024), and a sell
limit at 17865.75 (April 7, 2025). The reference stops on opening
collisions between market and bracket orders and equal-distance OHLC paths
with both exits touched. Optional fixed commission is recorded per leg. Optional tick slippage applies to market
and stop fills. The original Audit plan and the Studio execution registry
still require an independently verified source and native order trace.
