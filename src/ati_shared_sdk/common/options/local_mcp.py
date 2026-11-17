"""Local MCP routes. Both Gateway admission and Options dispatch use this map.

Local owns research and execution. These tools only use the established Local REST
commands; no broker, Risk or Orders private endpoint is exposed to the agent.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class LocalOptionTool:
    name: str
    method: str
    path: str
    description: str


def tool(name, method, path, description):
    return LocalOptionTool('local_options_' + name, method, '/options-api/v1' + path, description)


TOOLS = (
    tool('chain', 'GET', '/research/chain', 'Read the complete mirrored native option chain for a neutral US stock or ETF symbol and expiry range. Source clocks and missing facts remain explicit. No account readiness, import, basket or order prerequisite.'),
    tool('strategy_templates', 'GET', '/research/templates', 'Read all original 21 strategy templates for the selected underlying; no trade authority.'),
    tool('strategy_scan', 'POST', '/research/scan', 'Generate ephemeral ranked candidates using the original strategy compiler and filters. Preserve denominator, exclusions, missing data and source clocks; never save a combination or submit an order.'),
    tool('strategy_advice', 'POST', '/research/advice', 'Generate configured AI or native GEX strategy suggestions. Explicit user adoption is separate; no order or risk changes.'),
    tool('valuation', 'POST', '/research/valuation', 'Evaluate native American-model prices and Greeks, including explicit underlying/IV scenarios. Premarket preparation is allowed with sourced ETH inputs; modeled values are not executable quotes.'),
    tool('selection_prices', 'POST', '/research/prices', 'Read independent per-leg A/B and optional AI/GEX price candidates for fixed economic legs. No basket, plan save, account readiness or order. Advice is not adoption.'),
    tool('selection_history', 'POST', '/research/history', 'Read native per-leg or underlying candles for fixed economic contracts. Preserve native source and coverage; no synthetic fills.'),
    tool('terminal_preferences', 'GET', '/research/preferences', 'Read owned global risk settings and saved watchlist records; independent of current broker health.'),
    tool('save_terminal_preferences', 'POST', '/research/preferences', 'Save explicitly authorized global risk settings or watchlist records with owner-scoped CAS and idempotency. Watch records do not create a saved trading-combination entity or any order.'),
    tool('direct_preview', 'POST', '/direct/preview', 'Prepare a short-lived signed order review from fixed legs, independently specified prices and saved global risk. Does not persist a combination or send an order; explicit trading approval is still required.'),
    tool('submit_direct_order', 'POST', '/direct/orders', 'Financial action: submit the exact signed review only with explicit trading authorization. Preserve the original ticket, signature and idempotency key across uncertainty. Durable acceptance is not dispatch or a fill. Native current-account Risk, atomic multi-leg Orders and broker checks apply.'),
    tool('direct_orders', 'GET', '/direct/orders', 'Read owned durable direct orders without a current broker binding.'),
    tool('direct_order', 'GET', '/direct/orders/{identity}', 'Read retained order state and optional native protection, orders and positions. A peer outage must not hide the retained order.'),
    tool('direct_history', 'GET', '/direct/orders/{identity}/history', 'Read native retained fills, lifecycle cashflows and fee revisions, including unknown fees, without requiring a current broker binding or healthy Risk.'),
    tool('direct_control', 'POST', '/direct/orders/{identity}/controls', 'Financial action: enqueue an explicitly authorized per-leg repricing or protection revision with observed CAS. Opening replacements cancel and reconcile the original group before sending only proportional remaining quantities. Preserve the exact unknown command and do not widen global price/risk bounds.'),
    tool('direct_controls', 'GET', '/direct/orders/{identity}/controls', 'Read durable control phases and original native receipts before retrying an unknown chart command.'),
    tool('direct_cancel', 'POST', '/direct/orders/{identity}/cancel', 'Financial action: persist an authorized cancel/close intent with CAS, including before native binding. Native protection closes owned exposure; a cancellation request is not proof of flat positions.'),
    tool('algorithm_providers', 'GET', '/algorithm-providers', 'Read the versioned deterministic price providers and actual capabilities. No model call or execution authority.'),
    tool('gex_price_advice', 'POST', '/baskets/{basket_id}/algorithm-price-advice', 'Generate retained chain-only GEX shape and native American-model fixed-leg price groups with explicit quote source/horizon. Research preparation only; no readiness prerequisite, plan saving, adoption, AI or orders. Preserve source clocks, missing inputs, full result/hash and original key on uncertainty.'),
    tool('gex_price_result', 'GET', '/baskets/{basket_id}/algorithm-price-advice/{result_id}', 'Read exact owned frozen GEX price advice without recomputing or extending TTL. Any adoption must explicitly select complete groups and retain source evidence; actual runtime edits still use protected native controls.'),
    tool('funnel', 'GET', '/performance/funnel', 'Read an owned trading-day research-to-execution funnel and evidence packet: distinct combinations, algorithms, stage gaps, no-fill observations and actual PnL. Missing Studio scope or financial evidence stays unknown. No AI invocation or financial mutations.'),
    tool('execution_issues', 'GET', '/performance/execution-issues', 'Read historical execution faults separately from waits, cleanup and scheduling; inspect implementation and PAPER retest status. Regression success never implies a trading pass.'),
    tool('record_issue_retest', 'POST', '/performance/execution-issues/retests', 'Record a PAPER issue retest from an owned retained round and current native financial projection. Server derives baseline/recovery/failed/pending status; callers cannot claim a pass. Old trades are historical evidence only. No orders or plan changes.'),
    tool('save_funnel_scope', 'POST', '/performance/funnel/scopes', 'Record expected research templates and observed Studio selection IDs/hashes/categories for a trading-day analysis scope. Research observations only; not orders, confirmations, fills or performance claims. Preserve source completeness and provenance.'),
    tool('submit_funnel_analysis', 'POST', '/performance/funnel/analysis', 'Retain external AI hypotheses against the exact current funnel packet hash and owned evidence IDs. Always EXTERNAL_UNVERIFIED; state missing evidence. No trade or parameter changes.'),
    tool('archive_expired', 'POST', '/baskets/archive-expired', 'Archive owned baskets only after their last native session and completed flat financial reconciliation. Retains all plans, orders and fills; active or uncertain exposure remains visible. Requires archival authorization.'),
    tool('context', 'GET', '/execution-context', 'Read the system current bound broker/account/environment/generation. Use this account without asking the user to select it again. Does not activate or switch accounts.'),
    tool('capabilities', 'GET', '/accounts/current', 'Read current account and adapter capabilities with original evidence clocks.'),
    tool('account_snapshot', 'GET', '/accounts/current/snapshot', 'Read native funds, positions and open orders for the current bound account. refresh=false uses retained evidence; explicit refresh=true collects through the existing Account service. Preserves source clocks and failures; never activates, reconciles, switches account or grants execution authority. Optional diagnostics, never a research or preparation prerequisite.'),
    tool('limits', 'GET', '/accounts/current/limits', 'Read current-account option-domain limits and OPTIONS claims. Ordinary stock positions, orders and strategies are absent from option admission and risk baseline; never require stock valuation, flatness, cancellation or strategy shutdown. Preserve actual native available funds. A stale Risk context does not block independent research or pricing preparation.'),
    tool('account_readiness', 'GET', '/accounts/current/readiness', 'Execution diagnostic: read retained versus current context and original policy/recovery blockers without activation or authority. Not a prerequisite for research, import, drafts, model valuation or pricing preparation.'),
    tool('sync_journal', 'POST', '/accounts/current/journal/sync', 'Administrator-only bounded ingestion of existing native broker events through the established Orders collector. No client financial facts or cursor overrides; never submits or cancels orders. Read progress before continuing another bounded page.'),
    tool('activate_account', 'POST', '/accounts/current/activate', 'Administrator-only activation of the explicit server-configured account policy through independent Account/Orders/Runner proofs. An expired PAPER policy renews only while independently flat without claims and with non-increasing limits. An explicitly selected server-configured PAPER phase can change its budget only when independently flat without any claims; S19 phase admits cash-secured puts only and must restore the ordinary phase before other entries. Requires user authorization of account and limits. Never submits orders, grants entries, clears halt or modifies LIVE policy.'),
    tool('update_limits', 'POST', '/accounts/current/limits', 'Administrator-only account limit update with current target and CAS. Requires explicit user authorization for these amounts.'),
    tool('cloud_selections', 'GET', '/cloud-selections', 'List owned Studio research selections through the established Cloud pairing, with pagination.'),
    tool('import_selection', 'POST', '/cloud-selections/{selection_id}/import', 'Import one owned Studio selection for independent Local review. Does not confirm or start a trade.'),
    tool('imports', 'GET', '/imports', 'List Local inbox summaries with cursor pagination.'),
    tool('receive_import', 'POST', '/imports', 'Receive an existing JSON Studio bundle through the established signature, pairing and ownership checks; no final confirmation.'),
    tool('import', 'GET', '/imports/{import_id}', 'Read one owned JSON import and retained review state.'),
    tool('import_reference', 'GET', '/imports/{import_id}/cloud-reference', 'Read immutable Studio and retained Local review price references for one owned import. Source clocks remain historical; not current quotes or an order price.'),
    tool('import_history', 'GET', '/imports/{import_id}/market/history', 'Read a bounded page of native trade history for an exact owned reviewed import selection and contract. Preserve qualification, date, timeframe, cursor and coverage checks; no automatic requalification or subscriptions.'),
    tool('review_import', 'POST', '/imports/{import_id}/review', 'Resolve imported contracts on the selected account and retain independent review evidence.'),
    tool('accept_import', 'POST', '/imports/{import_id}/accept', 'Accept the exact reviewed import as a Local basket draft. No order or final plan confirmation.'),
    tool('baskets', 'GET', '/baskets', 'List owned non-archived basket summaries with pagination. Follow every cursor for all-combination coverage.'),
    tool('basket', 'GET', '/baskets/{basket_id}', 'Read one owned basket, exact draft/plan, source selection and retained version.'),
    tool('archive_basket', 'POST', '/baskets/{basket_id}/archive', 'Archive or restore an owned retired basket with CAS. Preserves financial history and rejects active rounds; archiving revokes available entry grants. Requires explicit archival authorization.'),
    tool('preflight', 'GET', '/baskets/{basket_id}/preflight', 'Execution diagnostic: read current contract/account/quote/calendar blockers for one basket without activation or authority. Not a prerequisite for independent research, import or pricing preparation.'),
    tool('workspace', 'GET', '/baskets/{basket_id}/workspace', 'Read owned confirmed-plan workspace observations using its exact plan_id. Retain stale/unknown evidence and original account binding; never prepares, confirms, starts or renews a plan.'),
    tool('market_history', 'GET', '/baskets/{basket_id}/market/history', 'Read one bounded native history page for exactly one owned plan_id or draft_version. Choose history_date (New York date) OR both time_from and time_to; never combine the date with explicit bounds or supply only one bound. Bounds must be UTC RFC3339 timestamps ending in Z, with 0 < time_to - time_from <= 1 day. Omit all window fields to use the native default. Preserve native binding/account guards; no synthetic bars, account switching, subscriptions or execution authority.'),
    tool('templates', 'GET', '/proposal-templates', 'Read the supported Local pricing/timing/exit rule templates and exact pins.'),
    tool('algorithm_options', 'GET', '/baskets/{basket_id}/algorithm-options', 'Read exact available algorithm choices and missing inputs for an owned draft or proposal. Returns an evidence packet, never selects or trades.'),
    tool('recommend_algorithm', 'POST', '/baskets/{basket_id}/algorithm-recommendation', 'Request configured local AI advice, or submit an external AI candidate_id and rationale against the exact packet_hash/CAS. Only available algorithms accepted. Then explicitly save preferences or adopt the proposal with recommendation_id; advice cannot confirm or trade.'),
    tool('summarize_funnel', 'POST', '/performance/funnel/summarize', 'Request configured local AI to review the program-generated decision report for an exact period/evidence hash. Stores evidence-linked hypotheses and recommendations only; no trade authority.'),
    tool('installed_templates', 'GET', '/templates/installed', 'List installed Local model templates; no implicit installation.'),
    tool('template', 'GET', '/templates/installed/{template_id}/{version}', 'Read the exact installed template definition before selecting its pinned rules.'),
    tool('install_template', 'POST', '/templates/install', 'Administrator-only installation of an existing JSON template using the established validation.'),
    tool('apply_template', 'POST', '/baskets/{basket_id}/templates/apply', 'Apply an exact installed template pin to the selected basket draft with CAS.'),
    tool('revise_prices', 'POST', '/rounds/{round_id}/revise-prices', 'Revise current round SL/TP through native protected execution, including explicit price revisions. Read current control_context first.'),
    tool('plan_defaults', 'GET', '/baskets/{basket_id}/plans/defaults', 'Read editable defaults for all required risk limits. Greek tolerances are policy suggestions, not measured broker Greeks or execution permission.'),
    tool('save_plan', 'POST', '/baskets/{basket_id}/plans/save', 'Current plan path: save executable settings directly without separate review_plan, prepare_plan or confirm_plan. Does not start orders; native current-account execution checks still run at entry.'),
    tool('save_preferences', 'POST', '/baskets/{basket_id}/preferences', 'Save explicitly selected groups, fees, risk and schedule as a versioned draft; no final confirmation.'),
    tool('save_draft', 'POST', '/baskets/{basket_id}/draft', 'Save the exact reviewed execution SPEC and current target using CAS; no final confirmation.'),
    tool('estimate', 'POST', '/baskets/{basket_id}/workspace/estimate', 'Calculate retained A/B pricing references with shared quote freshness and synchrony checks; not execution authority.'),
    tool('propose', 'POST', '/baskets/{basket_id}/proposals', 'Create a durable Local plan proposal with explicit fixed inputs.'),
    tool('model_propose', 'POST', '/baskets/{basket_id}/server-research-proposals', 'Create a model proposal from current Local native inputs; preserves source pins and research-only limitations.'),
    tool('proposal', 'GET', '/proposals/{proposal_id}', 'Read durable proposal state and results; recover unknown submissions here.'),
    tool('adopt_proposal', 'POST', '/baskets/{basket_id}/proposals/{proposal_id}/adopt', 'Adopt the exact selected proposal variant as a Local draft under the existing independent Risk checks.'),
    tool('review_plan', 'POST', '/baskets/{basket_id}/plans/preview', 'Optional legacy draft path, not required by save_plan: request independent Risk PLAN_REVIEW for the exact saved draft. May establish Risk account state; not an order.'),
    tool('broker_preview', 'POST', '/baskets/{basket_id}/plans/broker-preview', 'PAPER-only native broker what-if for the exact owned saved draft and CAS. Reports original margin/commission and warnings; never reserves funds, grants entry or submits an executable order. Does not certify interim assignment funding or live quotes.'),
    tool('prepare_plan', 'POST', '/baskets/{basket_id}/plans/preparation', 'Optional legacy draft path, not required by save_plan: review fixed economics, current account evidence, funding, calendar and routing for conditional preparation. Retains reference clocks. Quotes, Greeks, triggers and execution protections remain pending until entry. Never places orders.'),
    tool('confirm_plan', 'POST', '/baskets/{basket_id}/plans/confirm', 'Optional legacy draft path, not required by save_plan: freeze a reviewed plan after explicit approval of its exact account, legs, quantities, price, fees, risk and schedule. Requires current review hash and CAS.'),
    tool('start', 'POST', '/baskets/{basket_id}/start', 'Financial action: start one round of the exact confirmed plan only under explicit user trading authorization. All existing Risk, funding, quote, Guardian and broker checks apply.'),
    tool('daily_first', 'POST', '/baskets/{basket_id}/grants/daily-first', 'Financial action: authorize daily-first entries for the exact confirmed plan. Requires explicit user authorization; never inferred from research or preflight.'),
    tool('stop_entries', 'POST', '/baskets/{basket_id}/stop', 'Stop future basket entries through the existing grant/CAS command; existing position exits remain independent.'),
    tool('grant', 'GET', '/grants/{grant_id}', 'Read the owned daily grant and whether it is available, consumed, expired or revoked.'),
    tool('rounds', 'GET', '/rounds', 'List owned execution round summaries with pagination.'),
    tool('round', 'GET', '/rounds/{round_id}', 'Read authoritative retained round state and native receipt references; submission is not a fill.'),
    tool('execution', 'GET', '/rounds/{round_id}/execution', 'Read scoped native orders, fills, fee and ownership evidence with pagination.'),
    tool('order_identity', 'GET', '/rounds/{round_id}/execution/groups/{group_id}/identity', 'Read the exact owned original order group client reference and verified native broker order links, including after reconnect. Retained evidence only; no order submission or recovery mutation.'),
    tool('retire_unsent', 'POST', '/rounds/{round_id}/retire-unsent', 'Administrator-only recovery of an expired PAPER opening proven never sent by Orders native-attempt ledger, linkage, status and fill checks. Releases only that unused claim and retains local NOT_SENT evidence. Rejects any native attempt; never fabricates broker cancellation or fills. Requires explicit repair authorization and exact current same-account context/CAS.'),
    tool('reconciliation', 'GET', '/rounds/{round_id}/reconciliation', 'Read round reconciliation gaps; unknown stays unknown.'),
    tool('lifecycle', 'GET', '/rounds/{round_id}/lifecycle', 'Read native exercise, assignment and expiry evidence with pagination; absent events are not fabricated.'),
    tool('review_lifecycle', 'GET', '/rounds/{round_id}/lifecycle-review', 'Read an exact native lifecycle event and its ownership/allocation review.'),
    tool('allocate_lifecycle', 'POST', '/rounds/{round_id}/lifecycle-review/allocate', 'Allocate the explicitly reviewed native lifecycle event using the existing evidence/CAS checks.'),
    tool('delivery_lots', 'GET', '/rounds/{round_id}/delivery-lots', 'Read actual attributed stock delivery lots and remaining quantities.'),
    tool('delivery_close', 'POST', '/rounds/{round_id}/delivery-close', 'Financial action: close the exact owned delivery quantity through Risk/Orders; requires user authorization.'),
    tool('overnight_review', 'POST', '/rounds/{round_id}/overnight-review', 'Request the existing independent overnight carry review; does not authorize carry.'),
    tool('carry', 'POST', '/rounds/{round_id}/carry', 'Authorize the exact reviewed overnight carry under current CAS; requires explicit user authorization.'),
    tool('writer', 'GET', '/rounds/{round_id}/writer', 'Read current round writer/lease evidence without acquiring a lease.'),
    tool('pending_fees', 'GET', '/baskets/{basket_id}/fees/pending', 'Read unallocated native fee evidence with pagination.'),
    tool('allocate_fee', 'POST', '/baskets/{basket_id}/fees/allocate', 'Allocate an explicitly reviewed native fee using the original evidence and idempotency contract.'),
    tool('control_context', 'GET', '/rounds/{round_id}/control-context', 'Read exact current context/CAS needed by a round control.'),
    tool('recover_connection', 'POST', '/rounds/{round_id}/recover-connection', 'Restore reads, cancellations and reductions of an owned prepared Alpaca or IBKR PAPER round through the current same-account connection with exact context/CAS, including an unfilled order retained across reconnect. Preserves original plans, fills and financial scope. Requires explicit repair authorization; never permits old-scope opening or changes the current connection generation.'),
    tool('cancel', 'POST', '/rounds/{round_id}/cancel', 'Financial action: cancel the specified round opening order using current context/CAS. Requires user authorization.'),
    tool('close', 'POST', '/rounds/{round_id}/close', 'Financial action: request the existing independently guarded owned-position close. Requires user authorization.'),
    tool('reprice', 'POST', '/rounds/{round_id}/reprice', 'Financial action: change the exact opening limit through existing cancel/replace controls and risk bounds. Requires user authorization.'),
    tool('tighten', 'POST', '/rounds/{round_id}/tighten', 'Change protection using the existing only-tighten control/CAS contract. Requires user authorization.'),
    tool('emergency_close', 'POST', '/rounds/{round_id}/emergency-close', 'Financial action: request the existing owned-position emergency close; never bypasses ownership or writer fencing. Requires user authorization.'),
    tool('control', 'GET', '/controls/{control_id}', 'Read durable control outcome; recover a submission with unknown transport outcome before another mutation.'),
    tool('health', 'GET', '/operations/health', 'Read current Local workers and retained queue state; configured dependencies do not prove connectivity.'),
    tool('performance', 'GET', '/performance', 'Read owned realized performance and fees with original environment and evidence provenance.'),
)
TOOL_BY_NAME = {item.name: item for item in TOOLS}


def mcp_write_required(payload):
    """Unknown calls fail closed; clients cannot self-declare read-only mode."""
    if not isinstance(payload, dict):
        return True
    if payload.get('method') in {'initialize', 'ping', 'tools/list', 'resources/list', 'resources/read', 'notifications/initialized'}:
        return False
    params = payload.get('params')
    name = params.get('name') if isinstance(params, dict) and payload.get('method') == 'tools/call' else None
    item = TOOL_BY_NAME.get(name) if isinstance(name, str) else None
    return item is None or item.method != 'GET'
