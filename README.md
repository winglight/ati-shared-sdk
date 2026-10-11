# ATI Shared SDK

Private Python SDK shared by the ATI local runtime and ATI Cloud services.

This repository is private and is not published to public package indexes. Consumers must pin a
specific Git commit through the private `packages/ati-shared-sdk` submodule and install the package
from that checked-out directory.

Service applications, deployment scripts, environment files, and UI code do not belong in this
package. Only stable cross-project infrastructure and runtime contracts may be added.

Private `common.options.underlying_market` DTOs and `underlying_client` carry
owner-scoped SPY/QQQ stock chart history and reference quotes through existing
Market/Runner infrastructure. They validate the full execution context, raw
history window, stream owner/sequence and display source. They do not extend
OptionExecutionSpec/Selection exchange contracts or authorize stock/option
orders; underlying reference prices are independent of liquidation economics.

Private `common.options.delivery_close` contracts bind a manually approved
physical-delivery lot/revision to an ordinary reduce-only stock order and its
quantity reservation. Orders and Risk exchange independent delivery proofs;
`OwnedDeliveryLot` exposes separately proven closed/reserved share balances.
The dedicated cash estimator covers long sells and full-cash short buybacks.
These contracts preserve the existing option exchange spec and Account
checkpoint; only attributed delivery-stock review can accompany an exact proof.


Options round cash now supports private owner-scoped native lifecycle effects
and proven delivery stock-exit executions in ResearchRoundEvidence. Empty extras
are omitted to preserve prior option-only snapshots. project_round_cashflows
combines actual option/native/stock cash, verifies remaining quantity agreement,
keeps missing fees unknown and preserves date-only lifecycle precision. This
private evidence extension does not itself extend the Cloud execution-sample
exchange contract or certify native broker connectivity.


`option.execution-sample/v2` adds consent-filtered, opening-fill-linked native
lifecycle attributions and actual delivery-stock exits. V1 wire fields remain
frozen; IngestExecutionSample accepts either explicit version. Public facts omit
private execution context, account, approval and raw lifecycle identifiers.
Native activity and exit identities are scoped hashes. The same
project_execution_cashflows algorithm recomputes Local and Cloud economics;
Cloud checks native retirement ownership, actual stock quantity/direction,
remaining exposure, cash components and fee quality. Closed date-only events
retain closed_ny_date with closed_at=null. Known fees stay separate from missing
fees, which leave net unknown. Corrections update the existing round revision;
existing pairing, consent scopes, digest and exact batch ACK semantics apply.
## Causal H1 candidate features

`ati_shared_sdk.common.h1_ml_features` provides the fixed
`equity-h1-or15-atr20-v1` batch and independent streaming materializers for
supplied equity candidates. Ordered fields: `f_direction`, `f_breakout_atr`,
`f_vwap_distance_atr`, `f_range_atr`, `f_body_atr`, `f_close_location`,
`f_log_volume`, `f_session_fraction`. The complete eight-field profile requires
closed RTH 1m OHLCV, unique candidate IDs, LONG/SHORT direction, five-minute
event/availability clocks, and a bound America/New_York 09:30–16:00 or 13:00
session calendar. Missing closed bars fail; ATR/VWAP warmup returns null vectors.
Preserve the causal input prefix: rolling-window reinitialization changes ATR.
`stream_market_bar_features` requires candidate and calendar context for this
profile and rejects mixed/partial profiles. Existing four-feature behavior is
unchanged. This module does not register a workflow signal generator, persist
state across calls, train models or compute performance.
