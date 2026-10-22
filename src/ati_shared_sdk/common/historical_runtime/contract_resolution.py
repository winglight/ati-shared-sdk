"""Historical SPEC resolution shared by service-free and Studio consumers."""
from copy import deepcopy
from collections.abc import Mapping
from ..strategy_v3_runtime import compile_strategy_v3_risk, compile_strategy_v3_exit
from ..schemas.strategy_spec import ExitEngineSpec
from ..risk_ee_spec import require_executable_exit_engine_spec


def resolve_historical_risk(workflow):
    raw = getattr(getattr(workflow, 'runtime_specs', None), 'risk_spec', None)
    if not isinstance(raw, Mapping):
        raise ValueError('Strategy v3 Workflow is missing runtimeSpecs.riskSpec.')
    if raw.get('schemaVersion') == 'strategy-risk-runtime.v3':
        return deepcopy(dict(raw))
    return compile_strategy_v3_risk(raw)


def resolve_historical_exit(workflow):
    raw = getattr(getattr(workflow, 'runtime_specs', None), 'ee_spec', None)
    if not isinstance(raw, Mapping):
        raise ValueError('Strategy v3 Workflow is missing runtimeSpecs.eeSpec.')
    timeframe = str(getattr(getattr(workflow, 'execution_profile', None), 'timeframe', '') or '')
    if not timeframe:
        raise ValueError('Strategy v3 Exit compilation requires executionProfile.timeframe.')
    spec = ExitEngineSpec.model_validate(raw) if raw.get('schemaVersion') == 'ee.v2' else compile_strategy_v3_exit(raw, timeframe=timeframe)
    return require_executable_exit_engine_spec(spec, context='Simulation exit execution')
