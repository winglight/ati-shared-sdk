# IBKR profile option fee estimates

New local fee calculations are `BACKTEST_ONLY`. Its configured
fee tables, registered fee policies and historical profile proofs cannot
authorize current PAPER or LIVE entries or supply trading-research fee values.
Runtime trading and trading-research costs are taken only
from broker responses; actual commissions come from the native fill/fee ledger.
See [native OPEN funding](native-open-funding.md) for the active runtime contract.
Legacy estimate/replay objects remain readable without rewriting their evidence.

`ibkr_fees` holds the versioned US stock/ETF option fee configuration and deterministic
component calculator. Configuration belongs to the existing IB profile. Reading or
saving a draft does not require broker entry readiness and grants no send authority.
Unknown account plan, monthly volume, customer classification, taxes or introducer
charges remain unknown. Do not copy historical test budgets or silently fill zeros.

The 2026-11-14 source snapshot uses IBKR's current commissions-options.php and the
November1,2026 on-exchange ORF table. All20 venue source references are retained.
The old optcoms.php snapshot is not substituted for current charges. Components
include marginal commission tiers, direct routing, per-leg order minima, OCC,
CAT, sell-side SEC, the dated TAF holiday, ORF, conditional exchange charges,
and explicitly declared profile tax/introducer inputs. Signed exchange rebates
remain visible. Missing execution conditions produce null components and no total;
the known subtotal and published ORF alternatives are not an all-in upper bound.

`catalog()` includes the official sources, rate snapshot, participant/route choices
and explicitly labeled QQQ condition examples. These examples are not account facts.
Maker/taker, counterparty, penny classification, auction/book and routed status can
change fees. The calculator never derives them from Delta or invents a future venue.
Opening and closing use their own specified per-leg premiums and action directions.
The calculator does not split a combination's net price into fictional leg prices.
All model amounts are canonical decimal strings. Component math rounds upward only
at12 decimal places; a complete displayed total rounds upward to a cent. Actual
statement charges and allocation ledgers retain their original amounts separately.

`IBKROptionFeeProfileSource` preserves the real current execution context, profile
revision, connection revision and exact configuration hash. The Runner's authenticated
`/fees/current` and `/fees/estimate` endpoints accept no caller-selected account or
profile. A normal `configured=false` response preserves the legacy native source path.
Configuration completeness describes backtest estimates only, not entry permission.

`NativeOpenProfileFeeEvidence` is a retained historical IBKR PAPER model method,
`NATIVE_OPEN_PROFILE_FEE_ESTIMATE`. It requires the genuine exact OPEN what-if,
its original request binding and native margin for every spread/short entry.
It never manufactures a CLOSE what-if, certificate, fee registry or broker guarantee.
The full supported1–3-leg payoff must remain bounded. Funding follows the existing
native-entry debit/payoff/collateral arithmetic; short-leg margin is not inferred
from the paid-long model. Fee reserves ignore favorable rebates, retain any higher independently observed
native OPEN charge for opening only, and retain the
explicit attempt assumption: one opening estimate per attempt, a closing estimate
already covering the plan's maximum attempts. Each attempt repeats the initial
observed monthly-volume-tier commission; hypothetical future discount tiers are
not credited. Within the initial attempt, tiers remain marginal across contracts. Other independent Risk checks remain.

The proof replays both side-specific fee calculations against the frozen real profile.
OPEN premiums use actual ask for buys/bid for sells; CLOSE uses opposite actual BBO
or the explicitly retained per-leg stop scenario. The latter is an estimate of a
future close, never a guaranteed future premium or fee ceiling. Complete component
coverage is necessary to replay this historical funding proof. Partial calculations
remain readable as legacy evidence without entry authority. Neither
complete nor partial profile estimates may authorize a new entry.

The proof's as_of preserves the oldest native cost/quote/Greek observation. Its
expiry is the minimum of each original native OPEN5-second validity, exact request,
market/calendar validity, original plan quote age and entry cutoff. Calculation or
profile receipt times do not renew broker evidence. A PLAN_REVIEW proof may use a
fresh genuine RESEARCH snapshot but cannot authorize ENTRY. Financial ENTRY still
requires its native executable ENTRY snapshot and all existing Account/Orders/Risk
checks. Independent model pricing, research scans and draft fee configuration do
not require this financial proof or a new option quote before the session opens.


An unspecified pricing plan is saved as `UNKNOWN`, never silently as Pro. Its
commission and exchange components remain null with `PRICING_PLAN_UNKNOWN`,
while independently known official components remain available. Existing
explicitly saved Pro/Lite configurations are not rewritten by the draft default.

The catalog exposes two hashes: `pricing_hash` pins the unchanged versioned
financial-rule directory, including every rate/source field; `content_hash` also
covers the complete UI/options metadata. `FeeEstimate.catalog_hash` continues to
pin `pricing_hash`. Adding an UNKNOWN UI choice cannot invalidate historical
Pro/Lite evidence; any change to a catalog rate or retained source changes the
financial hash and its estimate replay.
