"""Synthetic model proofs only: no broker connection, order or certification."""
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal, localcontext

import pytest
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import (BrokerOptionBinding, OptionExecutionRequest, OptionLegIntent,
    NativeOptionCostObservation, OrderPreview, option_request_hash)
from algo_trader_broker_sdk.options_calendar import OptionCalendar, OptionCalendarSource, OptionTradingSession

from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarEvidence, OptionMarketCalendarQuery, calendar_deadlines
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.paper_entry_model import (validate_paper_model_scope, validate_paper_model_calendar,
    build_paper_entry_policy)
from ati_shared_sdk.common.options.entry_risk import OptionEntryPolicyEvidence, _financial_metrics

NOW = utc_datetime("2026-10-28T15:00:00Z")


def long_spec(golden, family="LONG_STRANGLE"):
    raw = deepcopy(golden["plan"]["spec"])
    target = raw["execution_target"]
    target.update(broker="IBKR", environment="PAPER", account_id="synthetic-paper", profile_id="synthetic-profile", expected_generation=52)
    topology = {"LONG_CALL": [("C", "723")], "LONG_PUT": [("P", "721")],
                "LONG_STRADDLE": [("C", "722"), ("P", "722")], "LONG_STRANGLE": [("P", "721"), ("C", "723")]}[family]
    raw["legs"] = [deepcopy(raw["legs"][0]) for _ in topology]
    raw["bindings"] = [deepcopy(raw["bindings"][0]) for _ in topology]
    for index, ((right, strike), leg, binding) in enumerate(zip(topology, raw["legs"], raw["bindings"])):
        contract = leg["contract"]
        contract.update(underlying="QQQ", expiry="2026-10-30", right=right, strike=strike)
        contract["contract_id"] = "opt_" + content_hash("CanonicalContract", contract)
        leg.update(leg_id="L" + str(index + 1), ratio=1)
        binding.update(leg_id=leg["leg_id"], contract_id=contract["contract_id"], broker="IBKR", environment="PAPER",
            profile_id=target["profile_id"], generation=target["expected_generation"], provider_contract_id=str(1001 + index),
            local_symbol="SYNTHETIC_" + str(index), exchange="SMART", qualified_at=utc_string(NOW - timedelta(seconds=1)), metadata_hash=digest(contract))
    raw["groups"] = 1
    raw["entry_policy"].update(trade_date="2026-10-28", valid_from="2026-10-28T14:00:00Z", entry_deadline="2026-10-28T19:30:00Z")
    raw["order_policy"].update(entry_signed_limit="0.91", max_adverse_slippage="0.02", max_attempts=3)
    raw["risk_policy"].update(max_loss_cash="500", max_bp_claim="90000", assignment_cash_bound="90000", max_contracts=2)
    raw["exit_policy"].update(initial_stop_value="0.45", take_profit_value="1.46", due_at="2026-10-28T19:45:00Z", overnight="DENY", rule=None)
    raw["confirmation"].update(confirmed_at=utc_string(NOW), quote_as_of=utc_string(NOW))
    return OptionExecutionSpec.model_validate(raw)


def calendar_for(spec, *, now=NOW):
    query = OptionMarketCalendarQuery(context=spec.execution_target, legs=spec.legs, bindings=spec.bindings, trade_date="2026-10-28")
    calendar = OptionCalendar(scope=market_scope(spec.execution_target), trade_date=query.trade_date, timezone="America/New_York",
        observed_at=utc_string(now - timedelta(seconds=1)), expires_at=utc_string(now + timedelta(minutes=5)), revision="synthetic",
        sources=(OptionCalendarSource("https://example.invalid/synthetic", utc_string(now - timedelta(seconds=1)),
            "2026-10-28T00:00:00Z", "2026-10-29T00:00:00Z", "synthetic"),),
        sessions=tuple(OptionTradingSession(leg.contract.contract_id, query.trade_date, True, "2026-10-28T13:30:00Z", "2026-10-28T20:00:00Z",
            "2026-10-28T20:00:00Z", "2026-10-28T20:00:00Z", None, ()) for leg in spec.legs))
    due, entry, reasons = calendar_deadlines(query, calendar, "IMPLEMENTED")
    raw = dict(query=query.model_dump(mode="json"), calendar=dataclass_to_payload(calendar), due_at=due, entry_deadline=entry,
        capability_status="IMPLEMENTED", expires_at=calendar.expires_at, reason_codes=reasons)
    return OptionMarketCalendarEvidence.model_validate(dict(**raw, evidence_hash=digest(raw)))


