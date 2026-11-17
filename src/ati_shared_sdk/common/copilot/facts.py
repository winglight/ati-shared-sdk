"""Resolve numeric claims against frozen native evidence, never model arithmetic."""
from decimal import Decimal,InvalidOperation,localcontext,ROUND_HALF_UP
import re
from .contracts import CopilotError

MARKER=re.compile(r'\{\{fact:([A-Za-z][A-Za-z0-9_]{0,31})\}\}')


def display_value(value,operation,sources):
    if operation=='value':
        key=sources[0]['pointer'].rsplit('/',1)[-1]
        key=re.sub(r'([a-z0-9])([A-Z])',r'\1_\2',key).lower()
        if key in {'id','ref','hash','version','timestamp','time','date','code','script','expression','command'} or key.endswith(('_id','_ref','_hash','_version','_timestamp','_time','_code','_script')):
            return str(value) if value is not None else 'null'
    raw=str(value)
    suffix='%' if operation=='percent_change' else ''
    number=raw[:-1] if suffix and raw.endswith('%') else raw
    if isinstance(value,bool) or not re.fullmatch(r'[+-]?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?',number):
        return raw if value is not None else 'null'
    decimal=Decimal(number)
    if not decimal.is_finite() or decimal and abs(decimal.adjusted())>48:return raw
    with localcontext() as context:
        context.prec=max(28,len(decimal.as_tuple().digits),decimal.adjusted()+3)+4
        rounded=decimal.quantize(Decimal('0.01'),rounding=ROUND_HALF_UP)
    return format(abs(rounded) if rounded.is_zero() else rounded,'.2f')+suffix


def pointer(value,path):
    if not isinstance(path,str) or len(path)>256 or not path.startswith('/') or len(path.split('/'))>13:
        raise ValueError()
    for raw in path.split('/')[1:]:
        key=raw.replace('~1','/').replace('~0','~')
        if isinstance(value,list):
            if not re.fullmatch(r'0|[1-9][0-9]{0,3}',key):raise ValueError()
            value=value[int(key)]
        elif isinstance(value,dict):value=value[key]
        else:raise ValueError()
    if isinstance(value,(dict,list)) or isinstance(value,str) and len(value)>400:raise ValueError()
    return value


def numeric(value):
    if isinstance(value,bool) or not isinstance(value,(str,int,float)):raise ValueError()
    number=Decimal(str(value))
    if not number.is_finite() or number and abs(number.adjusted())>24:raise ValueError()
    return number


def resolve_facts(result,context):
    values=result.get('facts',[])
    if not isinstance(values,list) or len(values)>30:raise CopilotError('COPILOT_OUTPUT_FACT_INVALID',502)
    parts={part['id']:part for part in context['parts']};facts={}
    try:
        for fact in values:
            if not isinstance(fact,dict):raise ValueError()
            identity,label=fact.get('id'),fact.get('label')
            if (not isinstance(identity,str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,31}',identity) or identity in facts
                or not isinstance(label,str) or not 1<=len(label)<=80 or re.search(r'[0-9]',label)):raise ValueError()
            sources=fact.get('sources')
            operation=fact.get('operation','value')
            if not isinstance(sources,list) or len(sources)!=(1 if operation=='value' else 2):raise ValueError()
            resolved=[];refs=[]
            for source in sources:
                if not isinstance(source,dict) or set(source)!={'evidenceRef','pointer'}:raise ValueError()
                part=parts[source['evidenceRef']]
                resolved.append(pointer(part['data'],source['pointer']));refs.append(source['evidenceRef'])
            if operation=='value':value=resolved[0]
            else:
                left,right=map(numeric,resolved)
                with localcontext() as precision:
                    precision.prec=28
                    if operation=='difference':number=left-right
                    elif operation=='sum':number=left+right
                    elif operation=='ratio':number=left/right
                    elif operation=='percent_change':number=(left/right-1)*100
                    else:raise ValueError()
                    if not number.is_finite() or number and abs(number.adjusted())>48:raise ValueError()
                    value=format(number.normalize(),'f')+('%' if operation=='percent_change' else '')
            display=display_value(value,operation,sources)
            facts[identity]=dict(id=identity,label=label,value=value,display=display,operation=operation,sources=sources,evidenceRefs=sorted(set(refs)))
        answer=result['answer']
        for identity in MARKER.findall(answer):
            if identity not in facts:raise ValueError()
        # Raw numeric literals must not bypass fact resolution. Numbered list
        # markers are structure; selected chart timeframe is a user reference.
        unchecked=MARKER.sub('',answer)
        unchecked=re.sub(r'(?m)^\s*(?:[1-9]|1[0-9]|20)[.、)]\s+','',unchecked)
        timeframe=context.get('scope',{}).get('timeframe')
        if isinstance(timeframe,str):unchecked=unchecked.replace(timeframe,'')
        if re.search(r'[0-9]',unchecked):raise CopilotError('COPILOT_OUTPUT_NUMERIC_EVIDENCE_REQUIRED',502)
        if '{{fact:' in MARKER.sub('',answer):raise ValueError()
        answer=MARKER.sub(lambda match:facts[match[1]]['display'],answer)
        refs=sorted(set(ref for fact in facts.values() for ref in fact['evidenceRefs']))
        return dict(answer=answer,facts=list(facts.values()),evidenceRefs=refs)
    except CopilotError:raise
    except (ValueError,TypeError,KeyError,IndexError,InvalidOperation,ArithmeticError):
        raise CopilotError('COPILOT_OUTPUT_FACT_INVALID',502) from None
