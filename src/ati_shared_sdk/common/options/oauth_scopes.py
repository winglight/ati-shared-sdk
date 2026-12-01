"""Explicit Local MCP delegation policy, independent from native permissions.

Unknown tools fail closed, including newly added GETs. Conservative scopes are
intentional where a command can update active plans or establish Risk state.
"""

PREFIX = "local-options:"
SCOPES = tuple(PREFIX + name for name in ("connect", "read", "prepare", "trade", "account-admin"))
DEFAULT_SCOPES = SCOPES[:2]

_READ = """chain strategy_templates terminal_preferences direct_orders direct_order direct_history direct_controls algorithm_providers gex_price_result funnel execution_issues context capabilities account_snapshot limits account_readiness
cloud_selections imports import import_reference import_history baskets basket preflight workspace
market_history templates algorithm_options installed_templates template plan_defaults proposal grant
rounds round execution order_identity reconciliation lifecycle review_lifecycle delivery_lots writer
pending_fees control_context control health performance""".split()
_PREPARE = """trade_idea strategy_scan strategy_advice valuation selection_prices selection_history direct_preview gex_price_advice record_issue_retest save_funnel_scope submit_funnel_analysis import_selection receive_import
review_import accept_import recommend_algorithm summarize_funnel estimate propose model_propose
broker_preview prepare_plan apply_template save_preferences save_draft""".split()
_TRADE = """save_terminal_preferences submit_direct_order direct_control direct_cancel archive_expired archive_basket revise_prices save_plan
confirm_plan start daily_first stop_entries allocate_lifecycle delivery_close overnight_review carry
allocate_fee recover_connection cancel close reprice tighten emergency_close""".split()
_ADMIN = "sync_journal activate_account update_limits install_template".split()
_BOTH = "review_plan adopt_proposal retire_unsent".split()
TOOL_SCOPES = {
    "local_options_" + name: frozenset({PREFIX + scope})
    for scope, names in (
        ("read", _READ),
        ("prepare", _PREPARE),
        ("trade", _TRADE),
        ("account-admin", _ADMIN),
    )
    for name in names
}
TOOL_SCOPES.update(
    {
        "local_options_" + name: frozenset({PREFIX + "trade", PREFIX + "account-admin"})
        for name in _BOTH
    }
)


def required_scopes(payload: object) -> frozenset[str] | None:
    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        return None
    method = payload.get("method")
    if not isinstance(method, str):
        return None
    if method in {
        "initialize",
        "ping",
        "tools/list",
        "resources/list",
        "resources/read",
        "notifications/initialized",
    }:
        return frozenset({PREFIX + "connect"})
    params = payload.get("params")
    if (
        method != "tools/call"
        or not isinstance(params, dict)
        or not isinstance(params.get("name"), str)
    ):
        return None
    if type(payload.get("id")) not in (str, int):
        return None  # mutation notifications never dispatch
    scopes = TOOL_SCOPES.get(params["name"])
    return scopes | {PREFIX + "connect"} if scopes is not None else None

