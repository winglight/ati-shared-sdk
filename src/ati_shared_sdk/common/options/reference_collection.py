"""Environment-injected acquisition/cache for low frequency research inputs.

No Studio/Local service address or credential is known by this module. Callers
provide their own provider credentials, Redis client and cache namespace.
"""
import asyncio
import json
import math
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
from pydantic import Field, model_validator
from .account_evidence import EvidenceModel, account_key
from .canonical import decimal_string, digest, utc_datetime, utc_string
from .errors import OptionDomainError, require
from .models import ExecutionTarget
from .reference_inputs import OptionReferenceInput

NY = ZoneInfo('America/New_York')
SOURCES = dict(RATES='https://markets.newyorkfed.org/api/rates/secured/sofr/last/1.json',
    DIVIDENDS='https://data.alpaca.markets/v1/corporate-actions',
    TRADING_CALENDAR='https://www.cboe.com/about/hours/us-options/')
ASSUMPTIONS = ['SOFR_FLAT_RESEARCH_ACT365F', 'CURRENTLY_ANNOUNCED_CASH_DIVIDENDS',
    'SPY_QQQ_CBOE_SESSION_FROM_PROVIDER_CALENDAR']


class LocalReferenceQuery(EvidenceModel):
    context: ExecutionTarget
    underlying: str = Field(pattern='^(SPY|QQQ)$')
    through: str = Field(pattern=r'^\d{4}-\d{2}-\d{2}$')

    @model_validator(mode='after')
    def valid_date(self):
        date.fromisoformat(self.through)
        return self


class LocalReferenceEvidence(EvidenceModel):
    query: LocalReferenceQuery
    documents: list[OptionReferenceInput] = Field(min_length=3, max_length=3)
    provenance: dict
    observed_at: str
    content_hash: str
    execution_authority: bool = False

    @model_validator(mode='after')
    def verify(self):
        require(not self.execution_authority and {d.dataset_kind for d in self.documents} == set(SOURCES),
            'MODEL_INPUT_MISSING', 'All three research references are required.')
        require(self.provenance.get('environment') == 'local', 'MODEL_INPUT_SOURCE_MISMATCH',
            'Local model references must be collected in the Local environment.')
        for d in self.documents:
            require(d.provider_connection_id == self.query.context.profile_id and
                d.entitlement_scope == account_key(self.query.context) and d.underlying == self.query.underlying and
                d.checked_at <= utc_datetime(self.observed_at),
                'MODEL_INPUT_SOURCE_MISMATCH', 'Reference response changed the local account, symbol or receipt time.')
        require(self.content_hash == digest(self.model_dump(mode='json', by_alias=True, exclude={'content_hash'})),
            'CONTENT_HASH_CONFLICT', 'Reference response changed.')
        return self


