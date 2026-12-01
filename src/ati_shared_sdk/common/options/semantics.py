"""Cross-field invariants beyond the closed V9.2 JSON schemas.

These validators establish meaning, not current entitlement, quotes, approval,
calendar availability, account admission, or authority to dispatch an order.
"""

from __future__ import annotations

from datetime import date, timedelta
from functools import reduce
from math import gcd
import re
from zoneinfo import ZoneInfo

from .canonical import decimal_value as D, digest, exact_sum, utc_datetime
from .contract import content_hash
from .errors import OptionDomainError, require
from .selection_expiry import selection_expiry_at

P0_STRUCTURES = frozenset({"LONG_CALL", "LONG_PUT", "CALL_DEBIT_VERTICAL", "PUT_DEBIT_VERTICAL",
                           "CALL_CREDIT_VERTICAL", "PUT_CREDIT_VERTICAL"})

_LEG_PATTERNS = {
    "LONG_CALL": (["C"], [1]), "LONG_PUT": (["P"], [1]),
    # This topology is only executable with the full-cash entry floor and
    # retained account collateral; it never grants permission to sell naked.
    "CASH_SECURED_PUT": (["P"], [-1]),
    "CALL_DEBIT_VERTICAL": (["C", "C"], [1, -1]),
    "CALL_CREDIT_VERTICAL": (["C", "C"], [-1, 1]),
    "PUT_DEBIT_VERTICAL": (["P", "P"], [-1, 1]),
    "PUT_CREDIT_VERTICAL": (["P", "P"], [1, -1]),
    "CALL_BUTTERFLY": (["C", "C", "C"], [1, -2, 1]),
    "IRON_CONDOR": (["P", "P", "C", "C"], [1, -1, -1, 1]),
    # Same-strike call sorts before put.
    "IRON_BUTTERFLY": (["P", "C", "P", "C"], [1, -1, -1, 1]),
    "LONG_STRADDLE": (["C", "P"], [1, 1]),
    "LONG_STRANGLE": (["P", "C"], [1, 1]),
}
SUPPORTED_STRUCTURES = frozenset(_LEG_PATTERNS)


def execution_status_available(status: str, target) -> bool:
    """Software availability is independent of historical certification labels.

    This is software availability only. Real account identity, quotes, risk
    limits and the broker's formal order response remain authoritative.
    """
    return status in {"IMPLEMENTED", "FIXTURE_VERIFIED", "PAPER_CERTIFIED", "LIVE_CERTIFIED"}


def execution_structure_limits(family: str) -> tuple[int, int]:
    """Exact leg/ratio bounds for a declared, fixed economic topology."""
    require(family in SUPPORTED_STRUCTURES, "UNSUPPORTED_STRUCTURE", "Unknown structure.")
    rights, ratios = _LEG_PATTERNS[family]
    return len(rights), max(abs(value) for value in ratios)


def unique(values, path: str):
    require(len(values) == len(set(values)), "SPEC_INVALID", "Values must be unique.", path)


def validate_legs(legs: list[dict], family: str | None = None) -> None:
    unique([leg["leg_id"] for leg in legs], "/legs/leg_id")
    unique([leg["contract"]["contract_id"] for leg in legs], "/legs/contract/contract_id")
    require(reduce(gcd, (abs(leg["ratio"]) for leg in legs)) == 1,
            "RATIO_NOT_NORMALIZED", "Economic ratios must have GCD 1.", "/legs")
    for field in ("underlying", "expiry", "currency", "multiplier", "deliverable_id", "exercise_style", "settlement"):
        require(len({leg["contract"][field] for leg in legs}) == 1,
                "CONTRACT_MISMATCH", f"Legs must share {field}.", "/legs")
    if family is None:
        return
    legs = sorted(legs, key=lambda leg: (D(leg["contract"]["strike"]), leg["contract"]["right"]))
    rights = [leg["contract"]["right"] for leg in legs]
    ratios = [leg["ratio"] for leg in legs]
    strikes = [D(leg["contract"]["strike"]) for leg in legs]
    require(family in SUPPORTED_STRUCTURES, "UNSUPPORTED_STRUCTURE", "Unknown structure.", "/structure")
    require((rights, ratios) == _LEG_PATTERNS[family], "UNSUPPORTED_STRUCTURE",
            "Leg topology differs from the declared structure.", "/legs")
    if family == "LONG_STRADDLE":
        valid_strikes = strikes[0] == strikes[1]
    elif family == "IRON_BUTTERFLY":
        valid_strikes = strikes[0] < strikes[1] == strikes[2] < strikes[3]
    else:
        valid_strikes = all(left < right for left, right in zip(strikes, strikes[1:]))
    if family == "CALL_BUTTERFLY":
        valid_strikes &= exact_sum([strikes[0], strikes[2], -strikes[1], -strikes[1]]) == 0
    require(valid_strikes, "UNSUPPORTED_STRUCTURE", "Invalid strike topology.", "/legs")