@pytest.mark.parametrize("family", ["LONG_CALL", "LONG_PUT", "LONG_STRADDLE", "LONG_STRANGLE"])
def test_exact_paid_long_structures_require_native_intraday_calendar(golden, family):
    spec = long_spec(golden, family)
    assert validate_paper_model_scope(spec, now=NOW) == spec
    calendar = calendar_for(spec)
    assert validate_paper_model_calendar(spec, calendar, now=NOW) == calendar


@pytest.mark.parametrize("change,code", [
    ("live", "PAPER_MODEL_SCOPE_UNSUPPORTED"), ("broker", "PAPER_MODEL_SCOPE_UNSUPPORTED"),
    ("short", "PAPER_MODEL_STRUCTURE_UNSUPPORTED"), ("expiry_today", "PAPER_MODEL_STRUCTURE_UNSUPPORTED"),
    ("overnight", "PAPER_MODEL_WINDOW_UNSUPPORTED"), ("next_day_close", "PAPER_MODEL_WINDOW_UNSUPPORTED"),
    ("model", "PAPER_MODEL_PRICING_UNSUPPORTED"), ("expired_day", "PAPER_MODEL_WINDOW_UNSUPPORTED"),
])
def test_scope_rejects_before_any_source_acquisition(golden, change, code):
    spec = long_spec(golden)
    if change == "live":
        spec = spec.model_copy(update=dict(execution_target=spec.execution_target.model_copy(update=dict(environment="LIVE")),
            bindings=[binding.model_copy(update=dict(environment="LIVE")) for binding in spec.bindings]))
    elif change == "broker":
        spec = spec.model_copy(update=dict(execution_target=spec.execution_target.model_copy(update=dict(broker="ALPACA")),
            bindings=[binding.model_copy(update=dict(broker="ALPACA")) for binding in spec.bindings]))
    elif change == "short":
        # A valid debit vertical, not an invalid naked DTO, remains unsupported.
        raw = deepcopy(golden["plan"]["spec"])
        raw["execution_target"] = spec.execution_target.model_dump(mode="json")
        raw["bindings"] = [dict(binding.model_dump(mode="json"), leg_id=leg["leg_id"], contract_id=leg["contract"]["contract_id"], metadata_hash=digest(leg["contract"])) for binding, leg in zip(spec.bindings, raw["legs"])]
        raw["entry_policy"] = spec.entry_policy.model_dump(mode="json")
        raw["exit_policy"] = spec.exit_policy.model_dump(mode="json")
        raw["confirmation"] = spec.confirmation.model_dump(mode="json")
        spec = OptionExecutionSpec.model_validate(raw)
    elif change == "expiry_today":
        raw = spec.model_dump(mode="json")
        for leg, binding in zip(raw["legs"], raw["bindings"]):
            leg["contract"]["expiry"] = "2026-10-28"
            leg["contract"]["contract_id"] = "opt_" + content_hash("CanonicalContract", leg["contract"])
            binding["contract_id"] = leg["contract"]["contract_id"]
            binding["metadata_hash"] = digest(leg["contract"])
        spec = OptionExecutionSpec.model_validate(raw)
    elif change == "overnight":
        spec = spec.model_copy(update=dict(exit_policy=spec.exit_policy.model_copy(update=dict(overnight="REVIEW_DAILY"))))
    elif change == "next_day_close":
        spec = spec.model_copy(update=dict(exit_policy=spec.exit_policy.model_copy(update=dict(due_at="2026-10-29T19:45:00Z"))))
    elif change == "model":
        spec = spec.model_copy(update=dict(algorithm_versions=spec.algorithm_versions.model_copy(update=dict(entry="option-entry-model-1.0.0"))))
    with pytest.raises((OptionDomainError, ValueError), match=code):
        validate_paper_model_scope(spec, now=NOW + timedelta(days=1) if change == "expired_day" else NOW)


