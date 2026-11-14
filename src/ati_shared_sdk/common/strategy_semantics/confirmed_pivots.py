"""Causally confirmed rightmost-tie pivots, with isolated bounded history."""
from .level_events import _config,_checkpoint,_bar
from .liquidity_pool_reducer import _number,_integer
CONFIG_SPEC={
 'leftBars':{'type':'integer','default':5,'minimum':1,'maximum':10000},
 'rightBars':{'type':'integer','default':5,'minimum':1,'maximum':10000},
 'emitEvents':{'type':'boolean','default':False},
 'sourceClass':{'type':'integer','default':0,'minimum':0,'maximum':1000000},
 'highKind':{'type':'string','default':'BSL'},'lowKind':{'type':'string','default':'SSL'},
}
OUTPUTS=('pivotHigh','pivotLow','pivotHighOriginBarIndex','pivotLowOriginBarIndex','levelEvents')


def scan_confirmed_pivots(rows,config,checkpoint=None):
    config=_config(config,CONFIG_SPEC);cp=_checkpoint('confirmed_pivots.v2',config,checkpoint);result=[]
    left,right=config['leftBars'],config['rightBars'];width=left+right+1
    for row in rows:
        key,stamp,index,high,low,events,data=_bar(row,cp['partitions'])
        if data is None:data=[]
        if not isinstance(data,list) or len(data)!=min(index,width-1):raise ValueError('invalid pivot history')
        for offset,item in enumerate(data):
            if not isinstance(item,dict) or set(item)!={'index','high','low'}:raise ValueError('invalid pivot history row')
            _integer(item['index'],'pivot history index',0,index-1)
            if item['index']!=index-len(data)+offset:raise ValueError('noncontiguous pivot history')
            item['high'],item['low']=_number(item['high'],'high'),_number(item['low'],'low')
            if item['high']<item['low']:raise ValueError('invalid pivot range')
        data.append({'index':index,'high':high,'low':low})
        ph=pl=hi_origin=lo_origin=None
        if len(data)==width:
            center=data[left];older=data[:left];newer=data[left+1:]
            if all(center['high']>=x['high'] for x in older) and all(center['high']>x['high'] for x in newer):ph,hi_origin=center['high'],center['index']
            if all(center['low']<=x['low'] for x in older) and all(center['low']<x['low'] for x in newer):pl,lo_origin=center['low'],center['index']
            data=data[1:]
        if config['emitEvents']:
            if ph is not None:events.append({'level':ph,'originBarIndex':hi_origin,'side':1,'sourceClass':config['sourceClass'],'kind':config['highKind']})
            if pl is not None:events.append({'level':pl,'originBarIndex':lo_origin,'side':-1,'sourceClass':config['sourceClass'],'kind':config['lowKind']})
        cp['partitions'][key]={'timestamp':stamp.isoformat(),'index':index,'data':data}
        result.append({**row,'barIndex':index,'pivotHigh':ph,'pivotLow':pl,'pivotHighOriginBarIndex':hi_origin,'pivotLowOriginBarIndex':lo_origin,'levelEvents':events})
    return result,cp