def validate_bindings(legs: list[dict], bindings: list[dict], target: dict) -> None:
    unique([binding["leg_id"] for binding in bindings], "/bindings/leg_id")
    unique([binding["provider_contract_id"] for binding in bindings], "/bindings/provider_contract_id")
    require({leg["leg_id"] for leg in legs} == {b["leg_id"] for b in bindings},
            "CONTRACT_MISMATCH", "Each economic leg needs exactly one binding.", "/bindings")
    by_id = {leg["leg_id"]: leg for leg in legs}
    for binding in bindings:
        leg = by_id[binding["leg_id"]]
        contract_id = leg["contract"]["contract_id"] if "contract" in leg else leg["contract_id"]
        require(binding["contract_id"] == contract_id, "CONTRACT_MISMATCH", "Binding changes economic identity.", "/bindings")
        for field in ("broker", "environment", "profile_id"):
            require(binding[field] == target[field], "EXECUTION_TARGET_CHANGED", "Binding scope differs from execution target.", "/bindings")
        require(binding["generation"] == target["expected_generation"], "GENERATION_MISMATCH", "Binding generation differs.", "/bindings")
        if "contract" in leg:
            require(binding["metadata_hash"] == digest(leg["contract"]), "CONTRACT_MISMATCH", "Binding metadata hash differs.", "/bindings")


def structure_family(legs: list[dict]) -> str:
    """Recognize topology, independently of broker/account certification."""
    validate_legs(legs)
    for family in sorted(SUPPORTED_STRUCTURES):
        try:
            validate_legs(legs, family)
            return family
        except OptionDomainError:
            continue
    raise OptionDomainError("UNSUPPORTED_STRUCTURE", "Uncovered calls and unrecognized option structures are forbidden.", "/legs")


def validate_command_for_spec(command: dict, spec: dict) -> None:
    """Validate an already wire-validated command against its frozen plan."""
    group = command["order_group"]
    require(group["execution_target"] == spec["execution_target"], "EXECUTION_TARGET_CHANGED", "Command target differs.")
    require(group["basket_id"] == spec["basket_id"], "CONTRACT_MISMATCH", "Command basket differs.")
    require(group["plan_hash"] == content_hash("OptionExecutionSpec", spec), "CONTENT_HASH_CONFLICT", "Command plan hash differs.")
    by_id = {leg["leg_id"]: leg for leg in spec["legs"]}
    if group["action"] != "REDUCE_RESIDUAL":
        require({leg["leg_id"] for leg in group["legs"]} == set(by_id), "CONTRACT_MISMATCH", "Whole-group command changes legs.")
    require(group["groups"] <= spec["groups"], "QUANTITY_EXCEEDED", "Command exceeds confirmed groups.")
    for leg in group["legs"]:
        economic = by_id.get(leg["leg_id"])
        require(economic is not None, "CONTRACT_MISMATCH", "Unknown leg.")
        require(leg["contract_id"] == economic["contract"]["contract_id"], "CONTRACT_MISMATCH", "Changed contract.")
        if group["action"] != "REDUCE_RESIDUAL":
            require(leg["ratio_qty"] == abs(economic["ratio"]), "RATIO_MISMATCH", "Changed ratio.")
        buy = economic["ratio"] > 0 if group["action"] == "OPEN" else economic["ratio"] < 0
        require(leg["side"] == ("BUY" if buy else "SELL"), "ORDER_DIRECTION_INVALID", "Side would change exposure direction.")


