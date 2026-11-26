"""Grounded conditional plans compiled into the existing native workflow/EE."""
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import math
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from .facts import numeric
from .contracts import CopilotError


MINIMUM_RECOMMENDATION_REWARD_RISK = Decimal('2')
MAX_IMMEDIATE_CAPTURE_PRICE_AGE = Decimal('30')
CONDITIONAL_TRIGGERS = frozenset({"close_break", "close_break_retest"})


def meets_reward_risk(side, entry, stop, targets, minimum):
    """Check the nearest target at the worst permitted entry price."""
    direction = 1 if side == 'buy' else -1
    entry, stop = numeric(str(entry)), numeric(str(stop))
    risk = direction * (entry - stop)
    return risk > 0 and all(direction * (numeric(str(target)) - entry) >= risk * minimum for target in targets)


def conditional_entry_boundary(side, trigger, stop, targets, tick, minimum):
    """Return the widest tick-aligned entry boundary meeting the gross floor."""
    if tick is None:
        return None
    trigger, stop, tick = numeric(str(trigger)), numeric(str(stop)), numeric(tick)
    if tick <= 0 or not minimum.is_finite() or minimum <= 0:
        return None
    buy = side == 'buy'
    target = (min if buy else max)(numeric(str(value)) for value in targets)
    rounding = ROUND_FLOOR if buy else ROUND_CEILING
    ticks = ((target + minimum * stop) / ((1 + minimum) * tick)).to_integral_value(rounding=rounding)
    boundary = ticks * tick
    if (boundary > trigger if buy else 0 < boundary < trigger) and meets_reward_risk(
        side, boundary, stop, [target], minimum,
    ):
        return boundary
    return None


def quality_hold_answer(user_text):
    """A rejected recommendation cannot retain actionable prose or price rows."""
    chinese = any('\u4e00' <= char <= '\u9fff' for char in user_text)
    answer = ('**HOLD — 暂不行动。** 当前证据支持的目标收益相对止损风险未达到建议质量要求，'
              '不提供可执行交易计划。等待有充分价格依据、收益风险更合适的机会；'
              '不会为提高盈亏比而拉远止盈或缩紧止损。' if chinese else
              '**HOLD — no action.** The evidence-backed targets do not meet the minimum reward/risk requirement. '
              'No executable plan is offered. Wait for a better supported reward/risk opportunity; '
              'do not stretch targets or tighten stops just to improve the ratio.')
    return dict(answer=answer, facts=[], tradePlans=[], recommendation='HOLD',
                qualityReason='COPILOT_OUTPUT_PLAN_QUALITY', executionAuthority=False)