def test_calendar_rejects_due_at_native_cutoff_and_expired_source(golden):
    spec = long_spec(golden)
    calendar = calendar_for(spec)
    changed = spec.model_copy(update=dict(exit_policy=spec.exit_policy.model_copy(update=dict(due_at="2026-10-28T20:00:00Z"))))
    with pytest.raises(OptionDomainError, match="PAPER_MODEL_CALENDAR_INVALID"):
        validate_paper_model_calendar(changed, calendar, now=NOW)
    with pytest.raises(OptionDomainError, match="PAPER_MODEL_CALENDAR_INVALID"):
        validate_paper_model_calendar(spec, calendar, now=NOW + timedelta(minutes=6))


def native_pair(spec, *, now=NOW, opening_margin="95", maximum="1.3", closing_maximum="1.5", currency="USD", basis="legacy"):
    scope = market_scope(spec.execution_target)
    with localcontext() as context:
        context.prec = 160
        opening_limit = str(Decimal(spec.order_policy.entry_signed_limit) + Decimal(spec.order_policy.max_adverse_slippage))
    bindings = [BrokerOptionBinding("ibkr_paper", "synthetic-adapter", "paper", scope.account, binding.contract_id,
        binding.provider_contract_id, binding.local_symbol, binding.exchange, binding.qualified_at, binding.metadata_hash) for binding in spec.bindings]
    opening = OptionExecutionRequest(**dataclass_to_payload(scope), command_id="synthetic-open", client_order_id="synthetic-open",
        plan_hash=content_hash("OptionExecutionSpec", spec.model_dump(mode="json")),
        authorization_ref="BROKER_PREVIEW_NO_EXECUTION_AUTHORITY", quote_snapshot_ref="NO_EXECUTABLE_QUOTE_ASSERTED",
        valid_until=utc_string(now + timedelta(seconds=30)), capability_revision="synthetic", groups=spec.groups,
        order_type="LMT", signed_limit=opening_limit,
        tif="DAY", max_slippage="0", legs=tuple(OptionLegIntent(leg.leg_id, binding, "BUY", "OPEN", 1) for leg, binding in zip(spec.legs, bindings)))
    from dataclasses import replace
    closing = replace(opening, command_id="synthetic-close", client_order_id="synthetic-close", signed_limit="-" + spec.exit_policy.initial_stop_value,
        legs=tuple(replace(leg, side="SELL", position_effect="CLOSE") for leg in opening.legs))
    def preview(request, maximum, margin):
        fields = dict(commission="1", minCommission="0.8", maxCommission=maximum, commissionCurrency=currency)
        if basis == "new":
            fields = dict(commissionAndFees="1", minCommissionAndFees="0.8", maxCommissionAndFees=maximum, commissionAndFeesCurrency=currency)
        observation = NativeOptionCostObservation.from_native(scope=scope, request_hash=option_request_hash(request),
            observed_at=utc_string(now), api_version="178", native_fields=fields)
        return OrderPreview("BROKER_WHAT_IF", margin, observation.estimate_cash, "USD", (), utc_string(now), observation)
    return opening, preview(opening, maximum, opening_margin), closing, preview(closing, closing_maximum, None)


def policy_for(spec, **kwargs):
    return build_paper_entry_policy(spec, *native_pair(spec, **kwargs), calendar_for(spec), now=NOW)


