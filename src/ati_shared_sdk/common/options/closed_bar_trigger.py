"""Closed native bars confirm a breakout; open/future bars never enter the test."""
from datetime import timedelta

from .canonical import decimal_value as D, utc_datetime
from .errors import require
from .underlying_market import protective_underlying_price


def closed_bar_deadline(spec, evidence, *, now):
    trigger=spec.entry_policy.closed_bar_trigger
    require(trigger is not None and evidence is not None,'CLOSED_BAR_EVIDENCE_REQUIRED','T04 requires independently collected native stock bars.')
    require(evidence.context==spec.execution_target and evidence.underlying==spec.legs[0].contract.underlying
        and evidence.timeframe==trigger.timeframe and evidence.source==spec.execution_target.broker+':native_stock_market'
        and utc_datetime(evidence.observed_at)<=now,
        'CLOSED_BAR_SCOPE_CHANGED','Breakout bars must retain their exact native source, instrument and timeframe.')
    step=timedelta(minutes=int(trigger.timeframe.removesuffix('Min')))
    closed=[bar for bar in evidence.bars if utc_datetime(bar.time)+step<=now]
    selected=closed[-(trigger.confirmation_bars+1):]
    require(len(selected)==trigger.confirmation_bars+1,'CLOSED_BAR_EVIDENCE_REQUIRED','Breakout requires a predecessor and every declared completed confirmation bar.')
    times=[utc_datetime(bar.time) for bar in selected]
    require(all(b-a==step for a,b in zip(times,times[1:]))
        and times[1]>=utc_datetime(spec.entry_policy.valid_from),
        'CLOSED_BAR_GAP','Confirmation bars must be contiguous and inside the confirmed entry validity.')
    expiry=times[-1]+2*step
    require(now<expiry,'CLOSED_BAR_STALE','Wait for the latest completed confirmation bars.')
    return selected,expiry


def check_closed_breakout(spec,evidence,underlying,market,*,now):
    selected,expiry=closed_bar_deadline(spec,evidence,now=now)
    trigger=spec.entry_policy.closed_bar_trigger
    up=trigger.direction=='AT_OR_ABOVE';level=D(trigger.level)
    previous=D(selected[0].close)
    confirmed=[D(bar.close) for bar in selected[1:]]
    spot=D(protective_underlying_price(underlying,spec,market,now))
    met=(previous<=level and all(price>level for price in confirmed) and spot>level) if up else (
        previous>=level and all(price<level for price in confirmed) and spot<level)
    require(met,'ENTRY_BREAKOUT_NOT_CONFIRMED','Completed bars and the current stock quote have not confirmed the frozen breakout.')
    return expiry
