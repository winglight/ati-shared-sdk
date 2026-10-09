# ATI Shared SDK

Private Python SDK shared by the ATI local runtime and ATI Cloud services.

This repository is private and is not published to public package indexes. Consumers must pin a
specific Git commit through the private `packages/ati-shared-sdk` submodule and install the package
from that checked-out directory.

Service applications, deployment scripts, environment files, and UI code do not belong in this
package. Only stable cross-project infrastructure and runtime contracts may be added.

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
