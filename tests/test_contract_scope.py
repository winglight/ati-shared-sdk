from copy import deepcopy

import pytest

from ati_shared_sdk.common.contract_scope import compile_contract_scope, contract_registry_version


def fixture():
    nodes = [{"nodeType": "source.market_bars"},
             {"nodeType": "execution.trade_signal_batch"},
             {"nodeType": "feature.indicator_pack", "computationCatalog": {"items": [{"name": "ema"}]}},
             {"nodeType": "unused.node"}]
    context = {"schemaVersion": "workflow-generation-context.v1",
               "bindingProjection": {"selectedNodeTypes": ["feature.indicator_pack"]},
               "operationContract": {"rules": ["causal"]}, "strategyProfile": {},
               "nodeContracts": nodes[:3], "computationContracts": {"ema": {"name": "ema"}}}
    return nodes, context


def test_manifest_stable_and_contains_only_selected_contracts():
    nodes, context = fixture()
    bundle = compile_contract_scope(context=context, node_registry=nodes)
    assert bundle == compile_contract_scope(context=deepcopy(context), node_registry=list(reversed(nodes)))
    assert "unused.node" not in bundle["scope"]["nodeContractIds"]
    assert bundle["scope"]["computationContractIds"] == ["ema"]
    assert bundle["bytes"] > 0 and len(bundle["contentHash"]) == 64
    assert compile_contract_scope(context=context, node_registry=nodes,
                                  proposed_scope=bundle["scope"]) == bundle


def test_missing_contracts_and_budget_never_fall_back_to_full_registry():
    nodes, context = fixture()
    del context["nodeContracts"][0]
    with pytest.raises(ValueError, match="CONTRACT_SCOPE_MISSING.*source.market_bars"):
        compile_contract_scope(context=context, node_registry=nodes)
    nodes, context = fixture()
    with pytest.raises(ValueError, match="CONTRACT_BUDGET_EXCEEDED"):
        compile_contract_scope(context=context, node_registry=nodes, max_bytes=1)


def test_scope_rejects_unknown_refs_stale_versions_and_binding_changes():
    nodes, context = fixture()
    scope = compile_contract_scope(context=context, node_registry=nodes)["scope"]
    with pytest.raises(ValueError, match="UNKNOWN_REF"):
        compile_contract_scope(context=context, node_registry=nodes,
                               proposed_scope={**scope, "nodeContractIds": ["../../private.json"]})
    with pytest.raises(ValueError, match="STALE"):
        compile_contract_scope(context=context, node_registry=nodes,
                               proposed_scope={**scope, "registryVersion": "old"})
    with pytest.raises(ValueError, match="BINDING_MISMATCH"):
        compile_contract_scope(context=context, node_registry=nodes,
                               proposed_scope={**scope, "nodeContractIds": ["source.market_bars", "execution.trade_signal_batch"]})
    assert contract_registry_version(nodes) != contract_registry_version(nodes + [{"nodeType": "new.node"}])


def test_schema_reference_dependencies_are_checked_without_expansion():
    nodes, context = fixture()
    context["nodeContracts"][0]["configSchema"] = {"$defs": {"config": {"type": "object"}}, "$ref": "#/$defs/config"}
    compile_contract_scope(context=context, node_registry=nodes)
    context["nodeContracts"][0]["configSchema"]["$ref"] = "#/$defs/missing"
    with pytest.raises(ValueError, match="REF_UNRESOLVED"):
        compile_contract_scope(context=context, node_registry=nodes)
    context["nodeContracts"][0]["configSchema"]["$ref"] = "https://untrusted/schema"
    with pytest.raises(ValueError, match="REF_UNRESOLVED"):
        compile_contract_scope(context=context, node_registry=nodes)



def test_binding_mismatch_has_safe_required_proposed_missing_diagnostic():
    from ati_shared_sdk.common.contract_scope import ContractScopeBindingMismatch
    nodes, context = fixture()
    scope = compile_contract_scope(context=context, node_registry=nodes)['scope']
    proposed = {**scope, 'nodeContractIds': ['source.market_bars', 'execution.trade_signal_batch']}
    with pytest.raises(ContractScopeBindingMismatch) as captured:
        compile_contract_scope(context=context, node_registry=nodes, proposed_scope=proposed)
    assert captured.value.diagnostics == {
        'code': 'CONTRACT_SCOPE_BINDING_MISMATCH',
        'expectedNodeIds': ['execution.trade_signal_batch', 'feature.indicator_pack', 'source.market_bars'],
        'proposedNodeIds': ['execution.trade_signal_batch', 'source.market_bars'],
        'missingNodeIds': ['feature.indicator_pack'],
    }
    assert str(captured.value) == 'CONTRACT_SCOPE_BINDING_MISMATCH: missingFromProposal=feature.indicator_pack'
