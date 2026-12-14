import pytest
from ati_shared_sdk.common.options.product_policy import requires_product

@pytest.mark.parametrize('method,path,body,required',[
 ('GET','execution-context',None,False),('GET','accounts/current/snapshot',None,False),
 ('GET','workbench/source-events',None,False),('GET','workbench/notifications',None,False),
 ('GET','workbench/notifications/events',None,False),
 ('GET','workbench/review/monthly',None,False),('POST','workbench/review/monthly',{},True),
 ('GET','workbench/review/monthly/research',None,True),
 ('GET','workbench/notifications/events/research',None,True),('POST','workbench/source-events',{},True),
 ('GET','workbench/chain',None,True),('GET','research/underlying-quotes',None,True),
 ('GET','research/chain',None,True),('POST','research/scan',{},True),
 ('POST','direct/orders',{},True),('POST','direct/preview',{},True),
 ('GET','direct/orders/a/history',None,False),('GET','rounds/r/execution',None,False),
 ('POST','direct/orders/a/cancel',{},False),('POST','rounds/r/close',{},False),
 ('POST','rounds/r/start',{},True),('POST','rounds/r/carry',{},True),
 ('POST','direct/orders/a/controls',{'action':'REPRICE'},True),
 ('POST','direct/orders/a/controls',{'action':'REPRICE_OPEN'},True),
 ('POST','direct/orders/a/controls',{'action':'REPRICE_CLOSE'},False),
 ('POST','direct/orders/a/controls',{'action':'CANCEL_CLOSE'},False),
 ('POST','direct/orders/a/controls',{'action':'CLOSE'},False),
 ('POST','direct/orders/a/controls',{'action':'EXIT_PRICES'},False),
 ('POST','direct/orders/a/controls',{'action':'close'},True),
 ('GET','direct/../research/chain',None,True),('GET','research/orders',None,True),
])
def test_recovery_is_narrow_and_never_grants_new_entry(method,path,body,required):
 assert requires_product(method,'/options-api/v1/'+path,body) is required
