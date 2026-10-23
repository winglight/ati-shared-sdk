"""Versioned offline RL collection through the shared historical execution core.

Only derived observations and execution receipts leave this adapter. It neither
implements fills/fees/Risk/EE nor grants order authority.
"""
from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_right
from datetime import datetime, UTC

from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Literal

from .historical_runtime.runner import HistoricalReplayRunner
from .historical_runtime.models import HistoricalExecutionConfig
from .workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from .ml_offline_rl_evaluation import causal_trend_logging_distribution

VERSION = "ml-rl-canonical-execution.v1"
STATE_FEATURES = ["execution.entryReturn", "execution.stopDistance", "execution.takeProfitDistance",
                  "execution.holdingBars", "execution.dailyEntries", "execution.pendingEntry",
                  "execution.cashReturn", "execution.sessionProgress"]


def clock(value):
    value = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace('Z','+00:00'))
    if value.tzinfo is None:
        raise ValueError("canonical_rl_aware_clock_required")
    return value.astimezone(UTC)


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


class CanonicalRlExecution(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)
    schemaVersion: Literal[VERSION] = VERSION
    rewardUnit: Literal["NET_EQUITY_RETURN_PER_INITIAL_CAPITAL"] = "NET_EQUITY_RETURN_PER_INITIAL_CAPITAL"
    turnoverPenaltyUnit: Literal["USD_PER_CONTRACT"] = "USD_PER_CONTRACT"
    drawdownPenaltyUnit: Literal["FRACTION_OF_NET_EQUITY_LOSS"] = "FRACTION_OF_NET_EQUITY_LOSS"
    feeAccounting: Literal["SDK_EQUITY_ALREADY_NET_DO_NOT_SUBTRACT_AGAIN"] = "SDK_EQUITY_ALREADY_NET_DO_NOT_SUBTRACT_AGAIN"
    observationStateClock: Literal["CLOSED_BAR_AFTER_PENDING_FILLS_BEFORE_EE"] = "CLOSED_BAR_AFTER_PENDING_FILLS_BEFORE_EE"
    timezone: Literal["America/New_York"] = "America/New_York"
    session: Literal["RTH"] = "RTH"
    calendarHash: str = Field(pattern=r"^[a-f0-9]{64}$")
    sourceVersionId: str = Field(min_length=1)
    datasetId: str = Field(min_length=1)
    workflow: dict
    execution: dict
    behaviorSeed: int = 20261023
    explorationProbability: float = Field(default=.3, gt=0, lt=1)
    deadband: float = Field(default=.0001, gt=0, lt=1)
    observationLookbackBars: int = Field(default=16, ge=1, le=64)
    loggingPolicy: Literal["STEP_EPSILON_TREND", "EPISODE_POLICY_MIXTURE"] = "STEP_EPSILON_TREND"
    episodeExplorationProbability: float = Field(default=.04, gt=0, lt=1)

    @model_validator(mode="after")
    def executable(self):
        workflow = StrategyStudioWorkflowDefinition.model_validate(self.workflow)
        execution = dict(self.execution)
        fill = execution.get('fillModel')
        if isinstance(fill,str):execution['fillModel']={'type':fill}
        config = HistoricalExecutionConfig.model_validate(execution)
        if (config.fill_model.type != 'next_bar_open' or config.marketSession != 'RTH'
                or config.flatten_at_end is not True or config.default_quantity != 1
                or not self.workflow.get('runtimeSpecs',{}).get('riskSpec')
                or not self.workflow.get('runtimeSpecs',{}).get('eeSpec')
                or workflow.execution_profile.timezone != self.timezone):
            raise ValueError('canonical_rl_frozen_intraday_execution_required')
        return self


