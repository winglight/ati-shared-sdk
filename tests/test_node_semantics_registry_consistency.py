from __future__ import annotations

import re

from ati_shared_sdk.common.ee_engine import SUPPORTED_EE_RULE_SEMANTICS
from ati_shared_sdk.common.node_semantics_registry import (
    EE_RULE_SEMANTICS,
    RISK_RULE_SEMANTICS,
)
from ati_shared_sdk.common.risk_runtime import SUPPORTED_RUNTIME_RISK_RULE_TYPES
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


_HAN_TEXT = re.compile(r"[\u3400-\u9fff]")


def test_runtime_risk_rules_have_node_semantic_coverage() -> None:
    runtime_rules = {
        rule_id
        for rule_id, coverage in RISK_RULE_SEMANTICS.items()
        if coverage.node_type == "risk.runtime_rule"
    }

    assert runtime_rules == set(SUPPORTED_RUNTIME_RISK_RULE_TYPES)


def test_exit_engine_rules_have_node_semantic_coverage() -> None:
    assert set(EE_RULE_SEMANTICS) == set(SUPPORTED_EE_RULE_SEMANTICS)


def test_node_registry_uses_english_as_canonical_display_metadata() -> None:
    definitions = StrategyStudioWorkflowEngine().list_node_definitions()

    assert definitions
    for definition in definitions:
        assert not _HAN_TEXT.search(definition.title), definition.node_type
        assert not _HAN_TEXT.search(definition.description), definition.node_type