class PlanProposal(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(pattern=r'^[A-Za-z][A-Za-z0-9_]{0,31}$')
    side: Literal['buy', 'sell']
    trigger: Literal['immediate', 'close_break', 'close_break_retest']
    entryFact: str
    stopFact: str
    targetFacts: list[str] = Field(min_length=1, max_length=4)


async def prepare_existing_plans(complete, source, context, *, request_id):
    """Structure an archived answer against its original facts, without reanalysis."""
    from .contracts import canonical
    original=source['result']
    schema=dict(type='object',additionalProperties=False,required=['tradePlans'],properties={
        'tradePlans':dict(type='array',maxItems=4,items=PlanProposal.model_json_schema())})
    schema['properties']['tradePlans']['items']['properties']['trigger']['enum'] = sorted(CONDITIONAL_TRIGGERS)
    output=await complete(prompt=canonical(dict(task='Extract executable conditional plans from this archived Copilot answer. Do not change the answer, levels or conditions. Return an empty list for unsupported/discretionary conditions. close_break means a completed candle closes beyond the entry level; close_break_retest additionally requires a later completed candle to touch the level and close on the breakout side. Reference only the supplied fact IDs. Never infer immediate readiness from archived prose. This is preparation, not permission to execute.',
        question=source['input']['text'],answer=original['answer'],facts=original.get('facts',[]),outputSchema=schema)),
        request_id=request_id,response_schema=schema,purpose='copilot.plan.prepare')
    if not isinstance(output,dict):
        raise CopilotError('COPILOT_OUTPUT_PLAN_INVALID',502)
    try:
        plans=resolve_plans(output.get('tradePlans'),original.get('facts',[]),context)
        if any(plan['trigger'] not in CONDITIONAL_TRIGGERS for plan in plans):
            raise CopilotError('COPILOT_OUTPUT_PLAN_INVALID',502)
    except CopilotError as error:
        if error.code != 'COPILOT_OUTPUT_PLAN_QUALITY':
            raise
        return dict(original, **quality_hold_answer(source['input']['text']),
                    preparedFrom=source['id'],originQuestion=source['input']['text'])
    return dict(original, tradePlans=plans, recommendation='CONDITIONAL' if plans else 'HOLD',
                preparedFrom=source['id'], originQuestion=source['input']['text'], executionAuthority=False)


def require_immediate_entry_evidence(fact, context, symbol):
    sources = fact["sources"]
    if fact["operation"] != "value" or len(sources) != 1 or sources[0]["pointer"] != "/price":
        raise ValueError("immediate entry requires a directly observed native price")
    part = next(item for item in context["parts"] if item["id"] == sources[0]["evidenceRef"])
    quote = part["data"]
    raw_stamp = quote["timestamp"]
    if not isinstance(raw_stamp, str):
        raise ValueError("native price timestamp missing")
    stamp = datetime.fromisoformat(raw_stamp.replace("Z", "+00:00"))
    age = numeric(quote["sourceAgeSeconds"])
    if (part["kind"] != "market.price" or part["source"] != "market-data"
            or part.get("nativePath") != "/market/price/latest"
            or quote.get("symbol") != symbol or stamp.tzinfo is None
            or not 0 <= age <= MAX_IMMEDIATE_CAPTURE_PRICE_AGE
            or numeric(quote["price"]) != numeric(fact["value"])):
        raise ValueError("immediate entry requires a fresh matching native price at capture")


def resolve_plans(proposals, facts, context, *, minimum_reward_risk=MINIMUM_RECOMMENDATION_REWARD_RISK):
    if not isinstance(proposals, list) or len(proposals) > 4:
        raise CopilotError('COPILOT_OUTPUT_PLAN_INVALID', 502)
    found, identities = [], set()
    values = {fact['id']: fact for fact in facts}
    try:
        if not minimum_reward_risk.is_finite() or minimum_reward_risk <= 0:
            raise ValueError('invalid minimum reward/risk')
        for raw in proposals:
            plan = PlanProposal.model_validate(raw)
            if plan.id in identities:
                raise ValueError('duplicate plan')
            identities.add(plan.id)
            refs = [plan.entryFact, plan.stopFact, *plan.targetFacts]
            prices = []
            for ref in refs:
                fact = values[ref]
                # A timestamp, volume, identifier or percentage is not a price.
                if fact['operation'] not in {'value', 'sum', 'difference'} or not all(
                    source['pointer'].rsplit('/', 1)[-1].lower() in {
                        'open', 'high', 'low', 'close', 'last', 'price', 'bid', 'ask',
                        'last_price', 'lastprice', 'midprice', 'mid_price'}
                    for source in fact['sources']):
                    raise ValueError('price evidence required')
                prices.append(numeric(fact['value']))
            entry, stop, *targets = prices
            direction = Decimal(1 if plan.side == 'buy' else -1)
            if any(value <= 0 for value in prices) or (entry-stop)*direction <= 0 or any((target-entry)*direction <= 0 for target in targets):
                raise ValueError('invalid price ordering')
            risk = (entry-stop)*direction
            if any((target-entry)*direction < risk*minimum_reward_risk for target in targets):
                raise CopilotError('COPILOT_OUTPUT_PLAN_QUALITY', 502)
            scope = (context or {}).get('scope') or {}
            symbol, timeframe = scope.get('instrument'), scope.get('timeframe')
            from ati_shared_sdk.common.workflow_timeframes import require_fixed_bar_timeframe_seconds
            require_fixed_bar_timeframe_seconds(timeframe)
            if not isinstance(symbol, str) or not symbol.strip():
                raise ValueError('symbol required')
            symbol = symbol.strip().upper()
            if plan.trigger == "immediate":
                require_immediate_entry_evidence(values[plan.entryFact], context, symbol)
            found.append(dict(plan.model_dump(), symbol=symbol, timeframe=timeframe,
                entryPrice=str(entry), stopLossPrice=str(stop), takeProfitPrices=[str(value) for value in targets]))
    except CopilotError:
        raise
    except (ValueError, TypeError, KeyError, ArithmeticError, StopIteration):
        raise CopilotError('COPILOT_OUTPUT_PLAN_INVALID', 502) from None
    return found


def confirmed_execution_plan(plan, *, stop=None, targets=None, first_quantity=None, quantity):
    """Validate explicit user prices without rewriting the frozen Copilot evidence."""
    result = dict(plan)
    if stop is not None:
        result['stopLossPrice'] = str(numeric(stop))
    if targets is not None:
        if not 1 <= len(targets) <= 2:
            raise ValueError('COPILOT_PLAN_PRICES_INVALID')
        result['takeProfitPrices'] = [str(numeric(price)) for price in targets]
    direction = Decimal(1 if plan['side']=='buy' else -1)
    entry, stop_value = numeric(plan['entryPrice']), numeric(result['stopLossPrice'])
    prices = [numeric(price) for price in result['takeProfitPrices']]
    if stop_value <= 0 or (entry-stop_value)*direction <= 0 or any(price<=0 or (price-entry)*direction<=0 for price in prices):
        raise ValueError('COPILOT_PLAN_PRICES_INVALID')
    if first_quantity is not None:
        if quantity <= 1 or not 0 < first_quantity < quantity or targets is None or len(prices)!=2 or (prices[1]-prices[0])*direction<=0:
            raise ValueError('COPILOT_PLAN_SPLIT_INVALID')
        from ati_shared_sdk.common.historical_runtime.quantities import executable_quantity
        try:
            executable_quantity(plan.get('symbol',''), first_quantity)
            executable_quantity(plan.get('symbol',''), quantity-first_quantity)
        except ValueError:
            raise ValueError('COPILOT_PLAN_SPLIT_INVALID') from None
        result['partialCloseQuantity'] = first_quantity
    elif targets is not None and len(prices)!=1:
        raise ValueError('COPILOT_PLAN_SPLIT_INVALID')
    return result


def plan_workflow(plan, *, identity, armed_at, expires_at, target_index, direct=False):
    """Emit one signal after explicit arming; reuse native state, Risk and EE."""
    if plan.get('trigger') == 'immediate' and not direct:
        raise ValueError('An immediate recommendation cannot become a conditional workflow')
    symbol, timeframe = plan['symbol'], plan['timeframe']
    level = float(plan['entryPrice'])
    stop, target = float(plan['stopLossPrice']), float(plan['takeProfitPrices'][1 if plan.get('partialCloseQuantity') else target_index])
    partial = plan.get('partialCloseQuantity')
    references = {'copilotStop':dict(type='constant',value=stop),'copilotTarget':dict(type='constant',value=target)}
    rules = [dict(ruleId='copilot-stop',layer='risk',semantic='hard_stop.reference_price',enabled=True,triggerParams=dict(mode='reference_price',reference='copilotStop')),
        dict(ruleId='copilot-target',layer='profit',semantic='take_profit.reference_price',enabled=True,triggerParams=dict(mode='reference_price',reference='copilotTarget'))]
    if partial:
        references['copilotPartialTarget'] = dict(type='constant',value=float(plan['takeProfitPrices'][0]))
        rules.append(dict(ruleId='copilot-partial-target',layer='profit',semantic='partial_take_profit.reference_price',enabled=True,
            triggerParams=dict(mode='reference_price',reference='copilotPartialTarget',closeQuantity=partial)))
    comparison, touch = ('>', '<=') if plan['side'] == 'buy' else ('<', '>=')
    touch_field = 'low' if plan['side'] == 'buy' else 'high'
    from ati_shared_sdk.common.workflow_timeframes import require_fixed_bar_timeframe_seconds
    interval = require_fixed_bar_timeframe_seconds(timeframe)
    start = datetime.fromtimestamp(math.ceil(armed_at), timezone.utc).isoformat()
    # Native bars are timestamped at open; eligibility is decided at close.
    end = datetime.fromtimestamp(math.floor(expires_at-interval), timezone.utc).isoformat()
    eligible = f'timestamp >= {start!r} and timestamp < {end!r}'
    # Direct plans use the explicit native command exactly once; background
    # bars keep protection alive but cannot produce an additional entry.
    breakout = 'False' if direct else f'{eligible} and close {comparison} {level!r}'
    transitions = [dict(id='break', **{'from':'WAIT', 'to':'RETEST' if plan['trigger']=='close_break_retest' else 'FIRED'}, when=breakout)]
    if plan['trigger'] == 'close_break_retest':
        transitions.append(dict(id='retest', **{'from':'RETEST', 'to':'FIRED'},
            when=f'{eligible} and {touch_field} {touch} {level!r} and close {comparison} {level!r}'))
    state = dict(version='feature_state_machine.v1', partitionBy=['symbol'], orderBy='timestamp',
        evaluation=dict(trigger='bar_close', transitionPolicy='first_match', assignments='simultaneous', nullConditionPolicy='false'),
        machines=[dict(id='plan', initialState='WAIT', variables={}, transitions=transitions)],
        exports={'planReady': "machine.plan.state == 'FIRED' and machine.plan.transitioned"})
    return dict(schemaVersion='strategy-studio-workflow.v3', workflowId='copilot-plan-'+identity,
        name='Copilot '+plan['side'].upper()+' '+symbol, entryWorkflow=True, specLayeringMode='strategy_v3',
        executionProfile=dict(mode='live', symbol=symbol, timeframe=timeframe, timezone='America/New_York'),
        workflowConfig=dict(evaluationMode='stateful_bar', stateful=True),
        runtimeSemanticsSpec={'schemaVersion':'runtime_semantics.v1','statefulFeatureRuntime':{}},
        dataSubscriptionSpec={'subscriptions':[dict(symbol=symbol, stream='bars', timeframe=timeframe, realtimeRequired=True)]},
        outputContract=dict(type='trade_signal_batch', publishable=True),
        runtimeSpecs=dict(riskSpec=dict(schemaVersion='strategy-risk-overlay.v3',rules=[]),
            eeSpec=dict(schemaVersion='strategy-exit-lifecycle.v3',rules=rules)),
        nodes=[dict(nodeId='bars',title='Bars',type='source.market_bars',config=dict(symbol=symbol,timeframe=timeframe,lookbackBars=2)),
            dict(nodeId='prices',title='Prices',type='feature.indicator_pack',config={'version':'indicator_pack.v2','features':[], 'derivedFeatures':{'planPrice':'close'}}),
            dict(nodeId='condition',title='Condition',type='feature.state_machine',config=state),
            dict(nodeId='decision',title='Plan',type='decision.signal_rule_engine',config=dict(version='signal_rule_engine.dsl.v2',direction='long_only' if plan['side']=='buy' else 'short_only',combine='all',
                entryRules=[dict(id='ready',left=dict(type='feature',ref='planReady'),operator='eq',right=dict(type='constant',value=True))],exitRules=[],
                signalTemplate=dict(entryPrice=dict(type='bar',field='close'),referenceLevels=references))),
            dict(nodeId='signals',title='Signal',type='execution.trade_signal_batch',config={})],
        edges=[dict(fromNodeId='bars',toNodeId='prices',toInputKey='bars',fromPath='$.data.bars'),
            dict(fromNodeId='prices',toNodeId='condition',toInputKey='features',fromPath='$'),
            dict(fromNodeId='condition',toNodeId='decision',toInputKey='features',fromPath='$'),
            dict(fromNodeId='decision',toNodeId='signals',toInputKey='decision',fromPath='$')],outputNodeId='signals')