class ResearchReferenceCollector:
    def __init__(self, redis, *, namespace, headers, trading_base, connection_revision,
                 client_factory=httpx.AsyncClient, clock=lambda: datetime.now(timezone.utc)):
        require(namespace in {'local:options:reference-source', 'cloud:studio-md:reference-source'},
            'REFERENCE_CACHE_SCOPE_INVALID', 'An explicit environment cache namespace is required.')
        require(trading_base.rstrip('/').removesuffix('/v2') in
            {'https://paper-api.alpaca.markets', 'https://api.alpaca.markets'},
            'REFERENCE_SOURCE_INVALID', 'Reference calendar must use the configured Alpaca provider.')
        self.redis, self.namespace, self.headers = redis, namespace, headers
        self.base = trading_base.rstrip('/').removesuffix('/v2')
        self.revision, self.client_factory, self.clock = connection_revision, client_factory, clock
        self.locks = {}

    async def _cached(self, client, scope, kind, url, params, ttl, *, private=True):
        key = self.namespace + ':' + digest([self.revision, scope, kind, url, params])
        # One collector is shared by the service; this coalesces concurrent
        # workspace/model requests without blocking its event loop.
        lock = self.locks.setdefault(key, asyncio.Lock())
        async with lock:
            raw = await asyncio.to_thread(self.redis.get, key)
            if raw:
                record = json.loads(raw)
                if record['hash'] == digest(record['payload']) and utc_datetime(record['received_at']) <= self.clock():
                    return record
            payloads, raw_pages, seen = [], [], set()
            query = dict(params)
            for _ in range(100):
                try:
                    response = await client.get(url, params=query, headers=self.headers if private else {})
                    response.raise_for_status()
                    require(len(response.content) <= 8 * 1024 * 1024, 'REFERENCE_SOURCE_INVALID', 'Reference response is too large.')
                    # Preserve provider decimal digits; model canonical JSON
                    # deliberately rejects binary floating-point values.
                    payload = json.loads(response.content, parse_float=str)
                    raw_pages.append(response.text)
                    require(sum(len(p) for p in raw_pages) <= 16 * 1024 * 1024,
                        'REFERENCE_SOURCE_INVALID', 'Reference pages exceed the acquisition bound.')
                except (httpx.HTTPError, ValueError) as exc:
                    if isinstance(exc, OptionDomainError): raise
                    raise OptionDomainError('REFERENCE_SOURCE_UNAVAILABLE', 'Research reference source could not be read.', status=503) from exc
                payloads.append(payload)
                token = payload.get('next_page_token') if isinstance(payload, dict) else None
                if not token: break
                require(kind == 'DIVIDENDS' and isinstance(token, str) and token not in seen,
                    'REFERENCE_PAGINATION_INVALID', 'Reference pagination is cyclic or unsupported.')
                seen.add(token); query['page_token'] = token
            else:
                raise OptionDomainError('REFERENCE_PAGINATION_INVALID', 'Reference pagination exceeded its bound.')
            record = dict(payload=payloads, hash=digest(payloads), raw_pages=raw_pages,
                raw_content_hash=digest(raw_pages), received_at=utc_string(self.clock()))
            # Raw receipts are independently addressable; TTL controls refresh,
            # never rewrites the time the source was actually received.
            await asyncio.to_thread(self.redis.set, self.namespace + ':raw:' + record['hash'], json.dumps(record), ex=2592000)
            await asyncio.to_thread(self.redis.set, key, json.dumps(record), ex=ttl)
            return record

    async def collect(self, connection_id, scope, underlying, through):
        now = self.clock(); start_day = now.astimezone(NY).date()
        through = date.fromisoformat(str(through))
        require(underlying in {'SPY', 'QQQ'} and start_day <= through <= start_day + timedelta(days=365),
            'REFERENCE_RANGE_INVALID', 'Research references need a current window of at most 366 dates.')
        start = datetime.combine(start_day, time.min, NY)
        end = datetime.combine(through + timedelta(days=1), time.min, NY) - timedelta(microseconds=1)
        bounds = dict(start=str(start_day), end=str(through))
        scope_key = [connection_id, scope]
        async with self.client_factory(timeout=15, follow_redirects=False, trust_env=False) as client:
            rate, dividends, calendar = await asyncio.gather(
                self._cached(client, scope_key, 'RATES', SOURCES['RATES'], {}, 86400, private=False),
                self._cached(client, scope_key, 'DIVIDENDS', SOURCES['DIVIDENDS'],
                    dict(bounds, start=str(start_day - timedelta(days=366)), symbols=underlying,
                        types='cash_dividend', data_quality='all', limit=1000), 86400),
                self._cached(client, scope_key, 'TRADING_CALENDAR', self.base + '/v2/calendar', bounds, 604800))
        try:
            rates = rate['payload'][0]['refRates']
            r = rates[0]; effective = datetime.combine(date.fromisoformat(r['effectiveDate']), time.min, NY)
            require(r.get('type') == 'SOFR' and effective <= now and now - effective <= timedelta(days=10),
                'RATE_INPUT_STALE', 'SOFR observation is unavailable, future dated or too old.')
            percentage = Decimal(str(r['percentRate']))
            require(percentage.is_finite() and -10 < percentage < 100, 'RATE_INPUT_INVALID', 'Invalid SOFR percent rate.')
            zero = decimal_string(Decimal(str(math.log1p(float(percentage) / 100 / 360) * 365)).quantize(Decimal('0.000000000001')))
            native_sessions = calendar['payload'][0]
            require(isinstance(native_sessions, list) and bool(native_sessions),
                'MODEL_CALENDAR_MISSING', 'Provider returned no covered sessions.')
            by_day = {d['date']: d for d in native_sessions}
            require(len(by_day) == len(native_sessions) and all(str(start_day) <= day <= str(through) for day in by_day),
                'MODEL_CALENDAR_INVALID', 'Calendar contains duplicate or out-of-window dates.')
            sessions = []
            for offset in range((through - start_day).days + 1):
                day = start_day + timedelta(days=offset); native = by_day.get(str(day))
                session = dict(trade_date=str(day), closed=native is None)
                if native:
                    opened = datetime.combine(day, time.fromisoformat(native['open']), NY)
                    closed = datetime.combine(day, time.fromisoformat(native['close']), NY)
                    # Normal SPY/QQQ ETF options trade until 16:15. A provider
                    # early close is retained conservatively, never extended.
                    if closed.time() == time(16): closed += timedelta(minutes=15)
                    session.update(open_at=utc_string(opened), option_last_trade_at=utc_string(closed))
                sessions.append(session)
            events = []
            for page in dividends['payload']:
                require(isinstance(page.get('corporate_actions'), dict), 'DIVIDEND_COVERAGE_UNKNOWN', 'Corporate action response is incomplete.')
                for d in page['corporate_actions'].get('cash_dividends', []):
                    require(d.get('symbol') == underlying, 'MODEL_INPUT_SOURCE_MISMATCH', 'Dividend belongs to another symbol.')
                    ex = datetime.combine(date.fromisoformat(d['ex_date']), time(9,30), NY)
                    # The endpoint filters process_date, not ex_date. Include
                    # earlier announcements, then select by the actual ex date.
                    if not start <= ex <= end: continue
                    # Receipt time proves availability, not announcement time.
                    # Earlier ex dates cannot be backfilled as known-at inputs.
                    received = utc_datetime(dividends['received_at'])
                    if ex <= now: continue
                    require(received <= ex, 'DIVIDEND_COVERAGE_UNKNOWN', 'Future dividend was received after its ex date.')
                    events.append(dict(ex_at=utc_string(ex), announced_at=utc_string(received),
                        amount=decimal_string(Decimal(str(d['rate']))), currency=d.get('currency', 'USD')))
            documents = []
            receipts = dict(RATES=rate, DIVIDENDS=dividends, TRADING_CALENDAR=calendar)
            for kind, receipt in receipts.items():
                body = dict(schema='option.reference-input/v1', provider_connection_id=connection_id, entitlement_scope=scope,
                    dataset_kind=kind, underlying=underlying, source_url=SOURCES[kind],
                    source_revision='RESEARCH-v1-' + digest([kind, receipt['hash'], receipt['received_at'], bounds])[:48],
                    checked_at=receipt['received_at'], valid_from=utc_string(start), valid_to=utc_string(end), coverage_complete=True)
                body['research_assumptions'] = [ASSUMPTIONS[list(SOURCES).index(kind)]]
                if kind == 'RATES': body.update(rate_as_of=utc_string(effective), compounding='CONTINUOUS', day_count='ACT_365F',
                    rate_points=[dict(tenor_seconds=366*86400, zero_rate=zero)])
                elif kind == 'DIVIDENDS': body.update(dividends=events)
                else: body.update(sessions=sessions)
                documents.append(OptionReferenceInput.model_validate(body).model_dump(mode='json', by_alias=True))
            return dict(documents=documents, provenance=dict(collector_version='research-reference/v1',
                assumptions=ASSUMPTIONS, calibrated_zero_curve=False, dividend_basis='AS_RECEIVED_ANNOUNCEMENTS',
                raw_receipts={k:dict(content_hash=v['raw_content_hash'], normalized_hash=v['hash'], received_at=v['received_at']) for k,v in receipts.items()},
                environment=self.namespace.split(':')[0], research_only=True, execution_authority=False))
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            if isinstance(exc, OptionDomainError): raise
            raise OptionDomainError('REFERENCE_SOURCE_INVALID', 'Provider references do not match the expected source contract.') from exc
