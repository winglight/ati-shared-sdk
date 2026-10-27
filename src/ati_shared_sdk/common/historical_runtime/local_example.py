"""Create an explicitly synthetic offline smoke example; never market/performance evidence."""
from datetime import UTC, datetime, timedelta
from pathlib import Path
import argparse
import json
from ..market_data.local_files import write_native_bars


def create_example(directory):
    root=Path(directory)
    root.mkdir(parents=True,exist_ok=False)
    start=datetime(2025,1,2,14,30,tzinfo=UTC)
    context=start-timedelta(minutes=2500)
    workflow={
        'schemaVersion':'strategy-studio-workflow.v3','workflowId':'synthetic-local-smoke',
        'name':'Synthetic local smoke (not a strategy recommendation)',
        'executionProfile':{'mode':'backtest','symbol':'QQQ','timeframe':'5m','timezone':'America/New_York'},
        'workflowConfig':{'evaluationMode':'vectorized','stateful':False},
        'outputContract':{'type':'trade_signal_batch','publishable':False},
        'runtimeSpecs':{
            'riskSpec':{'schemaVersion':'strategy-risk-overlay.v3','rules':[]},
            'eeSpec':{'schemaVersion':'strategy-exit-lifecycle.v3','rules':[{
                'ruleId':'example-stop','layer':'risk','semantic':'hard_stop.atr_multiple','enabled':True,
                'triggerParams':{'atrPeriod':14,'mode':'atr_multiple','unit':'atr','value':1.5}}]}},
        'nodes':[
            {'nodeId':'bars','title':'Bars','type':'source.market_bars','config':{'symbol':'QQQ','timeframe':'5m','lookbackBars':20}},
            {'nodeId':'features','title':'Features','type':'feature.indicator_pack','config':{'hmaLen':4,'rsiLen':3,'adxLen':3,'adxSmooth':3,'version':'indicator_pack.v2'}},
            {'nodeId':'decision','title':'Decision','type':'decision.signal_rule_engine','config':{
                'version':'signal_rule_engine.dsl.v1','direction':'long_only','combine':'all',
                'entryRules':[{'id':'toy-close-above-open','left':{'type':'bar','field':'close'},'operator':'gt','right':{'type':'bar','field':'open'}}],'exitRules':[]}},
            {'nodeId':'signals','title':'Signals','type':'execution.trade_signal_batch','config':{}}],
        'edges':[
            {'fromNodeId':'bars','toNodeId':'features','toInputKey':'bars','fromPath':'$.data.bars'},
            {'fromNodeId':'features','toNodeId':'decision','toInputKey':'features','fromPath':'$'},
            {'fromNodeId':'decision','toNodeId':'signals','toInputKey':'decision','fromPath':'$'}],
        'outputNodeId':'signals'}
    execution={'initialCash':100000,'defaultQuantity':100,'commissionModel':'IBKR_DEFAULT',
               'feeProfileId':'fee_profile.ibkr_default.v1','fillModel':{'type':'next_bar_open'},
               'slippageModel':{'type':'fixed_ticks','ticks':1,'tickSize':.01},'flattenAtEnd':True}
    instrument={'symbol':'QQQ','assetClass':'etf','currency':'USD','pointValue':1,'tickSize':.01}
    for name,value in [('workflow',workflow),('execution',execution),('instrument',instrument)]:
        (root/(name+'.json')).write_text(json.dumps(value,indent=2),encoding='utf-8')
    rows=[{'timestamp':context+timedelta(minutes=5*i),'open':100,'high':102,'low':99,'close':101,'volume':100} for i in range(578)]
    write_native_bars(root/'data','QQQ','5m',rows,{'provider':'SYNTHETIC_TEST_ONLY','notPerformanceEvidence':True})
    window={'symbol':'QQQ','timeframe':'5m','start':start.isoformat(),'end':(start+timedelta(minutes=390)).isoformat(),'contextStart':context.isoformat()}
    (root/'window.json').write_text(json.dumps(window,indent=2),encoding='utf-8')
    return window


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--directory',required=True)
    args=parser.parse_args();print(json.dumps({'kind':'SYNTHETIC_TEST_ONLY','window':create_example(args.directory)}))


if __name__=='__main__':main()
