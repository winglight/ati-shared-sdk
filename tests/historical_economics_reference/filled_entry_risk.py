"""Historical adapters share SDK fill identity, pending capacity and date keys."""
from collections.abc import Mapping
from ati_shared_sdk.common.filled_entry_budget import FilledEntryBudget as FilledEntryBudget,trading_day_key
from ati_shared_sdk.common.risk_runtime import evaluate_runtime_risk_rule


def trading_timezone(execution,symbol=None):
    # Historical daily-limit buckets have always been UTC. Exchange session
    # timezone is a different contract; only an explicit daily override changes it.
    return getattr(execution,"tradingTimezone",None) or "UTC"



def daily_rules(risk_spec):
    return [r for r in (risk_spec.get("rules") or {}).get("preEntry",[])
            if isinstance(r,Mapping) and r.get("enabled") is not False
            and (r.get("type") or r.get("ruleType"))=="daily_trade_limit"]


def limit(risk_spec):
    values=[float((r.get("params") or {}).get("maxTradesPerDay",0)) for r in daily_rules(risk_spec)]
    return min((v for v in values if v>0),default=0)


def evaluate_entry_budget(risk_spec,signal,budget,*,timestamp=None,exclude_order_id=None):
    signal={**dict(signal),"timestamp":timestamp or signal.get("timestamp")}
    day=trading_day_key(signal["timestamp"],timezone_name=budget.timezone_name)
    pending={day:budget.reserved_count(exclude_order_id=exclude_order_id)} if day else {}
    return [evaluate_runtime_risk_rule(r,scope="preEntry",signal=signal,trade_count_by_day=budget.counts(),
            runtime_context={"tradingTimezone":budget.timezone_name,"reservedEntryCountsByDay":pending})
            for r in daily_rules(risk_spec)]