@pytest.mark.parametrize("family", ["LONG_CALL", "LONG_PUT", "LONG_STRADDLE", "LONG_STRANGLE"])
@pytest.mark.parametrize("margin", [None, "0", "95", "200"])
def test_exact_native_maxima_build_explicit_paper_reserve_not_certificate(golden, family, margin):
    spec = long_spec(golden, family)
    policy = policy_for(spec, opening_margin=margin)
    assert policy.method == "PAPER_MODEL_ESTIMATE" and policy.certification is None
    assert policy.assignment_cash_requirement == "0"
    assert policy.required_cash_bound == "101.4"  # (0.91+0.02)*100 + (1.3+1.5)*3
    assert policy.incremental_risk_cash_bound == "101.4"
    assert policy.required_buying_power_bound == ("200" if margin == "200" else "101.4")
    assert policy.opening_fee_cash == "1.3" and policy.closing_fee_cash == "4.5"
    assert policy.paper_model.opening_preview["required_buying_power_cash"] == margin
    assert policy.paper_model.funding_basis == "FULLY_PAID_LONG_PREMIUM"
    assert policy.paper_model.coverage == "PAPER_RESERVE_MODEL_NOT_FUTURE_FEE_GUARANTEE"
    assert policy.source_ref == "paper-model-" + digest(policy.paper_model.model_dump(mode="json"))
    assert policy.expires_at == "2026-10-28T15:00:30Z"
    assert OptionEntryPolicyEvidence.model_validate(policy.model_dump(mode="json")) == policy


@pytest.mark.parametrize("kwargs", [dict(maximum=None), dict(maximum="1.7976931348623157e308"), dict(maximum="-1"),
    dict(closing_maximum=None), dict(currency="EUR"), dict(maximum="0.5")])
def test_point_estimate_unknown_sentinel_non_usd_and_inconsistent_maxima_never_admit(golden, kwargs):
    spec = long_spec(golden)
    with pytest.raises(OptionDomainError, match="PAPER_MODEL_NATIVE_FEE_MAX_UNAVAILABLE"):
        policy_for(spec, **kwargs)


def test_new_native_fee_field_family_and_all_attempt_economics(golden):
    from types import SimpleNamespace as N
    spec = long_spec(golden)
    policy = policy_for(spec, basis="new")
    assert policy.paper_model.opening_preview["native_costs"]["field_basis"] == "IB_COMMISSION_AND_FEES_FIELDS"
    account = N(observation=N(option_buying_power="90000", cash_available="90000"))
    metrics = _financial_metrics(spec, policy, Decimal("0.91"), None, account)
    assert metrics["total_fee_bound_cash"] == "8.4"
    assert metrics["incremental_max_loss_cash"] == "101.4"
    assert metrics["required_cash"] == "101.4"
    terms = N(opening_attempts=2, prior_fee_bound_cash="8.4")
    assert _financial_metrics(spec, policy, Decimal("0.93"), terms, account)["total_fee_bound_cash"] == "8.4"


@pytest.mark.parametrize("field,value", [("certification", "PAPER_CERTIFIED"), ("method", "BROKER_WHAT_IF"),
    ("required_cash_bound", "0"), ("assignment_cash_requirement", "1"), ("opening_fee_cash", "0"),
    ("source_ref", "forged"), ("expires_at", "2026-10-28T16:00:00Z")])
def test_model_policy_cannot_change_calculations_scope_or_certification(golden, field, value):
    raw = policy_for(long_spec(golden)).model_dump(mode="json")
    raw[field] = value
    with pytest.raises((OptionDomainError, ValueError), match="PAPER_MODEL_EVIDENCE_INVALID"):
        OptionEntryPolicyEvidence.model_validate(raw)


@pytest.mark.parametrize("change", ["request_price", "closing_direction", "context", "raw_fee", "raw_hash"])
def test_model_provenance_rejects_changed_orders_and_native_facts(golden, change):
    raw = policy_for(long_spec(golden)).model_dump(mode="json")
    proof = raw["paper_model"]
    if change == "request_price":
        proof["opening_request"]["signed_limit"] = "0.94"
    elif change == "closing_direction":
        proof["closing_request"]["legs"][0]["side"] = "BUY"
    elif change == "context":
        proof["opening_request"]["expected_generation"] += 1
    elif change == "raw_fee":
        proof["opening_preview"]["native_costs"]["max_cash"] = "0"
    else:
        proof["opening_preview"]["native_costs"]["native_evidence_sha256"] = "0" * 64
    with pytest.raises((OptionDomainError, ValueError)):
        OptionEntryPolicyEvidence.model_validate(raw)


