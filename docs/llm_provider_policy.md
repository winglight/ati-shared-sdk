# Agent-internal provider invocation design

Status: implemented by BUG-314, except the explicitly identified durability and
operational limitations below. This document describes the implementation contract,
not a promise of a persistent job scheduler.

## 1. Goals and ownership

A business operation submits one logical asynchronous LLM call. The agent module
owns provider selection, configuration validity, route eligibility, health and
failover. A caller must not infer provider health from a successful admin Test,
select a substitute itself, cap the chain, or retry a failed provider immediately.
A Test exercises one provider at a moment in time; it cannot guarantee that a
later business request with different inputs, load or limits will succeed.

Responsibilities:

| Component | Owns | Does not own |
| --- | --- | --- |
| Studio/business caller | Module, inputs, user identity, task lifecycle/cancellation, execution budget | Provider eligibility, failure classification, retry count, failover chain |
| Shared `LlmService` | Frozen logical request, policy-filtered candidates, dispatch validation, transitions, result and usage recording | Editing the administrator's routing/credit policy |
| `LlmProviderConfigStore` | Registry refresh, CAS persistence, incident health disable | Selecting a more expensive route to escape failure |
| Request governor | Distributed account/provider permits, queue/cooldown, release | Business result generation or durable logical-job storage |
| Provider adapters | One upstream dispatch, protocol normalization, typed errors | Unbounded hidden retries or secret provider substitution |
| Administrator | Enable/repair providers, ordering, routing, failover switch, diagnostics | Per-business-call decisions |

## 2. Public API and compatibility

The public `LlmService.run` accepts module, input variables, template and request
identity, optional continuation and routing subject resolver, and execution budget.
Provider IDs, enabled state and failover limits are not business task options.
HTTP task schemas do not expose provider-chain controls.

`max_providers` is removed from the explicit signature. For rolling upgrades the
boundary recognizes that old keyword, logs a fixed deprecation warning and ignores
its value, including 0, 1, 99 or None. It is not forwarded into `_run_once`.
Unknown keywords are rejected rather than silently altering policy.
`max_attempts` remains a deprecated compatibility argument with a fixed warning;
it no longer controls central failure transitions. Every adapter dispatch receives
`max_attempts=1`. Existing token limits, tenant credit accounting and authorization
remain unchanged. New callers should omit both legacy options.

Explicit administrator `test_prompt` and capability probes are different APIs:
they diagnose the selected provider and must not report success by substituting
another one.

## 3. Logical request and candidate selection

1. Refresh provider registry and templates.
2. Resolve the caller's routing subject and the configured scene/stage policy.
3. Filter by enabled state, capability group, membership and permitted level.
   In compatibility mode use enabled providers and configured priority/active
   provider ordering. With failover disabled, only its configured selected
   provider is eligible. No failure grants access to another tier or membership.
4. Preserve the route/policy snapshot, rendered prompt, attachments and logical
   request ID. Provider changes use these same inputs; they do not create a new
   business attempt or reset the execution budget.
5. Skip open transport/quota circuits until eligible. Rate-limit cooldown is a
   scheduling condition: keep that candidate and wait, not an all-failed outcome.
6. Before every dispatch, including after a wait or earlier provider failure,
   refresh and validate the current policy, membership and exact provider config.
   A concurrent administrator disable, credential change or routing edit prevents
   sending with the stale configuration and returns a distinct retry-required error.

The chain is finite and policy-filtered. Rate-limit waits can repeat within a
candidate; this is intentionally distinct from exhausting the finite chain.

## 4. Async state machine

The call moves through:

`resolve -> select -> scheduled wait (if needed) -> acquire permit -> revalidate -> dispatch`

From dispatch:

- Success: release permit, record usage/result, clear local circuit state, record
  effective provider, and return the result to the original awaiting caller.
- Transport/5xx: release permit, open local circuit, persist health disable,
  notify the existing administrator failure channel, then select the next
  configured candidate without retrying this provider.
- Throttling: release permit with rate-limit metadata, record cooldown, await the
  scheduled delay, then reacquire and revalidate the same provider. The logical
  request remains pending; the caller does not perform this continuation.
