"""Native-owned optional assessment admission. This never grants trade authority.

Policy and immutable native event subjects live in the trading database. The
browser cannot supply policy, source, an approval result, or a native event.
Only covered new risk is gated. Reduction/protection returns before any optional
storage, network, product or model dependency is touched.
"""
import asyncio
from contextlib import suppress
import hashlib
import json
import logging
import time
from typing import Literal
from uuid import uuid4
from pydantic import BaseModel,ConfigDict,Field,field_validator
from ati_shared_sdk.database import BaseRepository

LOGGER=logging.getLogger(__name__)


def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False)
def digest(value):return hashlib.sha256(canonical(value).encode()).hexdigest()
def subject_version(payload):
    # The native intent is immutable. Owner evidence is frozen independently
    # and compared by its native materialVersion when fresh admission is read.
    return digest({key:value for key,value in payload.items() if key!='ownerEvidence'})


class AssessmentError(ValueError):
    def __init__(self,code):self.code=code;super().__init__(code)


class AssessmentPolicy(BaseModel):
    model_config=ConfigDict(extra='forbid',populate_by_name=True)
    mode:Literal['OFF','ADVISORY','REQUIRED']='OFF'
    assets:list[Literal['STOCK','FUTURE','OPTIONS','CRYPTO']]=Field(default_factory=lambda:['STOCK','FUTURE','OPTIONS','CRYPTO'],min_length=1,max_length=4)
    timeout_seconds:int=Field(default=20,ge=1,le=45,alias='timeoutSeconds')
    ttl_seconds:int=Field(default=60,ge=5,le=120,alias='ttlSeconds')
    revision:int=Field(default=0,ge=0)

    @field_validator('assets')
    @classmethod
    def distinct(cls,value):
        if len(set(value))!=len(value):raise ValueError('Duplicate asset class')
        return sorted(value)


SCHEMA=(
'''CREATE TABLE IF NOT EXISTS native_copilot_subjects (
 event_id CHAR(64) PRIMARY KEY,source_role VARCHAR(16) NOT NULL,
 event_type VARCHAR(24) NOT NULL,subject_id VARCHAR(191) NOT NULL,
 subject_version CHAR(64) NOT NULL,asset_class VARCHAR(16) NOT NULL,
 payload_json LONGTEXT NOT NULL,state VARCHAR(24) NOT NULL,source_binding_json TEXT,
 notice_code VARCHAR(100),created_at DOUBLE NOT NULL,updated_at DOUBLE NOT NULL)''',
'''CREATE TABLE IF NOT EXISTS copilot_assessments (
 id CHAR(32) PRIMARY KEY,event_id CHAR(64) NOT NULL,subject_version CHAR(64) NOT NULL,
 policy_revision BIGINT NOT NULL,owner CHAR(64) NOT NULL,binding_json TEXT NOT NULL,
 state VARCHAR(24) NOT NULL,result VARCHAR(16),result_json LONGTEXT,
 evidence_json LONGTEXT,provider_version CHAR(64),provider_revision BIGINT,
 created_at DOUBLE NOT NULL,expires_at DOUBLE,
 UNIQUE KEY assessment_native_event(event_id,subject_version,policy_revision),
 FOREIGN KEY(event_id) REFERENCES native_copilot_subjects(event_id))''',)