def test_model_expiration_is_not_extended_and_legacy_policy_wire_is_unchanged(golden):
    spec = long_spec(golden)
    native = native_pair(spec)
    with pytest.raises(OptionDomainError, match="PAPER_MODEL_EVIDENCE_EXPIRED"):
        build_paper_entry_policy(spec, *native, calendar_for(spec), now=NOW + timedelta(seconds=30))
    raw = policy_for(spec).model_dump(mode="json")
    raw.pop("paper_model")
    raw["method"] = "CERTIFIED_CONSERVATIVE"
    assert OptionEntryPolicyEvidence.model_validate(raw).model_dump(mode="json") == raw


def test_last_observation_sets_as_of_but_oldest_source_bounds_expiry(golden):
    from dataclasses import replace
    spec = long_spec(golden)
    opening, preview, closing, closing_preview = native_pair(spec)
    later = NOW + timedelta(seconds=10)
    closing_cost = NativeOptionCostObservation.from_native(scope=market_scope(spec.execution_target),
        request_hash=option_request_hash(closing), observed_at=utc_string(later), api_version="178",
        native_fields=dict(commission="1", minCommission="0.8", maxCommission="1.5", commissionCurrency="USD"))
    closing_preview = replace(closing_preview, observed_at=utc_string(later), native_costs=closing_cost)
    with pytest.raises(OptionDomainError, match="PAPER_MODEL_EVIDENCE_EXPIRED"):
        build_paper_entry_policy(spec, opening, preview, closing, closing_preview, calendar_for(spec), now=NOW)
    policy = build_paper_entry_policy(spec, opening, preview, closing, closing_preview, calendar_for(spec), now=later)
    assert policy.as_of == utc_string(later)
    assert policy.expires_at == utc_string(NOW + timedelta(seconds=30))


def test_multi_intent_profit_gate_is_outside_single_close_reserve(golden):
    from ati_shared_sdk.common.options.models import OptionProfitGate
    spec = long_spec(golden)
    spec = spec.model_copy(update=dict(exit_policy=spec.exit_policy.model_copy(update=dict(profit_gate=OptionProfitGate(
        activation_profit_cash_per_group="20", retained_profit_cash_per_group="0", closing_fee_bound_cash_per_group="2",
        exit_slippage_bound_cash_per_group="0")))))
    with pytest.raises((OptionDomainError, ValueError), match="PAPER_MODEL_PRICING_UNSUPPORTED"):
        validate_paper_model_scope(spec, now=NOW)


@pytest.mark.parametrize("ambient_precision", [7, 28])
def test_price_ceiling_closing_sign_and_funding_are_exact_beyond_ambient_precision(golden, ambient_precision):
    raw = long_spec(golden).model_dump(mode="json")
    raw["order_policy"].update(entry_signed_limit="12345678901234567.123456789012",
        max_adverse_slippage="0.000000000001")
    raw["exit_policy"].update(initial_stop_value="12345678901234566.123456789012",
        take_profit_value="12345678901234568")
    spec = OptionExecutionSpec.model_validate(raw)
    with localcontext() as context:
        context.prec = ambient_precision
        policy = policy_for(spec, opening_margin=None)
        assert OptionEntryPolicyEvidence.model_validate(policy.model_dump(mode="json")) == policy
    assert policy.paper_model.opening_request["signed_limit"] == "12345678901234567.123456789013"
    assert policy.paper_model.closing_request["signed_limit"] == "-12345678901234566.123456789012"
    assert policy.required_cash_bound == "1234567890123456720.7456789013"
    assert policy.required_buying_power_bound == policy.incremental_risk_cash_bound == policy.required_cash_bound