- Quota exhaustion: release permit, set quota cooldown, emit the existing quota
  alert, then select the next configured candidate.
- Other provider eligibility failures: follow the classification table below.
- Cancellation: release any permit and propagate cancellation to the original
  task. Never turn cancellation into all-providers-failed.
- Execution budget expiry: return the distinct run-timeout result, not a claim
  that remaining untried candidates failed.
- Exhausted eligible chain: issue the deduplicated unavailable event and return
  the unavailable error. No successful provider result is fabricated.

No first failure immediately dispatches to the same provider again. Only the
throttling transition schedules a subsequent dispatch to that provider, after a
nonzero wait. A local process lock and governor permits are released as required
by their respective lifecycle; cancellation during any awaited wait is supported.

## 5. Error classification and policy

Classification order matters: quota indicators in an HTTP 429 response are checked
before generic throttling. Status codes and typed adapter errors are preferred;
legacy recognizable error fragments retain compatibility behavior.

| Failure | Same-provider action | Registry/health | Administrator notification | Logical call |
| --- | --- | --- | --- | --- |
| Connection/transport error; HTTP 5xx | Never retry immediately | Local open circuit plus persisted enabled=false | Existing provider failure/5xx event | Next configured candidate |
| Generic HTTP 429 / typed rate limit | Scheduled wait, then revalidate and retry | Rate-limit cooldown, no persistent disable | No outage/quotas alert for ordinary throttling | Remains pending |
| Quota/credits exhausted, including quota429/402 | No immediate retry | Existing quota cooldown, not transport-disable rule | Existing quota-exhausted event | Next configured candidate |
| Authentication 401/403 | No retry | Existing open circuit | Existing auth-failed event | Next configured candidate |
| Missing model/404, invalid endpoint configuration, suspended provider | No retry | Existing open circuit | Existing aggregate/failover observability | Next configured candidate |
| Invalid input/context length, incomplete response, processing error | No hidden provider retry | Not a transport-disable incident | No false outage event | Distinct task error |
| Governor unavailable | No upstream dispatch | Fail closed, no provider-disable claim | Existing operational diagnostics | Distinct governor error |
| Policy/membership/provider changed | No stale dispatch | Preserve administrator changes | No false provider outage | Distinct retry-required error |
| Run budget exhausted | No dispatch/retry | Not a provider-disable incident | No all-failed event | LLM_RUN_TIMEOUT |
| Task canceled / outer deadline canceled task | Stop | Release acquired permit | No all-failed event | Cancellation propagates |

`Retry-After` supports positive seconds and HTTP-date. Fractional seconds round
up; zero/negative/past dates still yield a nonzero minimum. If missing/invalid,
use the configured cooldown. An upstream Retry-After is not shortened by the
ordinary maximum circuit cooldown. The existing distributed governor may extend
account-wide waiting further; a rate-limited call cannot bypass that permit.

## 6. Persistent health disable and administrator recovery

`disable_failed_provider` refreshes the registry and compares the exact failed
provider snapshot with the current one. If it was removed, disabled or changed,
this stale response cannot disable its replacement. Otherwise it writes a new
registry version via the existing compare-and-swap database operation. CAS
conflicts refresh and retry a bounded number of times, preserving unrelated
administrator/provider edits and AI policy versions.

This is a health transition, not the ordinary admin edit path: it can disable the
last usable L1 provider, and it does not silently switch off the global failover
setting or change routing. The registry stores enabled=false plus a nonsecret
`healthDisabledReason` and UTC `healthDisabledAt`. Other service instances observe
the disable through their normal registry refresh. Only the successful CAS writer
emits the transport-disable incident alert; concurrent stale losers do not repeat it.

A disabled provider does not automatically return after a local cooldown or merely
because Test succeeds. The administrator must repair and explicitly re-enable it
through existing configuration APIs. A later eligible successful request clears
that service's local circuit. Stored disable metadata describes the previous
incident and may remain historical after an administrative re-enable; it is not a
second enabled flag. Old in-flight failures cannot override edited credentials.

If persistence fails, retain the local open circuit, log the failure, attempt the
existing failure notification and continue to the healthy backup. This is a
best-effort degradation, not a claim that every other process saw enabled=false.