class AssessmentRepository(BaseRepository):
    POLICY_KEY='copilot.assessment.policy.v1'

    async def ensure_schema(self):
        for sql in SCHEMA:await self.execute(sql)
        await self.execute('ALTER TABLE native_copilot_subjects ADD COLUMN IF NOT EXISTS source_binding_json TEXT')
        await self.execute('ALTER TABLE copilot_assessments ADD COLUMN IF NOT EXISTS policy_mode VARCHAR(16)')

    async def policy(self):
        row=await self.fetch_one('SELECT config_value FROM config WHERE config_key=?',(self.POLICY_KEY,))
        try:return AssessmentPolicy.model_validate_json(row['config_value']) if row else AssessmentPolicy()
        except ValueError:raise AssessmentError('COPILOT_ASSESSMENT_POLICY_INVALID') from None

    async def save_policy(self,value,expected_revision):
        row=await self.fetch_one('SELECT config_value FROM config WHERE config_key=?',(self.POLICY_KEY,))
        prior=row['config_value'] if row else None
        current=AssessmentPolicy.model_validate_json(prior) if prior else AssessmentPolicy()
        if current.revision!=expected_revision:raise AssessmentError('COPILOT_ASSESSMENT_POLICY_CONFLICT')
        saved=value.model_copy(update={'revision':current.revision+1})
        if prior is None:
            changed=await self.execute('INSERT IGNORE INTO config(config_key,config_value,description) VALUES (?,?,?)',
                (self.POLICY_KEY,saved.model_dump_json(by_alias=True),'Native optional AI assessment policy; saving never executes a trade'))
        else:
            changed=await self.execute('UPDATE config SET config_value=? WHERE config_key=? AND config_value=?',
                (saved.model_dump_json(by_alias=True),self.POLICY_KEY,prior))
        if changed.rowcount!=1:raise AssessmentError('COPILOT_ASSESSMENT_POLICY_CONFLICT')
        return saved

    async def provider_version(self):
        # Hash encrypted bytes, never decrypt or expose model credentials here.
        for key in ('ai.provider.v2','strategy_spec.local_llm_provider.v1'):
            row=await self.fetch_one('SELECT config_value FROM config WHERE config_key=?',(key,))
            if row and row.get('config_value'):
                raw=row['config_value'];raw=raw if isinstance(raw,bytes) else str(raw).encode()
                return hashlib.sha256(raw).hexdigest()
        return None

    async def register(self,role,event_type,subject_id,asset,payload,*,binding=None):
        if role not in {'orders','risk'} or event_type not in {'ORDER_INTENT','ORDER_EVENT','POSITION_EVENT'}:
            raise AssessmentError('COPILOT_ASSESSMENT_SOURCE_INVALID')
        if not isinstance(subject_id,str) or not 1<=len(subject_id)<=191 or len(canonical(payload).encode())>64000:
            raise AssessmentError('COPILOT_ASSESSMENT_SUBJECT_INVALID')
        identity=digest([role,event_type,subject_id]);version=subject_version(payload);now=time.time()
        await self.execute("INSERT IGNORE INTO native_copilot_subjects(event_id,source_role,event_type,subject_id,subject_version,asset_class,payload_json,state,source_binding_json,notice_code,created_at,updated_at) VALUES (?,?,?,?,?,?,?,'ACTIVE',?,NULL,?,?)",
            (identity,role,event_type,subject_id,version,asset,canonical(payload),canonical(binding) if binding else None,now,now))
        row=await self.subject(identity)
        if row['subject_version']!=version:raise AssessmentError('COPILOT_ASSESSMENT_SUBJECT_CHANGED')
        if row.get('source_binding_json')!=(canonical(binding) if binding else None):raise AssessmentError('COPILOT_ASSESSMENT_BINDING_CHANGED')
        if row['state']!='ACTIVE':raise AssessmentError('COPILOT_ASSESSMENT_SUBJECT_RETIRED')
        return row

    async def subject(self,identity):
        row=await self.fetch_one('SELECT * FROM native_copilot_subjects WHERE event_id=?',(identity,))
        if row is None:raise AssessmentError('COPILOT_ASSESSMENT_SUBJECT_NOT_FOUND')
        return row

    async def retire(self,identity,code):
        await self.execute("UPDATE native_copilot_subjects SET state='RETIRED',notice_code=?,updated_at=? WHERE event_id=?",(code,time.time(),identity))

    async def notice(self,identity,code):
        await self.execute('UPDATE native_copilot_subjects SET notice_code=?,updated_at=? WHERE event_id=?',(code,time.time(),identity))

    async def assessment(self,event_id,version,revision):
        return await self.fetch_one('SELECT * FROM copilot_assessments WHERE event_id=? AND subject_version=? AND policy_revision=?',(event_id,version,revision))

    async def claim(self,subject,policy,owner,binding):
        identity=uuid4().hex
        changed=await self.execute("INSERT IGNORE INTO copilot_assessments(id,event_id,subject_version,policy_revision,owner,binding_json,state,created_at,policy_mode) VALUES (?,?,?,?,?,?,'RUNNING',?,?)",
            (identity,subject['event_id'],subject['subject_version'],policy.revision,owner,canonical(binding),time.time(),policy.mode))
        return await self.assessment(subject['event_id'],subject['subject_version'],policy.revision),changed.rowcount==1


    async def order_results(self,order_id,command_id=None):
        rows=await self.fetch_all("""SELECT s.event_id,s.event_type,s.subject_id,s.notice_code,s.created_at,
            a.id,a.policy_revision,a.policy_mode,a.state,a.result,a.result_json,a.provider_revision
            FROM native_copilot_subjects s LEFT JOIN copilot_assessments a ON a.event_id=s.event_id
            WHERE (s.subject_id=? OR JSON_UNQUOTE(JSON_EXTRACT(s.payload_json,'$.orderId'))=? OR JSON_UNQUOTE(JSON_EXTRACT(s.payload_json,'$.orderReference'))=?)
            ORDER BY s.created_at DESC,a.created_at DESC LIMIT 50""",(command_id or '',str(order_id),command_id or ''))
        return [dict(eventId=row['event_id'],eventType=row['event_type'],subjectId=row['subject_id'],
            assessmentId=row.get('id'),mode=row.get('policy_mode'),policyRevision=row.get('policy_revision'),
            state=row.get('state') or 'NOT_EVALUATED',noticeCode=row.get('notice_code'),createdAt=row['created_at'],
            result=json.loads(row['result_json']) if row.get('result_json') else None,executionAuthority=False) for row in rows]


