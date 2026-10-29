from copy import deepcopy
from decimal import Decimal, localcontext
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from datetime import timedelta

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options import models
from ati_shared_sdk.common.options.canonical import (canonical_bytes, decimal_string, decimal_value,
                                                    strict_json_loads)
from ati_shared_sdk.common.options.contract import content_hash, validate_wire
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.semantics import validate_command_for_spec
from ati_shared_sdk.common.schemas.strategy_spec import StrategySpecDocument


def test_repeated_schema_validation_isolates_mutations_and_rejects_changed_input(golden):
    spec = golden['plan']['spec']
    expected = deepcopy(spec)
    first = validate_wire('OptionExecutionSpec', spec)
    first['legs'][0]['contract']['strike'] = '900'
    first['groups'] = 100
    assert validate_wire('OptionExecutionSpec', spec) == expected
    for field, value in [('groups', 2.0), ('groups', True), ('workflow_id', 'legacy')]:
        changed = {**spec, field: value}
        with pytest.raises(OptionDomainError): validate_wire('OptionExecutionSpec', changed)
    assert spec == expected


def test_cached_wire_does_not_cache_cross_field_semantics_or_authority(golden):
    # These are structurally legal bytes but have the wrong contract identity.
    # Priming structural validation must not make Pydantic accept the contract.
    contract = deepcopy(golden['plan']['spec']['legs'][0]['contract'])
    contract['strike'] = '901'
    validate_wire('CanonicalContract', contract)
    for _ in range(2):
        with pytest.raises(ValidationError): models.CanonicalContract.model_validate(contract)
    # A schema cache entry is scoped to its exact definition as well as bytes.
    with pytest.raises(OptionDomainError): validate_wire('ExecutionTarget', contract)


def test_fixed_open_limit_dispatch_does_not_expire_with_its_price_reference(golden):
    from ati_shared_sdk.common.options.option_dispatch import OptionDispatchApproval
    from ati_shared_sdk.common.options.canonical import utc_datetime, utc_string
    command = models.OptionOrderGroupCommand.model_validate(next(item for item in golden['order_commands'] if item['order_group']['action']=='OPEN'))
    spec = models.OptionExecutionSpec.model_validate(golden['plan']['spec'])
    expiry = utc_datetime(command.expires_at)
    now = expiry - timedelta(seconds=2)
    market = SimpleNamespace(snapshot_hash=command.quote_snapshot_hash,
        query=SimpleNamespace(context=command.order_group.execution_target), expires_at=utc_string(now-timedelta(seconds=1)))
    approval = OptionDispatchApproval.model_construct(command_hash=command.payload_hash, guardian_instance_id='guardian',
        spec=spec, market=market, checked_at=utc_string(now-timedelta(seconds=1)), valid_until=command.expires_at)
    approval.check(command,now)
    with pytest.raises(OptionDomainError, match='no longer current'):
        approval.check(command,expiry)


@pytest.mark.parametrize("key,name", [
    ("strategy", "OptionStrategyVersion"), ("selection", "OptionSelection"),
    ("manifest", "OptionDataSetManifest"), ("experiment", "OptionExperimentSpec"),
    ("plan", "LegacyPlanVersion"), ("sample", "OptionExecutionSample"),
    ("account_snapshot", "OptionAccountSnapshot"), ("account_limits", "AccountOptionLimits"),
    ("entry_grant", "EntryGrant"), ("reservation_at_prepare", "Reservation"),
    ("protection_at_prepare", "ProtectionSession"), ("protection_at_close", "ProtectionSession"),
    ("close_permit", "ClosePermit"), ("research_ack", "ResearchAck"),
    ("sample_details", "OptionExecutionSampleDetails"),
])
def test_golden_lifecycle_parses_production_models(golden, key, name):
    parsed = getattr(models, name).model_validate(golden[key])
    assert parsed.model_dump(mode="json", by_alias=True) == golden[key]
    if key == "plan":
        from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
        from ati_shared_sdk.common.options.model_entry import MODEL_ENTRY_VERSION
        spec=parsed.spec.model_dump(mode="json")
        wire=dict(context=spec["execution_target"],command_id="golden-entry",round_id="golden-round",
            order_group_id="golden-group",intent_id="golden-intent",spec=spec)
        assert OptionEntryRequest.model_validate(wire).model_dump(mode="json")==wire
        review = {**wire, "assessment_phase": "PLAN_REVIEW"}
        assert OptionEntryRequest.model_validate(review).assessment_phase == "PLAN_REVIEW"
        changed=deepcopy(wire)
        changed["spec"]["algorithm_versions"]["entry"]=MODEL_ENTRY_VERSION
        with pytest.raises(ValidationError,match="MODEL_POLICY_REQUIRED"):
            OptionEntryRequest.model_validate(changed)