## 7. Alerts, redaction and observability

Reuse existing Cloud administrator notification delivery for transport/5xx,
authentication, quota, successful failover, recovery and all-providers-unavailable.
Connection errors now enter the same failure event family as 5xx even when no HTTP
status exists. This is an availability alert, not proof of a particular HTTP code.

Alerts carry provider ID/name, model, module, logical request ID, classification,
status code when available and safe attempt/state metadata. Raw upstream exception
text, response bodies, authenticated URLs, attempt `error` and state `lastError`
are excluded from notification payloads. Secrets are not added to health metadata.

Transport-disable dedupe is CAS-winner based across processes. Aggregate
all-unavailable signature dedupe and quota circuit state are currently process
local; quota alerts across independent processes are not guaranteed exactly once.
Notification delivery is existing best effort with logged failures, not a durable
outbox. A crash between disable persistence and alert delivery can lose an alert.
These are explicit operational limitations, not hidden guarantees.

Request logs retain logical request identity, selected provider, ordered attempts,
outcome, elapsed time and available token usage. Actual production upstream cause
must come from available safe diagnostics; a provider-list Test or this fix alone
cannot establish why the original BUG-314 upstream request failed.

## 8. Time, cancellation and restart durability

`timeout_seconds` retains the existing cumulative upstream execution-budget
contract. A provider switch never starts a fresh budget. Governor queue time and
scheduled 429 waits are excluded. Therefore repeated throttling can keep a call
pending beyond that many wall-clock seconds.

Callers needing an end-to-end deadline must wrap the await in
`asyncio.timeout(total_seconds)` or cancel the task. This cancellation interrupts
scheduler waits and propagates; it is not swallowed as a provider error. Run budget
expiry returns LLM_RUN_TIMEOUT and does not disable a provider solely because the
business operation's cumulative budget was exhausted.

The logical request and scheduled await are in process memory. This implementation
is NOT a durable job queue: process restart cancels/loses an in-flight wait. Registry
disable survives restart; distributed governor cooldown/leases follow the existing
Redis persistence/TTL policy. Durable job IDs, checkpoint/resume and a notification
outbox would require separate design and migration. The business worker remains
responsible for its existing task recovery policy. Never claim an interrupted call
was automatically resumed by this SDK.

## 9. Rollout and mixed versions

Publish SDK and Cloud changes together, then deploy via the user's existing release
process (publication approval does not authorize deployment). New SDK plus old
callers is safe for the deprecated limits: values are warned and ignored. New
Cloud plus old SDK removes caller caps but does NOT implement the new central
failure semantics; the updated SDK must actually be installed in deployed images.
Provider dependencies belong in the project's base-image build workflow.

Old processes may have old behavior until restarted/upgraded; database CAS refresh
prevents current code from blindly overwriting newer state, but old writers that
serialize only known fields may discard health metadata. Validate the deployed SDK
version and worker restart/recovery through the normal release procedure. No
production provider Test, configuration change, alert or deployment is part of
these offline regression tests.

## 10. Verification map

- `tests/test_llm_openai_compatible.py`: default-provider transport/5xx immediately
  switches, shared request inputs, disable/alert invocation, secret-free alerts;
  configured failover on/off and legacy limits; quota429 classification; scheduled
  Retry-After handling; HTTP-date/minimum; cancellation/outer total deadline;
  provider disable/credential edit during wait; cumulative execution deadline;
  continuation/attachments and provider diagnostics regressions.
- `tests/test_llm_provider_registry_cas.py`: cross-instance persistent disable,
  preserved last-L1/failover policy, one CAS incident winner, obsolete credentials
  protected, and concurrent unrelated admin edits preserved.
- Remaining SDK LLM suites: adapters, policies, membership/capability boundaries,
  secret handling, prompt and governor contracts.
- Cloud tests: real shared-SDK R02 preparation/core failover, no external caps in
  production call sites or task schema, review/image/preparation/generation flows.

Frozen candidate validation: SDK 263 LLM tests and Cloud 227 tests passed. These
are mocked/offline tests. Deployment and a real R02 Generate acceptance run remain
separate checks; no live restoration is asserted by passing unit tests alone.