class NativeAssessmentGate:
    """Injected by the native owner, never selected by an HTTP source field."""
    def __init__(self,repository,role,request_evaluation,validate_evaluation,*,binding_reader=None):
        if role not in {'orders','risk'}:raise ValueError('Native owner role required')
        self.repository,self.role=repository,role
        self.request_evaluation,self.validate_evaluation=request_evaluation,validate_evaluation
        self.binding_reader=binding_reader
        self.tasks=set()

    async def covers(self,asset,*,required=False):
        policy=await self.repository.policy()
        return asset in policy.assets and (policy.mode=='REQUIRED' if required else policy.mode!='OFF')

    async def admit(self,asset,subject_id,payload,*,reducing=False,event_type='ORDER_INTENT',defer_advisory=False):
        if reducing:return None
        if asset not in {'STOCK','FUTURE','OPTIONS','CRYPTO'}:raise AssessmentError('COPILOT_ASSESSMENT_ASSET_INVALID')
        policy=await self.repository.policy()
        if policy.mode=='OFF' or asset not in policy.assets:return None
        try:
            binding=await self.binding_reader() if self.binding_reader else None
            subject=await self.repository.register(self.role,event_type,subject_id,asset,payload,binding=binding)
        except AssessmentError:
            if policy.mode=='ADVISORY' or event_type!='ORDER_INTENT':return None
            raise
        except Exception:
            if policy.mode=='ADVISORY' or event_type!='ORDER_INTENT':return None
            raise AssessmentError('COPILOT_ASSESSMENT_STORAGE_UNAVAILABLE') from None
        if policy.mode=='REQUIRED' and event_type=='ORDER_INTENT':self._material(subject,payload)
        LOGGER.info('copilot.assessment.requested',extra={'copilot.event_id':subject['event_id'],'copilot.subject_id':subject_id,'copilot.mode':policy.mode,'copilot.event_type':event_type})
        if policy.mode=='ADVISORY' and defer_advisory and event_type=='ORDER_INTENT':return None
        if policy.mode=='ADVISORY' or event_type!='ORDER_INTENT':
            if len(self.tasks)>=16:
                await self.repository.notice(subject['event_id'],'COPILOT_ASSESSMENT_BACKPRESSURE');return None
            task=asyncio.create_task(self._advisory(subject,policy));self.tasks.add(task);task.add_done_callback(self.tasks.discard)
            return None
        try:
            async with asyncio.timeout(policy.timeout_seconds):
                await self.request_evaluation(subject,policy)
                receipt=await self._checked(subject,policy)
                if not await self.validate_evaluation(receipt):raise AssessmentError('COPILOT_ASSESSMENT_EVIDENCE_CHANGED')
                return receipt
        except asyncio.TimeoutError:
            await self.repository.retire(subject['event_id'],'COPILOT_ASSESSMENT_TIMEOUT')
            raise AssessmentError('COPILOT_ASSESSMENT_TIMEOUT') from None
        except AssessmentError:raise
        except Exception:raise AssessmentError('COPILOT_ASSESSMENT_UNAVAILABLE') from None

    async def _advisory(self,subject,policy):
        try:
            async with asyncio.timeout(policy.timeout_seconds):await self.request_evaluation(subject,policy)
        except asyncio.CancelledError:raise
        except Exception:
            with suppress(Exception):await self.repository.notice(subject['event_id'],'COPILOT_ASSESSMENT_ADVISORY_UNAVAILABLE')

    async def _checked(self,subject,policy):
        row=await self.repository.assessment(subject['event_id'],subject['subject_version'],policy.revision)
        if row is None or row['state']!='COMPLETED':raise AssessmentError('COPILOT_ASSESSMENT_NOT_READY')
        if row['result']!='PASS':raise AssessmentError('COPILOT_ASSESSMENT_'+str(row['result'] or 'UNKNOWN'))
        if not row.get('expires_at') or row['expires_at']<=time.time():raise AssessmentError('COPILOT_ASSESSMENT_EXPIRED')
        if not row.get('provider_version') or row['provider_version']!=await self.repository.provider_version():raise AssessmentError('COPILOT_ASSESSMENT_PROVIDER_CHANGED')
        if (await self.repository.subject(subject['event_id']))['state']!='ACTIVE':raise AssessmentError('COPILOT_ASSESSMENT_SUBJECT_RETIRED')
        return row

    async def retained(self,asset,subject_id,payload):
        """Claim/send recovery reads the original opinion, never reruns inference."""
        policy=await self.repository.policy()
        if policy.mode!='REQUIRED' or asset not in policy.assets:return None
        subject=await self.repository.subject(digest([self.role,'ORDER_INTENT',subject_id]))
        if subject['asset_class']!=asset or subject['subject_version']!=subject_version(payload):raise AssessmentError('COPILOT_ASSESSMENT_SUBJECT_CHANGED')
        self._material(subject,payload)
        return await self._checked(subject,policy)

    @staticmethod
    def _material(subject,payload):
        prior=json.loads(subject['payload_json']).get('ownerEvidence')
        current=payload.get('ownerEvidence')
        if prior is not None and (not isinstance(current,dict) or not prior.get('materialVersion') or prior['materialVersion']!=current.get('materialVersion')):
            raise AssessmentError('COPILOT_ASSESSMENT_EVIDENCE_CHANGED')

    async def validate(self,asset,subject_id,payload,receipt,*,reducing=False):
        if reducing:return
        if asset not in {'STOCK','FUTURE','OPTIONS','CRYPTO'}:raise AssessmentError('COPILOT_ASSESSMENT_ASSET_INVALID')
        policy=await self.repository.policy()
        if policy.mode!='REQUIRED' or asset not in policy.assets:return
        if receipt is None:raise AssessmentError('COPILOT_ASSESSMENT_NOT_READY')
        subject=await self.repository.subject(receipt['event_id'])
        if (subject['source_role']!=self.role or subject['event_type']!='ORDER_INTENT' or subject['subject_id']!=subject_id
            or subject['asset_class']!=asset or subject['subject_version']!=subject_version(payload)):
            raise AssessmentError('COPILOT_ASSESSMENT_SUBJECT_CHANGED')
        self._material(subject,payload)
        if policy.revision!=receipt['policy_revision']:raise AssessmentError('COPILOT_ASSESSMENT_POLICY_CHANGED')
        current=await self._checked(subject,policy)
        try:
            async with asyncio.timeout(min(5,policy.timeout_seconds)):
                if not await self.validate_evaluation(current):raise AssessmentError('COPILOT_ASSESSMENT_EVIDENCE_CHANGED')
        except AssessmentError:raise
        except Exception:raise AssessmentError('COPILOT_ASSESSMENT_UNAVAILABLE') from None

    async def close(self):
        for task in self.tasks:task.cancel()
        await asyncio.gather(*self.tasks,return_exceptions=True)
        self.tasks.clear()


