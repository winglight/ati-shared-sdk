import asyncio
import time
import pytest
from ati_shared_sdk.common.copilot_assessments import AssessmentPolicy,AssessmentError,NativeAssessmentGate,digest


class Store:
    def __init__(self,mode):self.value=AssessmentPolicy(mode=mode);self.rows={};self.results={};self.notices=[];self.reads=0
    async def policy(self):self.reads+=1;return self.value
    async def register(self,role,event_type,subject_id,asset,payload,*,binding=None):
        key=digest([role,event_type,subject_id]);version=digest(payload)
        if key in self.rows and self.rows[key]['subject_version']!=version:raise AssessmentError('COPILOT_ASSESSMENT_SUBJECT_CHANGED')
        from ati_shared_sdk.common.copilot_assessments import canonical
        row=self.rows.setdefault(key,dict(event_id=key,source_role=role,event_type=event_type,subject_id=subject_id,subject_version=version,asset_class=asset,state='ACTIVE',payload_json=canonical(payload)))
        return row
    async def subject(self,key):return self.rows[key]
    async def provider_version(self):return 'fixture-encrypted-config-digest'
    async def assessment(self,event,version,revision):return self.results.get((event,version,revision))
    async def notice(self,key,code):self.notices.append(code)
    async def retire(self,key,code):self.rows[key]['state']='RETIRED';self.notices.append(code)


@pytest.mark.parametrize('mode',['OFF','ADVISORY','REQUIRED'])
def test_optional_mode_and_protection_matrix(mode):
    async def check():
        store=Store(mode);calls=[]
        async def evaluate(subject,policy):
            calls.append(subject['event_id'])
            store.results[subject['event_id'],subject['subject_version'],policy.revision]=dict(id='fixture',event_id=subject['event_id'],policy_revision=policy.revision,state='COMPLETED',result='PASS',expires_at=time.time()+30,provider_version=await store.provider_version())
        async def validate(row):return True
        gate=NativeAssessmentGate(store,'orders',evaluate,validate)
        for action in ['reduce','close','cancel','protect']:
            assert await gate.admit('STOCK',action,{},reducing=True) is None
            await gate.validate('STOCK',action,{},None,reducing=True)
        assert store.reads==0 and calls==[],'Protection must not touch any optional dependency'
        payload={'symbol':'fixture','quantity':'1'}
        receipt=await gate.admit('STOCK','native-intent',payload)
        if mode=='REQUIRED':assert receipt and len(calls)==1;await gate.validate('STOCK','native-intent',payload,receipt)
        elif mode=='ADVISORY':await asyncio.gather(*gate.tasks);assert len(calls)==1 and receipt is None
        else:assert calls==[] and receipt is None
        await gate.close()
    asyncio.run(check())


@pytest.mark.parametrize('result',['REVIEW','BLOCK','UNKNOWN'])
def test_required_never_accepts_non_pass_or_client_result(result):
    async def check():
        store=Store('REQUIRED')
        async def evaluate(subject,policy):
            store.results[subject['event_id'],subject['subject_version'],policy.revision]=dict(state='COMPLETED',result=result)
            return {'result':'PASS','executionAuthority':True}
        gate=NativeAssessmentGate(store,'risk',evaluate,lambda row:None)
        with pytest.raises(AssessmentError,match='COPILOT_ASSESSMENT_'+result):await gate.admit('OPTIONS','native-opening',{})
    asyncio.run(check())


def test_final_validation_rechecks_policy_subject_and_provider_and_advisory_failure_never_blocks():
    async def check():
        store=Store('OFF')
        async def unavailable(*args):raise RuntimeError('fixture provider is unavailable')
        gate=NativeAssessmentGate(store,'orders',unavailable,unavailable)
        receipt=await gate.admit('STOCK','original',{})
        store.value=AssessmentPolicy(mode='REQUIRED',revision=1)
        with pytest.raises(AssessmentError,match='COPILOT_ASSESSMENT_NOT_READY'):await gate.validate('STOCK','original',{},receipt)
        store.value=AssessmentPolicy(mode='ADVISORY',revision=2)
        assert await gate.admit('STOCK','advisory',{}) is None
        await asyncio.gather(*gate.tasks)
        assert store.notices==['COPILOT_ASSESSMENT_ADVISORY_UNAVAILABLE']
        await gate.close()
    asyncio.run(check())


@pytest.mark.parametrize('change,code',[('payload','SUBJECT_CHANGED'),('provider','PROVIDER_CHANGED'),('expiry','EXPIRED'),('policy','POLICY_CHANGED'),('retired','SUBJECT_RETIRED')])
def test_approved_assessment_cannot_survive_material_changes(change,code):
    async def check():
        store=Store('REQUIRED');payload={'symbol':'fixture','quantity':'1','limit':'100'}
        async def evaluate(subject,policy):
            store.results[subject['event_id'],subject['subject_version'],policy.revision]=dict(id='fixture',event_id=subject['event_id'],policy_revision=policy.revision,state='COMPLETED',result='PASS',expires_at=time.time()+30,provider_version=await store.provider_version())
        async def valid(row):return True
        gate=NativeAssessmentGate(store,'orders',evaluate,valid)
        receipt=await gate.admit('STOCK','native-intent',payload)
        if change=='payload':payload={**payload,'quantity':'2'}
        if change=='provider':receipt['provider_version']='old-fixture-digest'
        if change=='expiry':receipt['expires_at']=time.time()-1
        if change=='policy':store.value=store.value.model_copy(update={'revision':1})
        if change=='retired':await store.retire(receipt['event_id'],'fixture-cancelled')
        with pytest.raises(AssessmentError,match='COPILOT_ASSESSMENT_'+code):await gate.validate('STOCK','native-intent',payload,receipt)
    asyncio.run(check())
