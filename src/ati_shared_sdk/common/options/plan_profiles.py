"""Versioned Local release policies, separate from signed user templates."""
from .canonical import digest
from copy import deepcopy

PLAN_PROFILES = {
    'T08': dict(name='确认利润后保本与分段',kind='EXIT',algorithm='option-exit-1.0.0',
        pricing='MID_PLUS_DECLARED_BUFFER',protection='FINAL_ACTUAL_OPENING_FEES_AND_FILLS_PROFIT_GATE',
        staged_exit='OPTIONAL_COMPLETE_PROPORTIONAL_GROUPS_WITH_TERMINAL_ACCOUNT_RECONCILIATION',guaranteed_fill=False),
    'T06': dict(name='压力情景优先',kind='PRICING',algorithm='model-pricing/1',
        pricing='ROBUST_SCENARIO_CAP',sampling='DECLARED_SPOT_TIME_IV_GRID_WITH_INTERIOR_STRIKES',global_bound=False),
    'T04': dict(name='突破且确认后入场',kind='TIMING',algorithm='closed-native-bar-breakout/1',
        pricing='QUOTE_CAPPED_THRESHOLD_MODEL',protection='FIXED_DISTANCE_UNDERLYING',
        confirmation='PREDECESSOR_PLUS_CONTIGUOUS_CLOSED_NATIVE_BARS',future_bars=False),
    'T02': dict(name='被动限价等待',kind='PRICING',algorithm='passive-midpoint/1',
        pricing='MID_PLUS_DECLARED_BUFFER_FLOOR_NET_TICK',waiting='CONFIRMED_ENTRY_DEADLINE',execution='NATIVE_LIMIT_ONLY'),
    'T07': dict(name='先入场后固定价差保护',kind='EXIT',algorithm='option-exit-1.0.0',
        pricing='QUOTE_BOUNDARY',protection='FIXED_DISTANCE_MONOTONE_HIGHWATER'),
    'T09': dict(name='条件失效或时间退出',kind='EXIT',algorithm='option-exit-1.0.0',
        pricing='QUOTE_BOUNDARY',protection='CONFIRMED_DEADLINE_AND_FIXED_STOP'),
    'T10': dict(name='盘前A/B对照，开盘复核',kind='PRICING',algorithm='session-quote-review/1',
        pricing='EXPLICIT_A_B_COMPARISON',entry='FRESH_QUOTE_AT_OR_AFTER_NATIVE_SESSION_OPEN',automatic_reprice=False),
}


def profile_pin(identity):
    value=PLAN_PROFILES[identity]
    return dict(template_id='local-release:'+identity,version=1,kind=value['kind'],content_hash=digest(value))


def is_release_pin(pin):
    identity=pin.get('template_id','').removeprefix('local-release:')
    return identity in PLAN_PROFILES and pin == profile_pin(identity)


def configure_exit_profile(policy, identity):
    """The same release exit configuration for quote and conditional drafts."""
    from .canonical import decimal_value
    from .errors import require
    require(identity in {'T07','T08','T09'},'EXIT_PROFILE_INVALID','Select a supported exit profile.')
    result=deepcopy(policy)
    rule=result.get('rule')
    mode=rule.get('mode') if rule else None
    if identity=='T07':
        require(mode is None or mode in {'trailNet','trailLeg','trailSpot'},'EXIT_PROFILE_RULE_CONFLICT',
            'T07 requires trailing protection; the declared fixed exit rule cannot be discarded.')
        require(result.get('profit_gate') is None,'EXIT_PROFILE_RULE_CONFLICT',
            'Profit-gated breakeven is a separate T08 exit policy.')
        require(result.get('trailing_distance') is not None and decimal_value(result['trailing_distance'])>0
            and result.get('trailing_activation_profit') is not None,'TRAILING_TERMS_REQUIRED',
            'Set an explicit trailing distance and activation profit in execution preferences.')
        result.update(trailing_enabled=True)
    elif identity=='T08':
        require(result.get('profit_gate') is not None,'PROFIT_GATE_TERMS_REQUIRED',
            'T08 requires explicit profit activation, retention, fees and slippage terms.')
        require(not result.get('trailing_enabled') and rule is None,'EXIT_PROFILE_RULE_CONFLICT',
            'T08 protects the combination net value; it cannot mix another trailing or per-leg trigger rule.')
        result.update(trailing_enabled=False,trailing_activation_profit=None,trailing_distance=None)
    else:
        require(not result.get('trailing_enabled') and mode in {None,'net','any'}
            and result.get('profit_gate') is None,'EXIT_PROFILE_RULE_CONFLICT',
            'T09 requires fixed combination or per-leg SL/TP and a deadline; trailing or profit-gated terms cannot be discarded.')
        result.update(trailing_enabled=False,trailing_activation_profit=None,trailing_distance=None)
    return result


def execution_algorithm(spec):
    """Inspect original identities; historical empty plans remain readable."""
    value=spec.model_dump(mode='json') if hasattr(spec,'model_dump') else spec
    pins=[p for p in value.get('template_pins',[]) if p.get('kind') in {'PRICING','TIMING','EXIT'}]
    profile=value.get('plan_profile')
    selected=bool(pins) and (profile is None or profile_pin(profile) in pins)
    return dict(profile=profile,pins=pins,selected=selected,custom=not selected,
        label=' / '.join(p['template_id'].removeprefix('local-release:') for p in pins) if selected else 'UNSELECTED')


def require_execution_algorithm(spec):
    from .errors import require
    require(execution_algorithm(spec)['selected'],'ALGORITHM_SELECTION_REQUIRED',
        'Select and adopt an explicit pricing, timing or exit algorithm before reviewing, confirming or enabling a trade plan.')