@pytest.mark.parametrize("key,name", [("order_commands", "OptionOrderGroupCommand"),
    ("order_groups", "OrderGroup"), ("fills", "Fill"), ("fees", "FeeRevision")])
def test_golden_facts_and_commands(golden, key, name):
    for payload in golden[key]:
        model = getattr(models, name).model_validate(payload)
        assert model.model_dump(mode="json", by_alias=True) == payload
        if key == "order_commands":
            validate_command_for_spec(payload, golden["plan"]["spec"])


@pytest.mark.parametrize("payload", ['{"a":1,"a":2}', '{"a":1.0}', '{"a":NaN}',
    '{"a":Infinity}', '{"a":9007199254740992}', '{"a":"\\ud800"}', '{'])
def test_rejects_ambiguous_noncanonical_json(payload):
    with pytest.raises(OptionDomainError):
        strict_json_loads(payload)


def test_jcs_utf16_key_order_and_escaping():
    # RFC 8785 section 3.2.3: UTF-16 order differs from Unicode code-point order.
    payload = {"\ufb33": "hebrew", "😀": "emoji", "€": "euro", "\r": "CR", "1": "one", "ö": "o", "\u0080": "control"}
    result = canonical_bytes(payload)
    assert list(json.loads(result)) == ["\r", "1", "\u0080", "ö", "€", "😀", "\ufb33"]
    assert canonical_bytes({"x": '\b\t\n\f\r"\\\x0f'}) == b'{"x":"\\b\\t\\n\\f\\r\\"\\\\\\u000f"}'


@pytest.mark.parametrize("value", [1.3, 1, True, "NaN", "Infinity", "1e2", "01", "+1", "0.1234567890123", "1" + "0" * 53])
def test_decimal_wire_rejects_coercion_and_precision_loss(value):
    with pytest.raises(OptionDomainError):
        decimal_value(value)


def test_decimal_output_does_not_use_callers_rounding_context():
    with localcontext() as ctx:
        ctx.prec = 6
        assert decimal_string(Decimal("123456789012345678901234567890.123400")) == "123456789012345678901234567890.1234"
        assert decimal_string(Decimal("-0.000")) == "0"
        with pytest.raises(OptionDomainError):
            decimal_string(Decimal("0.0000000000001"))


@pytest.mark.parametrize("path,value", [
    (("workflow_id",), "legacy"), (("entry_policy", "workflow_id"), "legacy"),
    (("groups",), 2.0), (("groups",), True), (("groups",), "2"),
    (("order_policy", "entry_signed_limit"), 1.3),
    (("order_policy", "normal_leg_fallback"), 0),
    (("bindings", 0, "generation"), 6),
    (("bindings", 0, "min_tick"), "0"),
    (("bindings", 0, "environment"), "LIVE"),
    (("legs", 0, "ratio"), 0),
    (("legs", 0, "contract", "strike"), "601"),
    (("exit_policy", "take_profit_value"), "0.5"),
    (("exit_policy", "due_at"), "2026-10-05T13:00:00Z"),
    (("entry_policy", "valid_from"), "2026-10-05T14:00:00+00:00"),
    (("entry_policy", "trade_date"), "2026-10-06"),
    (("risk_policy", "max_contracts"), 3),
])
def test_spec_rejects_unsafe_fields_and_cross_field_changes(golden, path, value):
    spec = golden["plan"]["spec"]
    node = spec
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    with pytest.raises(ValidationError):
        models.OptionExecutionSpec.model_validate(spec)


def test_legacy_endpoint_rejects_disguised_option_spec(golden):
    # Even a valid legacy metadata wrapper may not mask an independent option protocol.
    payload = {**golden["plan"]["spec"], "metadata": {"name": "legacy", "workflowId": "wf-1"}}
    with pytest.raises(ValidationError, match="independent options"):
        StrategySpecDocument.model_validate(payload)


def test_content_hash_boundaries_and_decimal_normalization(golden):
    strategy = golden["strategy"]
    strategy.update(name="重命名 😀", status="DEPRECATED", resource_version=2)
    assert content_hash("OptionStrategyVersion", strategy) == golden["strategy"]["content_hash"]
    plan = golden["plan"]
    plan["spec"]["order_policy"]["entry_signed_limit"] = "1.300"
    plan["spec"]["confirmation"]["confirmed_at"] = "2026-10-05T14:00:00.000000Z"
    assert content_hash("LegacyPlanVersion", plan) == plan["content_hash"]
    plan["spec"]["confirmation"]["confirmed_by"] = "another-user"
    assert content_hash("LegacyPlanVersion", plan) != plan["content_hash"]


