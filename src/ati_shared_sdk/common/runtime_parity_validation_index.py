"""Private complete-history validation indexes for large parity envelopes.

Public model fields and serialization remain unchanged. Small envelopes retain
in-memory validation; large envelopes do not allocate a second history of keys.
"""
from contextlib import contextmanager
from decimal import Decimal
import sqlite3
from tempfile import TemporaryDirectory
from .historical_runtime.event_rows import _event_temp_root
from .schemas.unified_runtime import UnifiedRuntimeContractError

INDEX_THRESHOLD = 256


def _key(value):
    return value.encode('utf-32-be', 'surrogatepass')


@contextmanager
def _database():
    with TemporaryDirectory(prefix='parity-validation-', dir=_event_temp_root()) as root:
        db = sqlite3.connect(root + '/index.sqlite')
        try:
            db.execute('PRAGMA cache_size=-2048')
            db.execute('PRAGMA temp_store=FILE')
            yield db
        finally:
            db.close()


def validate_cost_bindings(intents, observations, cost_profile_id):
    with _database() as db:
        db.execute('CREATE TABLE intents(command BLOB,client BLOB,instrument BLOB,side TEXT,quantity TEXT,PRIMARY KEY(command,client))')
        db.execute('CREATE TABLE seen(command BLOB,client BLOB,ordinal TEXT,PRIMARY KEY(command,client,ordinal))')
        db.execute('CREATE TABLE quantities(command BLOB,client BLOB,quantity TEXT,PRIMARY KEY(command,client))')
        for intent in intents:
            # Original dictionary semantics deliberately use the last pair.
            db.execute('INSERT OR REPLACE INTO intents VALUES(?,?,?,?,?)',(_key(intent.command_id),_key(intent.client_order_id),_key(intent.instrument_id),intent.side,intent.quantity_decimal))
        for observation in observations:
            key=(_key(observation.command_id),_key(observation.client_order_id))
            intent=db.execute('SELECT instrument,side,quantity FROM intents WHERE command=? AND client=?',key).fetchone()
            if intent is None:
                raise UnifiedRuntimeContractError('fillCostObservations require matching explicit OrderIntentV2')
            if observation.cost_profile_id != cost_profile_id:
                raise UnifiedRuntimeContractError('fillCostObservation costProfileId does not match EffectiveRuntimePlan')
            if _key(observation.instrument_id) != intent[0] or observation.side != intent[1]:
                raise UnifiedRuntimeContractError('fillCostObservation instrument/side does not match OrderIntentV2')
            fill_identity=(*key,hex(observation.fill_ordinal))
            if db.execute('SELECT 1 FROM seen WHERE command=? AND client=? AND ordinal=?',fill_identity).fetchone():
                raise UnifiedRuntimeContractError('fillCostObservations must be unique by command/client/fillOrdinal')
            db.execute('INSERT INTO seen VALUES(?,?,?)',fill_identity)
            prior=db.execute('SELECT quantity FROM quantities WHERE command=? AND client=?',key).fetchone()
            quantity=Decimal(prior[0] if prior else '0')+Decimal(observation.quantity_decimal)
            db.execute('INSERT OR REPLACE INTO quantities VALUES(?,?,?)',(*key,str(quantity)))
            if quantity > Decimal(intent[2]):
                raise UnifiedRuntimeContractError('fillCostObservation quantity exceeds OrderIntentV2 quantity')


def validate_intent_uniqueness(intents, *, basket):
    with _database() as db:
        db.execute('CREATE TABLE seen(kind INTEGER,identity BLOB,PRIMARY KEY(kind,identity))')
        for intent in intents:
            keys=(intent.intent_id,intent.command_id,intent.client_order_id)
            if not basket:
                keys+= (intent.strategy_intent_id,)
            for kind,key in enumerate(keys):
                if db.execute('SELECT 1 FROM seen WHERE kind=? AND identity=?',(kind,_key(key))).fetchone():
                    raise UnifiedRuntimeContractError('shadow input OrderIntentV2 identities must be unique')
                db.execute('INSERT INTO seen VALUES(?,?)',(kind,_key(key)))
