"""Core risk management engine and configuration helpers.

This module intentionally avoids importing submodules at import time to prevent
expensive dependency chains and potential circular imports. Public objects are
exposed via lazy attribute resolution (PEP 562) so that consumers can continue
to use ``from ati_shared_sdk.common.risk import RiskEngine`` style imports without eager loading
the entire package.
"""

__all__ = [
    "RiskEngineSettings",
    "load_risk_settings",
    "OrderEvaluationContext",
    "PositionRiskContext",
    "RiskDecision",
    "RiskEngine",
    "RiskManager",
    "LossLimit",
    "PositionLimit",
    "RiskAction",
    "RiskActionType",
    "RiskEvent",
    "RiskEventLevel",
    "RiskRule",
    "TrailingStopConfig",
    "RiskRuleRepository",
    "StrategyOrderRequest",
    "StrategyRiskConfig",
    "StrategyRiskTierConfig",
    "StrategyRiskEvaluationResult",
    "StrategyRiskDecision",
    "StrategyRiskManager",
    "StrategyViolation",
    "RiskManagerSettings",
    "AtrTrailingConfig",
    "CircuitBreakerConfig",
    "NewsHaltConfig",
    "RiskOrderRequest",
    "OrderExecutor",
]

_EXPORTS = {
    # config
    "RiskEngineSettings": (".config", "RiskEngineSettings"),
    "load_risk_settings": (".config", "load_risk_settings"),
    # engine
    "OrderEvaluationContext": (".engine", "OrderEvaluationContext"),
    "PositionRiskContext": (".engine", "PositionRiskContext"),
    "RiskDecision": (".engine", "RiskDecision"),
    "RiskEngine": (".engine", "RiskEngine"),
    # manager
    "AtrTrailingConfig": (".manager", "AtrTrailingConfig"),
    "CircuitBreakerConfig": (".manager", "CircuitBreakerConfig"),
    "NewsHaltConfig": (".manager", "NewsHaltConfig"),
    "OrderExecutor": (".manager", "OrderExecutor"),
    "RiskManager": (".manager", "RiskManager"),
    "RiskManagerSettings": (".manager", "RiskManagerSettings"),
    "RiskOrderRequest": (".manager", "RiskOrderRequest"),
    # models
    "LossLimit": (".models", "LossLimit"),
    "PositionLimit": (".models", "PositionLimit"),
    "RiskAction": (".models", "RiskAction"),
    "RiskActionType": (".models", "RiskActionType"),
    "RiskEvent": (".models", "RiskEvent"),
    "RiskEventLevel": (".models", "RiskEventLevel"),
    "RiskRule": (".models", "RiskRule"),
    "TrailingStopConfig": (".models", "TrailingStopConfig"),
    # repository
    "RiskRuleRepository": (".repository", "RiskRuleRepository"),
    # strategy manager
    "StrategyOrderRequest": (".strategy_manager", "StrategyOrderRequest"),
    "StrategyRiskConfig": (".strategy_manager", "StrategyRiskConfig"),
    "StrategyRiskTierConfig": (".strategy_manager", "StrategyRiskTierConfig"),
    "StrategyRiskEvaluationResult": (".strategy_manager", "StrategyRiskEvaluationResult"),
    "StrategyRiskDecision": (".strategy_manager", "StrategyRiskDecision"),
    "StrategyRiskManager": (".strategy_manager", "StrategyRiskManager"),
    "StrategyViolation": (".strategy_manager", "StrategyViolation"),
}


def __getattr__(name: str):
    module_attr = _EXPORTS.get(name)
    if module_attr is None:
        raise AttributeError(f"module 'ati_shared_sdk.common.risk' has no attribute {name!r}")
    module_path, attr = module_attr
    # Import the submodule lazily and return the requested attribute
    if module_path.startswith("."):
        full_module = f"{__name__}{module_path}"
    else:
        full_module = module_path
    module = __import__(full_module, globals(), locals(), [attr], 0)
    return getattr(module, attr)


def __dir__():  # pragma: no cover - for introspection only
    return sorted(set(list(globals().keys()) + __all__))