def execution_reward(outcome, weights, contract):
    """Fees are already in SDK equity. Shaping weights are USD/contract or unitless."""
    capital = float(contract['execution']['initialCash'])
    before, after = float(outcome['equityBeforeUsd']), float(outcome['equityAfterUsd'])
    net = float(outcome['netEquityDeltaUsd'])
    if (capital <= 0 or not all(math.isfinite(v) for v in (before,after,net))
            or not math.isclose(after-before,net,abs_tol=1e-8,rel_tol=1e-12)
            or outcome.get('executionContractHash') != digest(contract)
            or any(not math.isfinite(float(outcome[k])) or float(outcome[k]) < 0
                   for k in ['commissionUsd','turnoverContracts','drawdownIncrementUsd','riskViolation'])):
        raise ValueError('canonical_rl_execution_receipt_invalid')
    components = {'netEquityReturn':net/capital,
                  'turnover':float(outcome['turnoverContracts'])/capital,
                  'drawdownIncrement':float(outcome['drawdownIncrementUsd'])/capital,
                  'riskViolation':float(outcome['riskViolation'])/capital}
    reward = (weights['pnlWeight']*components['netEquityReturn']
              -weights['turnoverPenalty']*components['turnover']
              -weights['drawdownPenalty']*components['drawdownIncrement']
              -weights['riskPenalty']*components['riskViolation'])
    return reward, components


def logging_policy_contract(adapter, feature_names):
    from .ml_rl_logging import POLICY_ID
    result = {"policyId":"CAUSAL_EPSILON_TREND_POSITION_V1",
        "source":"SEEDED_STOCHASTIC_RESEARCH_POLICY", "actionSpace":[-1,0,1],
        "orderAuthority":"NONE", "trendFeature":"trend_slope_24",
        "trendFeatureIndex":list(feature_names).index("trend_slope_24"),
        "deadband":adapter.deadband,"explorationProbability":adapter.explorationProbability,
        "explorationProtocol":"EPSILON_UNIFORM_ALL_ACTIONS", "seed":adapter.behaviorSeed,
        "collectionWarmupBars":adapter.observationLookbackBars-1}
    if adapter.loggingPolicy == "EPISODE_POLICY_MIXTURE":
        result.update(policyId=POLICY_ID, explorationProtocol="EPISODE_COMPONENT_BAYES_CONDITIONAL_WITH_STEP_POSITIVITY",
            episodeExplorationProbability=adapter.episodeExplorationProbability,
            components=["CAUSAL_TREND","ALWAYS_SHORT","ALWAYS_FLAT","ALWAYS_LONG"])
    return result


