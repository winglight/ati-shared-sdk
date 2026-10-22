# Independent daily volatility forecasts

Status: shared-library engineering slice for REQ101. This is a non-trading
forecast capability, not a deployed ML strategy. It does not restore paused ML
work. No fitting, market requests, jobs, worker starts, orders, or deployment are
performed. Synthetic tests are correctness checks, not forecasting evidence.

## What this slice implements

- `common.ml_forecast`: immutable, extra-field-forbidden `ForecastReceipt`,
  explicit versioned `SessionSchedule`, next-session binding and consumption
  context validation. No `action`, `signal` or `confidence` is accepted.
- `common.daily_volatility`: closed 5m TRADES input contract, strictly complete
  intra-session daily RV materialization, exactly 22 consecutive scheduled RV
  observations, inference from externally frozen HAR coefficients and an
  independent historical report. No coefficient fitting function exists.
- RV uses squared differences of log close prices within a session. It excludes
  overnight gaps, does not bridge missing bars, and rejects a session containing
  more than one contract ID. Full cash sessions have 78 closes / 77 returns;
  13:00 half days have 42 closes / 41 returns. No artificial first return exists.
- HAR features are `[1, RV_d, mean(RV_last_5), mean(RV_last_22)]`.
  The receipt includes raw value, positive epsilon, and floor-applied flag;
  reports separately count negative raw forecasts and flooring.
- Information is selected by source session end and availability at the decision
  time. Target is the immediately next session in the supplied schedule.
  Publication must be strictly before that target opens; new consumption expires
  at the target open. Historical report rendering is not new consumption.

## Trust and caller obligations

The caller must supply a complete, authoritative, versioned cash-session schedule
for the covered interval. The library checks New York 09:30 opens, 13:00/16:00
closes, session identifiers, offsets, ordering, and exact next-session membership.
It cannot establish whether a calendar omitted a holiday or valid trading day.
No weekday-based calendar is manufactured. `calendarRef` content-addresses the
supplied schedule; a hash is not an exchange signature or proof of completeness.

Input bar objects use explicit five-minute interval start/end, close confirmation,
source, contract ID and true availability timestamps. Materialization expects a
single-session snapshot. Revisions must be versioned upstream; simultaneously
visible duplicate timestamps reject the session. Rows unavailable at cutoff are
excluded from both RV and the as-of manifest. No OHLCV queries are issued here.

Externally supplied `DailyRV` and `HarBundle` objects must originate from trusted
materialization and frozen artifacts. Their fields/hashes are validated, but
callers still own artifact storage verification and provenance. `EXTERNAL_FROZEN`
is a provenance declaration, not evidence that a training protocol passed.
`SYNTHETIC_FIXTURE` is explicitly for engineering fixtures. Neither creates a
model-training job. FIT cutoff and receipt information cutoff are distinct.

Use `validate_forecast_context` before new consumption; schema parsing alone does
not bind a receipt to the caller's calendar/model/symbol or check staleness.
A scalar such as 0.002 could be either probability or variance. Range checks alone
cannot identify its semantics; keep forecast artifacts out of the signal pipeline.

## Report semantics

`forecast_report` returns `ati.ml_forecast_report.v1`, a JSON-serializable result
with individual receipts, status counts, excluded reasons, and floor diagnostics.
It explicitly says `qualityEvaluation=NOT_EVALUATED` and
`economicEvaluation=NOT_APPLICABLE`. There is no Sharpe, PnL, event probability,
interval coverage, or claim that fixed coefficients forecast well.

## Not complete / remaining integration gates

This slice is not the end-to-end Cloud feature. Still required before marking
REQ101 delivered:

1. Bind the existing trusted market-data and calendar references to these models
   with immutable data/version/rollover provenance and bounded batch IO.
2. Persist forecast results through the existing Cloud artifact lifecycle;
   implement authorized report retrieval/presentation and capability declarations.
3. Validate direct Cloud and root-project consumers using synthetic references;
   verify restart / lifecycle / batch-stream requirements wherever implemented.
4. Independently review the final integration and record limitations. Do not
   advertise a catalog objective as runnable before all supporting paths exist.

Any real-data evaluation, fitting, resumption of ML, state switching, economic
consumer, Shadow/Paper or deployment remains outside this approval. No API,
worker-stage registration or trading capability was enabled by these files.

## Tests

Run `pytest tests/test_daily_volatility_forecast.py tests/test_ml_signal.py`.
The fixtures exercise numeric RV, half-day/DST boundaries, bad coverage,
rollover, late data, fixed-bundle inference, causal prefix behavior, expiry,
semantic isolation and report exclusions. They do not establish statistical
validity or substitute for real pipeline/calendar integration tests.