def validate_semantics(name: str, p: dict) -> None:
    if name == "CanonicalContract":
        require(D(p["strike"]) > 0, "CONTRACT_METADATA_INCOMPLETE", "Strike must be positive.", "/strike")
        require(bool(re.fullmatch(r"[A-Z][A-Z0-9.]{0,9}", p["underlying"])), "UNSUPPORTED_UNDERLYING", "A normalized underlying symbol is required.", "/underlying")
        require((p["currency"], p["multiplier"], p["exercise_style"], p["settlement"], p["deliverable_id"]) ==
                ("USD", 100, "AMERICAN", "PHYSICAL", "STANDARD_100_SHARES"),
                "UNSUPPORTED_DELIVERABLE", "Only standard USD 100-share American physical contracts are supported.")
        require(p["contract_id"] == "opt_" + content_hash(name, p), "CONTRACT_MISMATCH", "Economic identity hash differs.", "/contract_id")
    elif name == "ContractBinding":
        require(D(p["min_tick"]) > 0, "CONTRACT_METADATA_INCOMPLETE", "Tick must be positive.", "/min_tick")
    elif name == "EconomicLeg":
        require(p["ratio"] != 0, "RATIO_NOT_NORMALIZED", "Ratio must be nonzero.", "/ratio")
    elif name == "OptionPremiumIncomePolicy":
        bounds = p['short_abs_delta']
        require(0 < D(bounds['min']) <= D(bounds['max']) < 1,
                'SPEC_INVALID', 'Short-leg absolute Delta must lie inside (0,1).')
        require(0 < D(p['take_profit_fraction']) < 1 and D(p['stop_loss_credit_multiple']) > 0
                and p['exit_dte'] < p['preferred_dte'],
                'SPEC_INVALID', 'Income exits require a fractional profit target and an earlier deadline.')
        ratio = p['min_credit_width_ratio']
        require(ratio is None or 0 < D(ratio) < 1, 'SPEC_INVALID', 'Credit/width must lie inside (0,1).')
        require(p['collateral_mode'] != 'FULL_CASH' or ratio is None,
                'SPEC_INVALID', 'A cash-secured put has no spread width.')
    elif name == "OptionSelectionSpec":
        f = p["contract_filters"]
        require(f["dte_calendar"]["min"] <= f["dte_calendar"]["max"], "SPEC_INVALID", "DTE range is reversed.", "/contract_filters/dte_calendar")
        if f["long_abs_delta"]:
            require(0 <= D(f["long_abs_delta"]["min"]) <= D(f["long_abs_delta"]["max"]) <= 1,
                    "SPEC_INVALID", "Absolute delta range must be in [0,1].", "/contract_filters/long_abs_delta")
        require(D(p["budget_policy"]["max_expiry_loss_usd_per_group"]) > 0, "SPEC_INVALID", "Budget must be positive.")
        unique(p["underlying_scope"], "/underlying_scope")
        unique([g["family"] for g in p["structure_generators"]], "/structure_generators")
        for generator in p["structure_generators"]:
            unique(generator["width_strike_steps"], "/structure_generators/width_strike_steps")
        families = {g['family'] for g in p['structure_generators']}
        income = p.get('premium_income_policy')
        if 'CASH_SECURED_PUT' in families:
            require(families == {'CASH_SECURED_PUT'} and income is not None
                    and income['collateral_mode'] == 'FULL_CASH'
                    and D(p['budget_policy'].get('max_cash_collateral_usd_per_group', '0')) > 0,
                    'CASH_COLLATERAL_REQUIRED', 'Cash-secured research needs an explicit full-cash budget.')
        if income:
            require(families <= {'CASH_SECURED_PUT', 'PUT_CREDIT_VERTICAL', 'CALL_CREDIT_VERTICAL'}
                    and (income['collateral_mode'] == 'FULL_CASH') == (families == {'CASH_SECURED_PUT'})
                    and f['dte_calendar']['min'] > income['exit_dte'],
                    'SPEC_INVALID', 'Income selection, collateral mode and exit horizon must be compatible.')
        unique(p["parameter_schema"]["editable"], "/parameter_schema/editable")
    elif name == "SelectionParameters":
        if p["dte_calendar"]:
            require(p["dte_calendar"]["min"] <= p["dte_calendar"]["max"], "SPEC_INVALID", "DTE range is reversed.")
        if p["max_expiry_loss_usd_per_group"] is not None:
            require(D(p["max_expiry_loss_usd_per_group"]) > 0, "SPEC_INVALID", "Budget must be positive.")
        if p.get('max_cash_collateral_usd_per_group') is not None:
            require(D(p['max_cash_collateral_usd_per_group']) > 0, 'SPEC_INVALID', 'Cash collateral budget must be positive.')
    elif name == "OptionView":
        if p["direction"] == "RANGE":
            require(p["target_low"] is not None and p["target_high"] is not None and
                    D(p["target_low"]) < D(p["target_high"]), "SPEC_INVALID", "Range view needs ordered price bounds.")
    elif name in ("OptionStrategyVersion", "OptionSelection", "PlanVersion", "LegacyPlanVersion", "OptionExecutionSample", "OptionExecutionSampleV2", "ImportReceipt"):
        require(p["content_hash"] == content_hash(name, p), "CONTENT_HASH_CONFLICT", "Content hash differs from canonical definition.", "/content_hash")
        if name == "OptionSelection":
            validate_legs(p["legs"], p["structure"])
            if p['structure'] == 'CASH_SECURED_PUT':
                require((p.get('premium_income_policy') or {}).get('collateral_mode') == 'FULL_CASH',
                        'CASH_COLLATERAL_REQUIRED', 'A short-put selection must retain its full-cash policy.')
            require(p["underlying"] == p["legs"][0]["contract"]["underlying"], "CONTRACT_MISMATCH", "Selection underlying differs.")
            if p["view"]:
                require(p["target_at"] == p["view"]["target_at"], "SPEC_INVALID", "View and selection target must match.")
            if p["target_at"]:
                target_date = utc_datetime(p["target_at"]).astimezone(ZoneInfo("America/New_York")).date()
                require(target_date <= date.fromisoformat(p["legs"][0]["contract"]["expiry"]), "TARGET_AFTER_EXPIRY", "View target exceeds expiry.")
        elif name in {"PlanVersion", "LegacyPlanVersion"}:
            require(p["version"] == p["spec"]["plan_version"] and p["basket_id"] == p["spec"]["basket_id"], "SPEC_INVALID", "Plan wrapper and SPEC differ.")
        elif name in ("OptionExecutionSample", "OptionExecutionSampleV2"):
            if name == "OptionExecutionSample":
                require((p["status"] == "CLOSED") == (p["closed_at"] is not None), "SPEC_INVALID", "Closed status and time differ.")
            else:
                require((p["status"] == "CLOSED") == (p["closed_ny_date"] is not None)
                    and (p["closed_at"] is None or p["status"] == "CLOSED"),
                    "SPEC_INVALID", "A closed lifecycle sample retains its New York date and optional exact time.")
                if p["closed_at"]:
                    require(utc_datetime(p["closed_at"]).astimezone(ZoneInfo("America/New_York")).date().isoformat() == p["closed_ny_date"],
                        "SAMPLE_TIME_MISMATCH", "Exact close time and New York date differ.")
            if p["closed_at"]:
                require(utc_datetime(p["closed_at"]) >= utc_datetime(p["opened_at"]), "SPEC_INVALID", "Closed time precedes opening.")
            if p["fees_status"] == "FINAL" and p["status"] == "CLOSED":
                require(p["net_pnl"] is not None and D(p["net_pnl"]) == exact_sum([D(p["entry_cashflow"]), D(p["exit_cashflow"]), D(p["fees_cash"]).copy_negate()]),
                        "CASHFLOW_MISMATCH", "Net result differs from cash flows less fees.")
    elif name == "OptionValuationScenario":
        require(p["opinion_enabled"] or p["algorithm"] in {"quote", "current"}, 'OPINION_REQUIRED', 'Conditional pricing requires an explicit user opinion.')
        if p["opinion_enabled"]:
            require(p["target_at"] is not None and p["entry_at"] is not None
                    and utc_datetime(p["entry_at"]) <= utc_datetime(p["target_at"])
                    and min(D(p[key]) for key in ('entry_spot', 'stop_spot', 'target_spot')) > 0,
                    'SCENARIO_INVALID', 'Opinion requires positive prices and ordered fixed timestamps.')
            require(p['path'] != 'up' or D(p['target_spot']) >= D(p['entry_spot']), 'SCENARIO_INVALID', 'Up path conflicts with target.')
            require(p['path'] != 'down' or D(p['target_spot']) <= D(p['entry_spot']), 'SCENARIO_INVALID', 'Down path conflicts with target.')
        require(D('-15') <= D(p['iv_shift_points']) <= D('20'), 'SCENARIO_INVALID', 'IV shift must be between -15 and 20 points.')
    elif name == "OptionDailySchedule":
        start, end = date.fromisoformat(p["valid_from"]), date.fromisoformat(p["valid_to"])
        require(start <= end and (end - start).days <= 366 and p["entry_start"] < p["entry_end"],
                "SCHEDULE_INVALID", "Dates and the daily New York window must be ordered (at most one year).")
        require(any((start + timedelta(days=n)).weekday() < 5 for n in range((end-start).days+1)),
                "SCHEDULE_INVALID", "Validity must include a possible trading day; the broker calendar decides availability.")
        require(D(p["stress_spot_percent"]) > 0 and D(p["stress_budget_cash"]) > 0,
                "SCHEDULE_INVALID", "Overnight stress shock and budget must be positive.")
    elif name == "OptionExitRule":
        unique([leg["leg_id"] for leg in p["leg_prices"]], "/leg_prices/leg_id")
        require(all(min(D(leg[key]) for key in ("entry", "stop", "take_profit")) > 0 for leg in p["leg_prices"]),
                "LEG_PRICE_INVALID", "Every leg reference price must be positive.")
        require(p["mode"] != "trailSpot" or (p["underlying_direction"] is not None and p["underlying_stop"] is not None
                and D(p["underlying_stop"]) > 0), "UNDERLYING_DIRECTION_REQUIRED", "Underlying trailing needs an explicit direction and initial stop.")
        if p.get("trailing_profit_distance") is not None:
            distance = D(p["trailing_profit_distance"])
            require(p["mode"] in {"any", "trailLeg"} and not p["keep_take_profit"] and distance > 0
                    and all(distance < abs(D(leg["take_profit"]) - D(leg["entry"])) for leg in p["leg_prices"]),
                    "EXIT_RULE_INVALID", "Trailing profit needs a positive per-leg pullback smaller than the activation gain.")
    elif name == "OptionEntryPolicy":
        if p.get('closed_bar_trigger'):
            require(D(p['closed_bar_trigger']['level'])>0,'BREAKOUT_LEVEL_INVALID','The breakout level must be positive.')
        require(utc_datetime(p["valid_from"]) < utc_datetime(p["entry_deadline"]), "SPEC_INVALID", "Entry window is reversed.")
        require(p["daily_round_limit"] <= p["total_round_limit"], "SPEC_INVALID", "Daily limit exceeds total limit.")
        require(utc_datetime(p["valid_from"]).astimezone(ZoneInfo("America/New_York")).date().isoformat() == p["trade_date"],
                "TRADE_DATE_MISMATCH", "Entry date differs from New York trade date.")
    elif name == 'OptionProfitGate':
        require(all(D(p[key])>=0 for key in ('activation_profit_cash_per_group','retained_profit_cash_per_group','closing_fee_bound_cash_per_group','exit_slippage_bound_cash_per_group')) and D(p['activation_profit_cash_per_group'])>D(p['retained_profit_cash_per_group']),
            'PROFIT_GATE_INVALID','Profit activation must exceed the retained profit floor; all costs are nonnegative per-group USD.')
        require((p.get('stage_close_groups') is None)==(p.get('stage_profit_cash_per_group') is None),
            'PROFIT_STAGE_TERMS_REQUIRED','Stage quantity and profit threshold must be declared together.')
        if p.get('stage_close_groups') is not None:
            require(D(p['stage_profit_cash_per_group'])>=D(p['activation_profit_cash_per_group']),
                'PROFIT_STAGE_INVALID','Staged profit threshold cannot precede breakeven activation.')
    elif name == "OptionExitPolicy":
        if p.get('profit_gate'):
            require(not p['trailing_enabled'] and p.get('rule') is None,
                'PROFIT_GATE_POLICY_INVALID','Profit-gated breakeven uses the combination stop and cannot mix another trailing object.')
        if p["take_profit_value"] is not None:
            require(D(p["take_profit_value"]) > D(p["initial_stop_value"]), "SPEC_INVALID", "Take profit must exceed stop.")
        if p["trailing_enabled"]:
            require(p["trailing_activation_profit"] is not None and p["trailing_distance"] is not None and D(p["trailing_distance"]) > 0,
                    "SPEC_INVALID", "Trailing requires activation and positive distance.")
        if p.get("rule"):
            require(p["trailing_enabled"] == p["rule"]["mode"].startswith("trail"), "EXIT_RULE_INVALID", "Trailing flag differs from the selected exit rule.")
            require(not p["rule"]["keep_take_profit"] or p["take_profit_value"] is not None,
                    "EXIT_RULE_INVALID", "Keeping take profit requires a confirmed value.")
    elif name in {"OptionExecutionSpec", "OptionPlanSpec"}:
        from .plan_profiles import is_release_pin, profile_pin
        if p['exit_policy']['overnight'] == 'HOLD_TO_DEADLINE':
            from .schedule import ny_date
            trade_day = p['entry_policy']['trade_date']
            due = utc_datetime(p['exit_policy']['due_at'])
            require(p['entry_policy'].get('schedule') is None and trade_day is not None
                and trade_day < ny_date(due) <= min(leg['contract']['expiry'] for leg in p['legs'])
                and utc_datetime(p['entry_policy']['entry_deadline']) < due,
                'HOLDING_WINDOW_INVALID', 'A direct multi-day plan needs a later exit deadline within every contract lifetime.')
        profile = p.get('plan_profile')
        if profile:
            require(profile_pin(profile) in p['template_pins'],
                'PLAN_PROFILE_PIN_REQUIRED', 'A release plan must retain its exact immutable profile pin.')
        release_ids = {pin['template_id'].removeprefix('local-release:') for pin in p['template_pins'] if is_release_pin(pin)}
        require('T10' not in release_ids or profile=='T10', 'PLAN_PROFILE_PIN_REQUIRED', 'Session-recheck plans must keep the T10 entry gate.')
        require('T04' not in release_ids or profile=='T04', 'PLAN_PROFILE_PIN_REQUIRED', 'Breakout plans must keep their closed-bar gate.')
        if profile in {'T02','T08'}:
            require(D(p['order_policy']['max_adverse_slippage'])==0 and p['entry_policy']['trigger']=='IMMEDIATE_WHEN_ELIGIBLE',
                'PASSIVE_PRICE_POLICY_INVALID', 'Passive entry keeps its fixed limit and explicit waiting deadline.')
        if profile=='T04':
            require(p['entry_policy'].get('closed_bar_trigger') is not None,'CLOSED_BAR_TERMS_REQUIRED','T04 must retain its closed-bar confirmation terms.')
            rule=p['exit_policy'].get('rule')
            require(p['algorithm_versions']['entry']=='option-entry-model-1.0.0' and rule is not None
                and rule['mode']=='trailSpot' and rule['underlying_direction']==('UP' if p['entry_policy']['closed_bar_trigger']['direction']=='AT_OR_ABOVE' else 'DOWN'),
                'BREAKOUT_MODEL_PROTECTION_REQUIRED','T04 requires a certified model cap and direction-matched underlying distance protection.')
        if 'T06' in release_ids:
            require(profile=='T06' and p['algorithm_versions']['entry']=='option-entry-model-1.0.0',
                'STRESS_MODEL_POLICY_REQUIRED','T06 retains its frozen stress-model entry policy.')
        if 'T07' in release_ids:
            require(p['exit_policy']['trailing_enabled'], 'TRAILING_TERMS_REQUIRED', 'T07 must retain its trailing protection.')
        if 'T08' in release_ids:
            require(p['exit_policy'].get('profit_gate') is not None,'PROFIT_GATE_TERMS_REQUIRED','T08 requires its actual-fill profit gate.')
        if 'T09' in release_ids:
            exit_policy=p['exit_policy']
            require(not exit_policy['trailing_enabled'] and exit_policy.get('profit_gate') is None
                and (exit_policy.get('rule') or {}).get('mode') in {None,'net','any'},
                'EXIT_PROFILE_RULE_CONFLICT','T09 retains fixed SL/TP and deadline protection, not a different trailing or profit-gated policy.')
        gate=p['exit_policy'].get('profit_gate')
        if gate and gate.get('stage_close_groups') is not None:
            require(0<gate['stage_close_groups']<p['groups'],'PROFIT_STAGE_GROUPS_INVALID','A stage closes whole groups and must leave at least one group protected.')
        structure_family(p["legs"])
        if name == "OptionExecutionSpec":
            validate_bindings(p["legs"], p["bindings"], p["execution_target"])
        require(utc_datetime(p["entry_policy"]["entry_deadline"]) < utc_datetime(p["exit_policy"]["due_at"]), "SPEC_INVALID", "Entry deadline must precede exit deadline.")
        require(sum(abs(leg["ratio"]) for leg in p["legs"]) * p["groups"] <= p["risk_policy"]["max_contracts"], "QUANTITY_EXCEEDED", "Plan exceeds max contracts.")
        schedule = p["entry_policy"].get("schedule")
        if schedule:
            require(p["groups"] <= 20 and p["entry_policy"]["total_round_limit"] <= 50, "QUANTITY_EXCEEDED", "V9 supports at most 20 groups and 50 rounds.")
            require(schedule["valid_from"] == p["entry_policy"]["trade_date"]
                and schedule["valid_to"] <= min(leg["contract"]["expiry"] for leg in p["legs"]),
                "SCHEDULE_INVALID", "Validity must retain its first date and cannot exceed contract expiry.")
            due_day = utc_datetime(p["exit_policy"]["due_at"]).astimezone(ZoneInfo("America/New_York")).date().isoformat()
            require(schedule["valid_from"] <= due_day <= schedule["valid_to"], "SCHEDULE_INVALID", "Absolute holding deadline must be inside validity.")
        rule = p["exit_policy"].get("rule")
        if rule:
            require(rule['mode'] != 'trailSpot' or structure_family(p['legs']) in P0_STRUCTURES,
                    'UNDERLYING_DIRECTION_REQUIRED', 'Neutral structures cannot follow an assumed underlying direction.')
            references = {leg["leg_id"]: leg for leg in rule["leg_prices"]}
            require(set(references) == {leg["leg_id"] for leg in p["legs"]}, "LEG_PRICE_INVALID", "References must cover the exact fixed legs.")
            for leg in p["legs"]:
                ref = references[leg["leg_id"]]
                require((D(ref["stop"]) < D(ref["entry"]) < D(ref["take_profit"])) if leg["ratio"] > 0 else
                        (D(ref["take_profit"]) < D(ref["entry"]) < D(ref["stop"])),
                        "LEG_PRICE_INVALID", "Long references require SL < entry < TP; short references require TP < entry < SL.")
        if rule:
            prices = [D(p['exit_policy']['initial_stop_value']),D(p['order_policy']['entry_signed_limit'])]
            if p['exit_policy']['take_profit_value'] is not None: prices.append(D(p['exit_policy']['take_profit_value']))
            points = {D('0'), *(D(leg['contract']['strike']) for leg in p['legs'])}
            payoff = [sum(leg['ratio']*max(D('0'),spot-D(leg['contract']['strike']) if leg['contract']['right']=='C' else D(leg['contract']['strike'])-spot) for leg in p['legs']) for spot in points]
            tail = sum(leg['ratio'] for leg in p['legs'] if leg['contract']['right']=='C')
            require(all(a<b for a,b in zip(prices,prices[1:])) and (tail<0 or min(prices)>=min(payoff)) and (tail>0 or max(prices)<=max(payoff)),
                'LEG_PRICE_OUTSIDE_PAYOFF', 'Initial net SL, entry and TP must be ordered within the structure payoff bounds.')
        trigger = p["entry_policy"]["trigger"]
        price = D(p["order_policy"]["entry_signed_limit"])
        require(trigger != "NET_CREDIT_AT_OR_ABOVE" or price < 0, "SPEC_INVALID", "Credit trigger needs a negative signed limit.")
        require(trigger != "NET_DEBIT_AT_OR_BELOW" or price > 0, "SPEC_INVALID", "Debit trigger needs a positive signed limit.")
    elif name == "ExecutionLeg":
        require(p["position_intent"].startswith(p["side"] + "_"), "ORDER_DIRECTION_INVALID", "Side and position intent disagree.")
    elif name == "OrderGroup":
        unique([leg["leg_id"] for leg in p["legs"]], "/legs/leg_id")
        unique([leg["contract_id"] for leg in p["legs"]], "/legs/contract_id")
        opening = p["action"] == "OPEN"
        require(all(leg["position_intent"].endswith("_OPEN" if opening else "_CLOSE") for leg in p["legs"]),
                "ORDER_DIRECTION_INVALID", "Action and position intents disagree.")
        require(p["close_permit_id"] is None if opening else
                (p["reservation_id"] is None and p["close_permit_id"] is not None),
                "ORDER_AUTHORITY_INVALID", "Only a reduction can consume a close permit.")
    elif name == "OptionOrderGroupCommand":
        group = p["order_group"]
        require(group["status"] == "PENDING", "SPEC_INVALID", "Commands cannot supply an execution state.")
        validate_bindings(group["legs"], p["bindings"], group["execution_target"])
        require(p["payload_hash"] == content_hash(name, p), "CONTENT_HASH_CONFLICT", "Command hash differs.")
        allocations = p["closing_lot_allocations"]
        if group["action"] == "OPEN":
            require(not allocations, "ORDER_AUTHORITY_INVALID", "OPEN cannot consume closing lots.")
        else:
            unique([a["lot_id"] for a in allocations], "/closing_lot_allocations")
            actual = {}
            for allocation in allocations:
                key = allocation["leg_id"]
                actual[key] = actual.get(key, 0) + allocation["contracts"]
            require(actual == {leg["leg_id"]: group["groups"] * leg["ratio_qty"] for leg in group["legs"]},
                    "QUANTITY_EXCEEDED", "Close allocations must cover exactly the requested contracts.")
    elif name == "Reservation":
        require(D(p["remaining_bp_cash"]) <= D(p["held_bp_cash"]), "SPEC_INVALID", "Remaining claim exceeds held claim.")
        group, legacy = p["bound_order_group_id"], p["bound_legacy_order_id"]
        require(not (group and legacy), "ORDER_AUTHORITY_INVALID", "A claim cannot fund two order domains.")
        if p["status"] == "HELD":
            require(group is None and legacy is None, "ORDER_AUTHORITY_INVALID", "HELD claim is not yet bound.")
        if p["status"] in ("COMMITTED", "REFLECTED"):
            require((group is not None and legacy is None) if p["owner_domain"] == "OPTIONS" else
                    (legacy is not None and group is None), "ORDER_AUTHORITY_INVALID", "Claim must bind its owning domain.")
    elif name == "AccountOptionLimits":
        require(0 < D(p["max_bp_fraction"]) <= 1, "SPEC_INVALID", "BP fraction must be in (0,1].")
    elif name == "OptionDataSetManifest":
        require(utc_datetime(p["time_from"]) <= utc_datetime(p["time_to"]), "SPEC_INVALID", "Dataset time range is reversed.")
        unique(p["contract_ids"], "/contract_ids")
        unique(p["data_kinds"], "/data_kinds")
    elif name == "OptionExperimentSpec":
        protocol = p["protocol"]
        for field in ("seed", "training_cutoff", "test_from", "test_to"):
            require(p[field] == protocol["reproducibility"][field], "SPEC_INVALID", "Experiment reproducibility fields differ.", "/" + field)
        assumptions = protocol["execution_assumptions"]
        require(p["fill_model"] == assumptions["fill_model_version"] and p["slippage_per_share"] == assumptions["slippage_per_share"],
                "SPEC_INVALID", "Experiment execution assumptions differ.")
        basis = {"SNAPSHOT_SCENARIO": "SCENARIO", "FORWARD_SHADOW": "SHADOW", "HISTORICAL_REPLAY": "HISTORICAL_REPLAY"}[p["kind"]]
        require(protocol["metric_protocol"]["basis"] == basis, "SPEC_INVALID", "Experiment metric basis differs.")
        require((p["fill_model"] == "NONE_SCENARIO") == (p["kind"] == "SNAPSHOT_SCENARIO"), "SPEC_INVALID", "Scenario and fill model differ.")
        if p["kind"] == "HISTORICAL_REPLAY":
            require(protocol["data_policy"]["require_pit"] and "QUOTE" in protocol["data_policy"]["required_kinds"], "DATASET_NOT_PIT", "Historical replay requires PIT quote data.")
            require(all(p[field] for field in ("training_cutoff", "test_from", "test_to")), "SPEC_INVALID", "Historical replay needs explicit holdout dates.")
            require(utc_datetime(p["training_cutoff"]) < utc_datetime(p["test_from"]) < utc_datetime(p["test_to"]), "SPEC_INVALID", "Holdout must follow training.")
    elif name == "OptionExperimentProtocol":
        refs = p["variant_refs"]
        unique([variant["variant_id"] for variant in refs], "/variant_refs")
        require(len(refs) <= p["budget"]["max_variants"], "EXPERIMENT_BUDGET_EXCEEDED", "Variant count exceeds budget.")
        require(p["metric_protocol"]["top_k"] <= 20 and D(p["metric_protocol"]["min_case_coverage"]) <= 1,
                "SPEC_INVALID", "Invalid top-k or coverage fraction.")
        if p["comparison_axis"] == "EXECUTION_PROPOSAL":
            require(bool(p["input_scope"]["fixed_selection_ids"]) and len(refs) <= 12, "SPEC_INVALID", "Execution comparison requires fixed selections and at most 12 variants.")
            require(all(variant["execution_template_pin"] is not None and variant["strategy_id"] is None and variant["strategy_version"] is None for variant in refs),
                    "SPEC_INVALID", "Execution variants must use fixed legs, not selection strategies.")
    elif name == "SelectionBundlePayload":
        require(p["payload_hash"] == content_hash(name, p), "CONTENT_HASH_CONFLICT", "Bundle payload hash differs.")
        require(p["nbf"] < p["exp"] and p["iat"] <= p["exp"],
                "BUNDLE_EXPIRED", "Invalid bundle validity interval.")
        unique([selection["selection_id"] for selection in p["selections"]], "/selections")
        for selection in p["selections"]:
            require(p["exp"] <= selection_expiry_at(selection).timestamp(),
                    "BUNDLE_EXPIRED", "Bundle outlives its earliest option expiry.")