async def collect_episodes(bars, *, columns, feature_names, calendar, adapter, progress=None, evaluation=None):
    """Stream source bars once; all state/fill/account changes belong to the SDK runner."""
    from .ml_offline_rl_evaluation import deployed_policy_probabilities
    adapter = CanonicalRlExecution.model_validate(adapter)
    contract = adapter.model_dump(mode='json'); contract_hash = digest(contract)
    if digest(calendar) != adapter.calendarHash:
        raise ValueError('canonical_rl_calendar_hash_mismatch')
    opens = [clock(day['sessionOpen']) for day in calendar]
    closes = [clock(day['sessionClose']) for day in calendar]
    if not opens or any(op>=cl for op,cl in zip(opens,closes,strict=True)):
        raise ValueError('canonical_rl_calendar_invalid')
    capital = float(adapter.execution['initialCash'])
    rows=[]; previous=None; ordinal=-1; session_steps={}
    terminal_pending=False
    logging_contract = logging_policy_contract(adapter, feature_names)
    from .ml_rl_logging import EpisodeMixtureLogger
    mixture = EpisodeMixtureLogger(logging_contract) if adapter.loggingPolicy == "EPISODE_POLICY_MIXTURE" else None
    frozen_logger = None
    evaluation_history = {}
    deterministic = evaluation is not None and evaluation.get('mode') == 'DETERMINISTIC_ECONOMIC'
    if evaluation is not None and not deterministic:
        from .ml_rl_logging import FrozenCandidateLogger, candidate_fingerprint
        from .ml_offline_rl_evaluation import deployed_policy_probabilities
        if evaluation['policy']['candidateFingerprint'] != candidate_fingerprint(evaluation['candidate']):
            raise ValueError('offline_rl_frozen_candidate_binding_mismatch')
        frozen_logger = FrozenCandidateLogger(evaluation['policy'])
        evaluation_dates = frozenset(evaluation['episodeIds'])
    def signed(snapshot):
        p=snapshot['position']
        quantity=0. if p is None else float(p['quantity'])*(1 if p['side']=='LONG' else -1)
        if quantity not in (-1.,0.,1.):raise ValueError('canonical_rl_position_exceeds_frozen_contract')
        return int(quantity)
    def finish(snapshot, available, close, *, terminal=False):
        nonlocal previous
        if previous is None:return
        row,start,price=previous
        change=float(snapshot['equity'])-float(start['equity'])
        commission=float(snapshot['commission'])-float(start['commission'])
        turnover=2*(float(snapshot['closedQuantity'])-float(start['closedQuantity']))+abs(signed(snapshot))-abs(signed(start))
        row.update(outcomeAvailableAt=available.isoformat(),targetAvailableAt=available.isoformat(),
            terminal=terminal,
            executionOutcome={'netEquityDeltaUsd':change,'equityBeforeUsd':start['equity'],
                'equityAfterUsd':snapshot['equity'],'commissionUsd':commission,
                'grossPnlUsd':change+commission,'turnoverContracts':turnover,
                'drawdownIncrementUsd':max(0.,-change),'riskViolation':0.,
                'forwardReturn':float(close)/price-1.,'executionContractHash':contract_hash,
                'positionAfter':signed(snapshot)})
        rows.append(row);previous=None
    def policy(bar,snapshot):
        nonlocal ordinal,previous,terminal_pending
        ordinal+=1
        available=clock(bar['availableAt']);stamp=clock(bar['timestamp'])
        day=bisect_right(opens,stamp)-1
        if day<0 or stamp<opens[day] or available>closes[day]:return None
        if available==closes[day]:
            terminal_pending=True
            return None
        finish(snapshot,available,bar['close'])
        feature=[columns[name][ordinal] for name in feature_names]
        if any(v is None or not math.isfinite(float(v)) for v in feature):return None
        episode=calendar[day]['date'];step=session_steps.get(episode,0);session_steps[episode]=step+1
        p=snapshot['position'];side=signed(snapshot);price=float(bar['close'])
        state=[0. if p is None else side*(price/float(p['entryPrice'])-1),
            0. if p is None or p['stopLoss'] is None else side*(price-float(p['stopLoss']))/price,
            0. if p is None or p['takeProfit'] is None else side*(float(p['takeProfit'])-price)/price,
            0. if p is None else max(0.,(available-clock(p['entryTime'])).total_seconds()/(available-stamp).total_seconds()),
            float(snapshot['dailyEntryCounts'].get(episode,0)),float(snapshot['pendingEntry']),
            (float(snapshot['cash'])-capital)/capital,
            (available-opens[day]).total_seconds()/(closes[day]-opens[day]).total_seconds()]
        probabilities=([0.,1.,0.] if step<adapter.observationLookbackBars-1 else
            causal_trend_logging_distribution(float(feature[feature_names.index('trend_slope_24')]),
                deadband=adapter.deadband,exploration=adapter.explorationProbability))
        uniform=int.from_bytes(hashlib.sha256(f'{adapter.behaviorSeed}:{episode}:{step}'.encode()).digest()[:8],'big')/2**64
        cumulative=0.;action=1
        for target,prob in zip((-1,0,1),probabilities,strict=True):
            cumulative+=prob
            if uniform<cumulative:action=target;break
        posterior = None
        if mixture is not None:
            probabilities, action, posterior = mixture.step(episode, step,
                float(feature[feature_names.index('trend_slope_24')]))
        target_action = None
        if frozen_logger is not None and episode in evaluation_dates:
            history = evaluation_history.setdefault(episode, [])
            history.append([float(v) for v in feature]+state+[side])
            target_action = 0
            if step >= adapter.observationLookbackBars-1:
                import numpy as np
                values = np.asarray([[v for item in history[-adapter.observationLookbackBars:] for v in item]])
                target_action = int(np.argmax(deployed_policy_probabilities(evaluation['candidate'], values)[0]))-1
            probabilities, action, posterior = frozen_logger.step(episode, step,
                float(feature[feature_names.index('trend_slope_24')]), target_action)
        if deterministic:
            # Same source warmup, zero orders before eligible development dates.
            kind = evaluation['kind']
            if kind not in {'CANDIDATE','FLAT','LONG','TREND','H1_LOW_VOL_TREND','H2_OPEN_HOUR_TREND','H2_POST_WARMUP_TREND'}:
                raise ValueError('canonical_economic_policy_invalid')
            history = evaluation_history.setdefault(episode, [])
            history.append([float(v) for v in feature]+state+[side])
            action = 0
            if episode in evaluation['episodeIds'] and step >= adapter.observationLookbackBars-1:
                slope = float(feature[feature_names.index('trend_slope_24')])
                action = 1 if slope > adapter.deadband else -1 if slope < -adapter.deadband else 0
                if kind == 'CANDIDATE':
                    import numpy as np
                    values = np.asarray([[v for item in history[-adapter.observationLookbackBars:] for v in item]])
                    action = int(np.argmax(deployed_policy_probabilities(evaluation['candidate'], values)[0]))-1
                elif kind == 'FLAT': action = 0
                elif kind == 'LONG': action = 1
                elif kind == 'H1_LOW_VOL_TREND':
                    if float(feature[feature_names.index('atr_percentile_60')]) > evaluation['trainVolatilityMedian']: action = 0
                elif kind == 'H2_OPEN_HOUR_TREND':
                    if (available-opens[day]).total_seconds() > 3600: action = 0
                elif kind == 'H2_POST_WARMUP_TREND':
                    if step >= adapter.observationLookbackBars-1+12: action = 0
            probabilities = [float(action == a) for a in (-1,0,1)]
            posterior = None
        row={'episodeId':episode,'sessionId':episode,'step':step,'decisionTime':available.isoformat(),
             'observationAvailableAt':available.isoformat(),'featureAvailableAt':available.isoformat(),
             'observation':{'features':[float(v) for v in feature]+state,'currentPosition':side,
                            'missingMask':[False]*(len(feature)+len(state))},
             'behaviorAction':action,'behaviorActionProbabilities':probabilities}
        if target_action is not None:
            row['targetPolicyAction'] = target_action
        if posterior is not None:
            row['behaviorPolicyState'] = posterior
        previous=(row,snapshot,price)
        if action==side:return None
        signal_action='BUY' if action==1 else 'SELL' if action==-1 else 'EXIT_LONG' if side==1 else 'EXIT_SHORT'
        return {'action':signal_action,'side':signal_action,'symbol':bar['symbol'],'timestamp':stamp,
                'price':price,'entryPrice':price,'reason':'canonical_rl_logged_target',
                'targetPosition':action,'previousTargetPosition':side,'targetPositionTransition':True}
    def observe(bar,snapshot):
        nonlocal terminal_pending
        if terminal_pending:
            finish(snapshot,clock(bar['availableAt']),bar['close'],terminal=True)
            if signed(snapshot)!=0:raise ValueError('canonical_rl_rth_terminal_not_flat')
            terminal_pending=False
    def batches():
        batch=[];iterator=iter(bars)
        try:
            for bar in iterator:
                batch.append(bar)
                if len(batch)==1024:yield batch;batch=[]
            if batch:yield batch
        finally:
            close=getattr(iterator,'close',None)
            if close:close()
    selection_start=clock(bars[0]['timestamp']);selection_end=clock(bars[-1]['availableAt'])
    symbol=adapter.workflow['executionProfile']['symbol']
    windows=[{**day,'symbol':symbol,'startTime':day['sessionOpen'],'endTime':day['sessionClose']} for day in calendar]
    execution={**adapter.execution,'noOvernightSessionWindows':windows,'researchSessionWindows':windows,
               'hardLimits':{'rthOnly':True,'overnightAllowed':False}}
    runner=HistoricalReplayRunner(run_id='offline-rl-'+contract_hash[:16],workflow=adapter.workflow,
        execution=execution,start=selection_start,end=selection_end,
        signal_provider=lambda _bars:[],step_signal_provider=policy,step_observer=observe,progress=progress)
    report=await runner.run(batches(),total_bars=len(bars))
    if previous is not None:raise ValueError('canonical_rl_terminal_receipt_missing')
    for row in rows:
        if row['episodeId']!=clock(row['outcomeAvailableAt']).astimezone(__import__('zoneinfo').ZoneInfo(adapter.timezone)).date().isoformat():
            raise ValueError('canonical_rl_cross_session_transition')
    return rows,{'executionContract':contract,'executionContractHash':contract_hash,
                 'executionCore':report['executionCore'],'causalEvidence':report['causalEvidence'],
                 'tradeMetrics':report['tradeMetrics'],'closedTrades':len(report['tradeEvents'])}
