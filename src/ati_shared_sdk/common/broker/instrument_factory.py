"""Build economic queries; native routing and SDK construction belong to adapters."""
from collections.abc import Mapping
from .instrument_query import BrokerContract
from .contract_builder import (ContractDefaults,ContractParams,ContractBuildResult,INDEX_FUTURE_SYMBOLS,
    infer_security_type,normalize_contract_local_symbol,infer_future_expiry,_coerce_reference_date,
    _contract_month_token,_build_index_future_local_symbol)


class BrokerContractFactory:
    def __init__(self,defaults=None):
        self.defaults=defaults or ContractDefaults()

    def build(self,params):
        symbol=str(params.symbol or '').strip().upper()
        if not symbol:
            raise ValueError('symbol must not be empty')
        metadata=params.metadata if isinstance(params.metadata,Mapping) else {}
        sec_type=infer_security_type(symbol,params.sec_type,metadata)
        def value(name,*aliases):
            explicit=getattr(params,name)
            if explicit is not None and explicit!='':
                return explicit
            return next((metadata[key] for key in aliases if metadata.get(key) is not None and metadata[key]!=''),None)
        family={'STK':'stock','FUT':'future','IND':'index','INDEX':'index','CASH':'forex','FX':'forex'}.get(sec_type,'stock')
        exchange=value('exchange','exchange','primaryExchange') or getattr(self.defaults,family+'_exchange')
        currency=value('currency','currency') or getattr(self.defaults,family+'_currency')
        local=normalize_contract_local_symbol(value('local_symbol','local_symbol','localSymbol'))
        expiry=value('last_trade_date_or_contract_month','lastTradeDateOrContractMonth','expiry','last_trade_date','lastTradeDate','contract_month','contractMonth')
        if sec_type=='FUT':
            expiry=expiry or infer_future_expiry(symbol,metadata,local_symbol=local,
                today=_coerce_reference_date(metadata.get('reference_date') or metadata.get('today')))
            if symbol in INDEX_FUTURE_SYMBOLS and expiry:
                month=_contract_month_token(str(expiry))
                if month:
                    local=_build_index_future_local_symbol(symbol,month) or local
        fields=dict(symbol=symbol,secType={'FX':'CASH','IOPT':'OPT','FUTOPT':'FOP','INDEX':'IND'}.get(sec_type,sec_type))
        if exchange:fields['exchange']=str(exchange).upper()
        if currency:fields['currency']=str(currency).upper()
        if local:fields['localSymbol']=local
        if expiry:fields['lastTradeDateOrContractMonth']=str(expiry)
        for name,wire,aliases in [
            ('primary_exchange','primaryExchange',('primary_exchange','primaryExchange')),
            ('trading_class','tradingClass',('trading_class','tradingClass')),
            ('multiplier','multiplier',('multiplier',)),('include_expired','includeExpired',('includeExpired','include_expired')),
            ('strike','strike',('strike',)),('right','right',('right',)),
            ('sec_id_type','secIdType',('secIdType','sec_id_type')),('sec_id','secId',('secId','sec_id')),
            ('con_id','conId',('conId','con_id','contract_id'))]:
            item=value(name,*aliases)
            if item is not None:fields[wire]=item
        if fields['secType']=='CASH' and len(symbol)==6:
            fields.update(symbol=symbol[:3],currency=symbol[3:])
            currency=fields['currency']
        return ContractBuildResult(BrokerContract(fields),exchange,currency,local,sec_type)
