"""Test graph from the actual registered catalog. No embedded algorithm DSL."""
from copy import deepcopy
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition

def computation(name,params=None,outputs=None,version='1.0.0',id=None):
 item=next(x for x in INDICATOR_REGISTRY.catalog()if x['name']==name and x['version']==version)
 c=deepcopy(item['defaultInstance']);c['id']=id or name
 c['parameters'].update(params or {})
 c['outputs'].update(outputs or {})
 return c

def core_graph():
 nodes=[{'nodeId':'boundary','type':'feature.indicator_pack','title':'Confirmed feature boundary','config':{}}];edges=[];last='boundary'
 def add(n,name,params=None,outputs=None):
  nonlocal last
  nodes.append({'nodeId':n,'type':'feature.computation_transform','title':n,'config':{'version':'computation_transform.v1','computations':[computation(name,params,outputs)]}})
  edges.append({'fromNodeId':last,'toNodeId':n,'toInputKey':'features','fromPath':'$'});last=n
 add('structure','structure_break');add('range','range_zone');add('idm','post_break_inducement');add('volume','volume_availability')
 add('trend','sweep_confirmation',{'channel':'trend'},{'confirmation':'trendConfirmation'})
 add('reversal','sweep_confirmation',{'channel':'reversal','mode':'internal_break','windowBars':10,'againstStructure':True,'requireZone':True},{'confirmation':'reversalConfirmation'})
 add('arbitration','priority_signal_arbitration');add('targets','hypothetical_targets')
 nodes.insert(0,{'nodeId':'bars','type':'source.market_bars','title':'Bars','config':{'symbol':'TEST','timeframe':'5m','lookbackBars':200}})
 edges.insert(0,{'fromNodeId':'bars','toNodeId':'boundary','toInputKey':'bars','fromPath':'$'})
 return StrategyStudioWorkflowDefinition.model_validate({'workflowId':'tradeiq-registered-core-test','name':'TradeIQ typed core','nodes':nodes,'edges':edges,'outputNodeId':last})

def full_graph():
 """Main-timeframe core with explicit synthetic period input authority in tests.

 HTF direction is a supplied prior-closed feature here; actual ASOF is separate.
 """
 nodes=[{'nodeId':'boundary','type':'feature.indicator_pack','title':'Closed bar source boundary','config':{}}];edges=[];last='boundary'
 def add(n,name,params=None,outputs=None,version='1.0.0'):
  nonlocal last
  nodes.append({'nodeId':n,'type':'feature.computation_transform','title':n,'config':{'version':'computation_transform.v1','computations':[computation(name,params,outputs,version)]}})
  edges.append({'fromNodeId':last,'toNodeId':n,'toInputKey':'features','fromPath':'$'});last=n
 sessions=[{'name':n,'start':a,'end':b,'enabled':on}for n,a,b,on in [('Asia','20:00','00:00',True),('London','02:00','05:00',True),('New York','07:00','10:00',True),('NY PM','13:30','16:00',False)]]
 add('sessions','session_extrema',{'timezone':'America/New_York','sessions':sessions},{'events':'sessionEvents'})
 add('day','period_extrema',{'periodColumn':'syntheticDayIdentity','highKind':'PDH','lowKind':'PDL','eventsField':'sessionEvents'},{'events':'dayEvents'})
 add('week','period_extrema',{'periodColumn':'syntheticWeekIdentity','highKind':'PWH','lowKind':'PWL','eventsField':'dayEvents'},{'events':'weekEvents'})
 add('swing','pivot_high_low',{'leftBars':5,'rightBars':5,'emitEvents':True,'eventsField':'weekEvents'},{'events':'levelEvents','pivotHigh':'swingHigh','pivotLow':'swingLow','pivotHighOriginBarIndex':'swingHighOrigin','pivotLowOriginBarIndex':'swingLowOrigin'},'2.0.0')
 nodes.append({'nodeId':'pool','type':'feature.state_machine','title':'Liquidity state owner','config':{'version':'feature_state_machine.registered.v1','programRef':{'name':'liquidity_level_lifecycle','version':'1.0.0'},'parameters':{}}});edges.append({'fromNodeId':last,'toNodeId':'pool','toInputKey':'features','fromPath':'$'});last='pool'
 add('structure_pivots','pivot_high_low',{'leftBars':10,'rightBars':10},{'pivotHigh':'structurePivotHigh','pivotLow':'structurePivotLow','pivotHighOriginBarIndex':'structureHighOrigin','pivotLowOriginBarIndex':'structureLowOrigin','events':'unusedStructureEvents'},'2.0.0')
 add('internal_pivots','pivot_high_low',{'leftBars':3,'rightBars':3},{'pivotHigh':'internalPivotHigh','pivotLow':'internalPivotLow','pivotHighOriginBarIndex':'internalHighOrigin','pivotLowOriginBarIndex':'internalLowOrigin','events':'unusedInternalEvents'},'2.0.0')
 core=core_graph()
 for node in core.nodes[2:]:nodes.append(node.model_dump(by_alias=True))
 edges.append({'fromNodeId':last,'toNodeId':'structure','toInputKey':'features','fromPath':'$'})
 edges += [e.model_dump(by_alias=True)for e in core.edges if e.from_node_id not in ('boundary','bars')]
 nodes.insert(0,{'nodeId':'bars','type':'source.market_bars','title':'Bars','config':{'symbol':'TEST','timeframe':'5m','lookbackBars':200}})
 edges.insert(0,{'fromNodeId':'bars','toNodeId':'boundary','toInputKey':'bars','fromPath':'$'})
 return StrategyStudioWorkflowDefinition.model_validate({'workflowId':'tradeiq-typed-main-test','runtimeSemanticsSpec':{'statefulFeatureRuntime':{}},'runtimeSpecs':{'riskSpec':{'enabled':True},'eeSpec':{'enabled':True}},'name':'TradeIQ typed main','nodes':nodes,'edges':edges,'outputNodeId':'targets'})