class NativeAssessmentClient:
    """Private owner credential, exact endpoints, no retries or model tools."""
    def __init__(self,resolve_url,token,*,transport=None):
        self.resolve_url,self.token,self.transport=resolve_url,token,transport

    async def _post(self,path,body):
        import httpx
        import re
        if not self.token:raise AssessmentError('COPILOT_ASSESSMENT_SERVICE_AUTH_UNCONFIGURED')
        base=await self.resolve_url()
        if not base:raise AssessmentError('COPILOT_ASSESSMENT_UNAVAILABLE')
        async with httpx.AsyncClient(base_url=base,transport=self.transport,timeout=50,trust_env=False) as client:
            response=await client.post(path,headers={'Authorization':'Bearer '+self.token},json=body)
            if len(response.content)>128000:raise AssessmentError('COPILOT_ASSESSMENT_RESPONSE_INVALID')
            value=response.json()
            if response.status_code!=200:
                code=value.get('detail',{}).get('code') if isinstance(value,dict) and isinstance(value.get('detail'),dict) else None
                raise AssessmentError(code if isinstance(code,str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,99}',code) else 'COPILOT_ASSESSMENT_UNAVAILABLE')
            if not isinstance(value,dict):raise AssessmentError('COPILOT_ASSESSMENT_RESPONSE_INVALID')
            return value

    async def evaluate(self,subject,policy):
        return await self._post('/internal/copilot/assessments',dict(eventId=subject['event_id'],subjectVersion=subject['subject_version'],policyRevision=policy.revision))

    async def validate(self,receipt):
        import re
        if not isinstance(receipt.get('id'),str) or not re.fullmatch(r'[0-9a-f]{32}',receipt['id']):raise AssessmentError('COPILOT_ASSESSMENT_RESPONSE_INVALID')
        value=await self._post('/internal/copilot/assessments/'+receipt['id']+'/validate',dict(eventId=receipt['event_id'],subjectVersion=receipt['subject_version']))
        return value.get('valid') is True and value.get('executionAuthority') is False


def native_binding_reader():
    """Read only the installed Cloud binding; no broker readiness or selector."""
    from ati_shared_sdk.common.license_state import LocalLicenseManager
    manager=None
    async def read():
        nonlocal manager
        if manager is None:manager=await asyncio.to_thread(LocalLicenseManager.default)
        def current():
            manager.invalidate_state_cache();return manager.snapshot()
        state=await asyncio.to_thread(current);lease=state.get('runtime_lease') or {}
        binding=dict(installationId=state.get('install_id'),environmentId=state.get('environment_id'),tenantId=lease.get('tenant_id'),
            userId=lease.get('user_id'),leaseId=lease.get('cloud_lease_id'),bindingGeneration=lease.get('binding_generation'))
        if any(not isinstance(value,str) or not value for value in binding.values()):raise AssessmentError('PRODUCT_CLOUD_BINDING_REQUIRED')
        return binding
    return read