def test_selection_hash_is_leg_order_independent(golden):
    selection = golden["selection"]
    selection["legs"].reverse()
    assert content_hash("OptionSelection", selection) == selection["content_hash"]


@pytest.mark.parametrize("mutation", ["duplicate_binding", "unnormalized_ratio", "missing_binding", "wrong_command_side", "client_filled", "close_without_lots", "opening_close_intent"])
def test_direction_ratios_and_authority(golden, mutation):
    spec = golden["plan"]["spec"]
    command = golden["order_commands"][0]
    if mutation == "duplicate_binding":
        spec["bindings"][1] = deepcopy(spec["bindings"][0])
    elif mutation == "unnormalized_ratio":
        for leg in spec["legs"]:
            leg["ratio"] *= 2
        spec["risk_policy"]["max_contracts"] = 8
    elif mutation == "missing_binding":
        spec["bindings"].pop()
    elif mutation == "wrong_command_side":
        command["order_group"]["legs"][0].update(side="SELL", position_intent="SELL_TO_OPEN")
    elif mutation == "client_filled":
        command["order_group"]["status"] = "FILLED"
    elif mutation == "close_without_lots":
        command = golden["order_commands"][1]
        command["closing_lot_allocations"] = []
    else:
        command["order_group"]["legs"][0]["position_intent"] = "BUY_TO_CLOSE"
    command["payload_hash"] = content_hash("OptionOrderGroupCommand", command)
    with pytest.raises((ValidationError, OptionDomainError)):
        models.OptionExecutionSpec.model_validate(spec)
        models.OptionOrderGroupCommand.model_validate(command)
        validate_command_for_spec(command, spec)


def test_option_hash_cannot_authorize_unknown_fields(golden):
    plan = golden["plan"]
    plan["spec"]["start_grant"] = "from-cloud"
    with pytest.raises(OptionDomainError):
        content_hash("LegacyPlanVersion", plan)


def test_naked_short_cannot_be_installed_by_claiming_allow_naked_false(golden):
    spec = golden["plan"]["spec"]
    spec["legs"] = spec["legs"][1:]
    spec["bindings"] = spec["bindings"][1:]
    with pytest.raises(ValidationError, match="UNSUPPORTED_STRUCTURE"):
        models.OptionExecutionSpec.model_validate(spec)


def test_generated_contracts_are_current():
    root = Path(__file__).resolve().parents[2]
    subprocess.run([sys.executable, str(root / "tools/generate_options_contracts.py"), "--check"], check=True)


def test_selection_with_view_target_uses_shared_date_import(golden):
    selection=deepcopy(golden['selection'])
    from datetime import date
    expiry=selection['legs'][0]['contract']['expiry']
    selection.update(view=None,target_at=expiry+'T14:30:00Z')
    selection['content_hash']=content_hash('OptionSelection',selection)
    assert models.OptionSelection.model_validate(selection).target_at==selection['target_at']
    selection['target_at']=(date.fromisoformat(expiry)+timedelta(days=1)).isoformat()+'T14:30:00Z'
    selection['content_hash']=content_hash('OptionSelection',selection)
    with pytest.raises(ValidationError,match='TARGET_AFTER_EXPIRY'):
        models.OptionSelection.model_validate(selection)


def test_provider_id_is_opaque_and_legacy_account_and_plan_hashes_stay_unchanged(golden):
    from copy import deepcopy
    from ati_shared_sdk.common.options.models import ExecutionTarget, ContractBinding, LegacyPlanVersion
    original=LegacyPlanVersion.model_validate(golden['plan'])
    target={**golden['plan']['spec']['execution_target'],'broker':'custom-provider.v2'}
    assert ExecutionTarget.model_validate(target).broker=='custom-provider.v2'
    binding={**golden['plan']['spec']['bindings'][0],'broker':'custom-provider.v2'}
    assert ContractBinding.model_validate(binding).broker=='custom-provider.v2'
    assert LegacyPlanVersion.model_validate(golden['plan']).model_dump(mode='json')==original.model_dump(mode='json')
    for invalid in ['', 'bad provider', 'x'*129]:
        with pytest.raises(ValueError):ExecutionTarget.model_validate({**target,'broker':invalid})