def multi_timeframe_graph():
 w=full_graph().model_dump(by_alias=True)
 w['workflowId']='tradeiq-typed-mtf-test'
 w['nodes'] += [
  {'nodeId':'daily_bars','type':'source.market_bars','title':'Daily closed source','config':{'symbol':'TEST','timeframe':'1d','lookbackBars':60}},
  {'nodeId':'daily_ema','type':'feature.indicator_pack','title':'Daily EMA','config':{'version':'indicator_pack.v3','computations':[computation('ema',{'length':50},{'value':'dailyEma'})]}},
  {'nodeId':'daily_direction','type':'feature.computation_transform','title':'Prior closed direction','config':{'version':'computation_transform.v1','computations':[computation('relative_comparison',{'referenceField':'dailyEma','equalPolicy':'negative','nullPolicy':'negative'},{'relativeDirection':'higherTimeframeDirection'})]}},
  {'nodeId':'asof','type':'feature.asof_join','title':'Prior closed daily context','config':{'version':'feature_asof_join.v1','leftTime':'end','rightTime':'end','direction':'backward','requireClosed':True,'partitionBy':['symbol'],'allowExactMatches':False,'prefixByTimeframe':True,'prefixLeading':'tf_','prefixSeparator':'__','missingMatchPolicy':'null'}},
 ]
 for e in w['edges']:
  if e['fromNodeId']=='boundary' and e['toNodeId']=='sessions':e['fromNodeId']='asof'
 w['edges'] += [
  {'fromNodeId':'daily_bars','toNodeId':'daily_ema','toInputKey':'bars','fromPath':'$'},
  {'fromNodeId':'daily_ema','toNodeId':'daily_direction','toInputKey':'features','fromPath':'$'},
  {'fromNodeId':'boundary','toNodeId':'asof','toInputKey':'primary','fromPath':'$'},
  {'fromNodeId':'daily_direction','toNodeId':'asof','toInputKey':'contextFeatures','fromPath':'$'},
 ]
 for n in w['nodes']:
  if n['nodeId']=='arbitration':n['config']['computations'][0]['parameters']['htfDirectionField']='tf_1d__higherTimeframeDirection'
 return StrategyStudioWorkflowDefinition.model_validate(w)

def executable_source_graph():
 """Same typed graph with actual existing indicator producers at source boundary.

 Calendar identities are source metadata, not invented inside the Workflow.
 """
 w=multi_timeframe_graph().model_dump(by_alias=True)
 for n in w['nodes']:
  if n['nodeId']=='boundary':
   avg=computation('sma',{'length':20},{'value':'volumeAverage'});avg['inputs']['source']['ref']='bar.volume'
   n['config']={'version':'indicator_pack.v3','computations':[computation('atr',{'length':14},{'value':'atr'}),avg,computation('ema',{'length':200},{'value':'ema200'})]}
 return StrategyStudioWorkflowDefinition.model_validate(w)
