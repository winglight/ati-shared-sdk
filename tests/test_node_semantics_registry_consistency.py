from __future__ import annotations

from ati_shared_sdk.common.ee_engine import SUPPORTED_EE_RULE_SEMANTICS
from ati_shared_sdk.common.node_semantics_registry import (
    EE_RULE_SEMANTICS,
    RISK_RULE_SEMANTICS,
)
from ati_shared_sdk.common.risk_runtime import SUPPORTED_RUNTIME_RISK_RULE_TYPES


def test_runtime_risk_rules_have_node_semantic_coverage() -> None:
    runtime_rules = {
        rule_id
        for rule_id, coverage in RISK_RULE_SEMANTICS.items()
        if coverage.node_type == "risk.runtime_rule"
    }

    assert runtime_rules == set(SUPPORTED_RUNTIME_RISK_RULE_TYPES)


def test_exit_engine_rules_have_node_semantic_coverage() -> None:
    assert set(EE_RULE_SEMANTICS) == set(SUPPORTED_EE_RULE_SEMANTICS)
