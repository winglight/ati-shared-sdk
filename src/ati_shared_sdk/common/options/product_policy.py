"""Product expiry preserves retained financial evidence and risk-reducing controls.

This is an admission classifier, never a substitute for native ownership, CAS,
risk, action-specific schemas or the Broker's final decision. Unknown operations
require the product; paths are exact segments so research cannot alias recovery.
"""
import re

BASE='/options-api/v1/'
STATUS_READS = frozenset({
    'workbench/source-events',
    'workbench/notifications',
    'workbench/notifications/events',
    'workbench/review/monthly',
})
# Observations needed to inspect owned exposure and recover original receipts.
RETAINED_GET=re.compile(r'^(?:execution-context|accounts/current(?:/(?:snapshot|limits))?|events|notifications(?:/[^/]+)?|audit(?:/[^/]+)?|calendar(?:/[^/]+)?|performance(?:/.*)?|operations(?:/.*)?|direct/(?:orders|order-list|order-events)(?:/.*)?|workbench/(?:orders|trades|execution-intents)(?:/.*)?|rounds(?:/.*)?|controls/[^/]+|grants/[^/]+|baskets(?:/[^/]+(?:/(?:rounds|writer|control-commands/[^/]+|fees/pending|calendar|execution|lifecycle)(?:/.*)?)?)?)$')
RECOVERY_POST=re.compile(r'^(?:baskets/[^/]+/stop|rounds/[^/]+/(?:cancel|close|emergency-close|tighten|recover-connection|retire-unsent|delivery-close|lifecycle-review/allocate)|baskets/[^/]+/fees/allocate|direct/orders/[^/]+/cancel|notifications/(?:read-all|[^/]+/read))$')


def requires_product(method,path,body=None):
    if not path.startswith(BASE):
        return True
    path=path[len(BASE):]
    if any(part in {'','.','..'} for part in path.split('/')):
        return True
    if method=='GET':
        return path not in STATUS_READS and not RETAINED_GET.fullmatch(path)
    if method=='POST':
        # START on this exact endpoint is classified again by the native owner
        # using the persisted intent kind. A caller's claimed kind is ignored.
        if re.fullmatch(r'workbench/trades/[^/]+/intents/[^/]+',path):
            return False
        if re.fullmatch(r'workbench/trades/[^/]+/intents',path):
            return not (isinstance(body,dict) and body.get('kind')=='EXIT')
        if RECOVERY_POST.fullmatch(path):
            return False
        if re.fullmatch(r'direct/orders/[^/]+/controls',path):
            return not (isinstance(body,dict) and body.get('action') in {'CLOSE','REPRICE_CLOSE','CANCEL_CLOSE','EXIT_PRICES','TRAIL_MODE'})
    return True
