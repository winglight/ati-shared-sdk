"""Run-owned external state for read-only parity replay; never live account state.

All orders and idempotency identities are retained. Public Pydantic state and
ordinary reducers keep their existing behavior. The private owner admits a
validated snapshot and permits only transactional copy-on-write transitions.
"""

import json
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from tempfile import TemporaryDirectory

from .historical_runtime.event_rows import _event_temp_root

_FIELDS = (
    "orders",
    "command_hashes",
    "processed_event_hashes",
    "processed_fill_hashes",
)


class _Overlay(Mapping):
    def __init__(self, base):
        self.base, self.changed = base, {}

    def __getitem__(self, key):
        return self.changed[key] if key in self.changed else self.base[key]

    def __iter__(self):
        yield from self.base
        yield from (key for key in self.changed if key not in self.base)

    def __len__(self):
        return len(self.base) + sum(key not in self.base for key in self.changed)

    def __setitem__(self, key, value):
        self.changed[key] = value


class _DiskMap(Mapping):
    def __init__(self, owner, field):
        self.owner, self.field = owner, field

    def __getitem__(self, key):
        row = self.owner.db.execute(
            "SELECT payload FROM evidence WHERE kind=? AND identity=?",
            (self.field, key),
        ).fetchone()
        if row is None:
            raise KeyError(key)
        return self.owner.decode(self.field, row[0])

    def __iter__(self):
        for row in self.owner.db.execute(
            "SELECT identity FROM evidence WHERE kind=? ORDER BY ordinal", (self.field,)
        ):
            yield row[0]

    def __len__(self):
        return self.owner.db.execute(
            "SELECT count(*) FROM evidence WHERE kind=?", (self.field,)
        ).fetchone()[0]

    def values(self):
        for row in self.owner.db.execute(
            "SELECT payload FROM evidence WHERE kind=? ORDER BY ordinal", (self.field,)
        ):
            yield self.owner.decode(self.field, row[0])


class _ProjectionRows(Sequence):
    def __init__(self, owner, field):
        self.owner, self.field = owner, field

    def __len__(self):
        return len(getattr(self.owner.state, self.field))

    def __iter__(self):
        if self.field == "orders":
            for row in self.owner.db.execute(
                "SELECT payload FROM evidence WHERE kind='orders' ORDER BY command,identity"
            ):
                o = self.owner.decode("orders", row[0])
                yield {
                    alias: getattr(o, name)
                    for alias, name in (
                        ("intentId", "intent_id"),
                        ("commandId", "command_id"),
                        ("clientOrderId", "client_order_id"),
                        ("side", "side"),
                        ("quantityDecimal", "quantity_decimal"),
                        ("filledQuantityDecimal", "filled_quantity_decimal"),
                        ("averageFillPriceDecimal", "average_fill_price_decimal"),
                        ("reduceOnly", "reduce_only"),
                        ("status", "status"),
                    )
                }
        else:
            for row in self.owner.db.execute(
                "SELECT identity FROM evidence WHERE kind=? ORDER BY identity",
                (self.field,),
            ):
                yield row[0]

    def __getitem__(self, index):
        if isinstance(index, slice):
            return list(self)[index]
        if index < 0:
            index += len(self)
        if index < 0:
            raise IndexError(index)
        for i, row in enumerate(self):
            if i == index:
                return row
        raise IndexError(index)


class _DiskState:
    def __init__(self, owner, scalars):
        self._owner, self._scalars = owner, scalars
        for field in _FIELDS:
            setattr(self, field, _DiskMap(owner, field))

    def __getattr__(self, key):
        return getattr(self._scalars, key)


class _Owner:
    def __init__(self, db, initial):
        from .single_asset_oms import SingleAssetPortfolioStateV1

        self.db = db
        db.execute(
            "CREATE TABLE evidence(kind TEXT, identity TEXT, ordinal INTEGER, command TEXT, payload TEXT, PRIMARY KEY(kind,identity)) WITHOUT ROWID"
        )
        db.execute("CREATE INDEX evidence_order ON evidence(kind,command,identity)")
        db.execute("CREATE INDEX evidence_insert ON evidence(kind,ordinal)")
        scalar = {k: v for k, v in initial.__dict__.items() if k not in _FIELDS}
        scalar = SingleAssetPortfolioStateV1.model_validate(scalar)
        self.state = _DiskState(self, scalar)
        for field in _FIELDS:
            for key, value in getattr(initial, field).items():
                self.put(field, key, value)
        db.commit()

    def decode(self, field, payload):
        if field == "orders":
            from .single_asset_oms import SingleAssetOmsOrderV1

            return SingleAssetOmsOrderV1.model_validate_json(payload)
        return json.loads(payload)

    def put(self, field, key, value):
        if not isinstance(key, str):
            raise TypeError("oms_disk_identity_requires_string")
        if field == "orders":
            from .single_asset_oms import SingleAssetOmsOrderV1

            value = SingleAssetOmsOrderV1.model_validate(value)
            payload = value.model_dump_json()
            command = value.command_id
        else:
            if not isinstance(value, str):
                raise TypeError("oms_disk_hash_requires_string")
            payload = json.dumps(value)
            command = None
        ordinal = self.db.execute(
            "SELECT coalesce(max(ordinal),-1)+1 FROM evidence WHERE kind=?", (field,)
        ).fetchone()[0]
        self.db.execute(
            "INSERT INTO evidence VALUES(?,?,?,?,?) ON CONFLICT(kind,identity) DO UPDATE SET command=excluded.command,payload=excluded.payload",
            (field, key, ordinal, command, payload),
        )

    def update(self, state, updates):
        from .single_asset_oms import SingleAssetPortfolioStateV1

        if state is not self.state:
            raise ValueError("oms_disk_state_stale")
        payload = state._scalars.model_dump(
            by_alias=True, mode="json", exclude=set(_FIELDS)
        )
        for key, value in updates.items():
            if key not in _FIELDS:
                payload[SingleAssetPortfolioStateV1.model_fields[key].alias or key] = (
                    value
                )
        next_scalar = SingleAssetPortfolioStateV1.model_validate(payload)
        self.db.execute("SAVEPOINT transition")
        try:
            for field in _FIELDS:
                if field not in updates:
                    continue
                overlay = updates[field]
                if not isinstance(overlay, _Overlay) or overlay.base is not getattr(
                    state, field
                ):
                    raise ValueError("oms_disk_transition_requires_owned_overlay")
                for key, value in overlay.changed.items():
                    self.put(field, key, value)
            self.db.execute("RELEASE transition")
        except BaseException:
            self.db.execute("ROLLBACK TO transition")
            self.db.execute("RELEASE transition")
            raise
        self.state = _DiskState(self, next_scalar)
        return self.state

    def project(self):
        s = self.state
        return {
            "instrumentId": s.instrument_id,
            "status": s.status,
            "quantityDecimal": s.quantity_decimal,
            "averagePriceDecimal": s.average_price_decimal,
            "realizedPnlDecimal": s.realized_pnl_decimal,
            "feesDecimal": s.fees_decimal,
            "orders": _ProjectionRows(self, "orders"),
            "processedCommandIds": _ProjectionRows(self, "command_hashes"),
            "processedEventCount": len(s.processed_event_hashes),
            "processedFillCount": len(s.processed_fill_hashes),
            "stateVersion": s.state_version,
        }


def copy_oms_mapping(value):
    return _Overlay(value) if isinstance(value, _DiskMap) else dict(value)


@contextmanager
def stream_single_asset_oms_parity(initial_state, *, intents, events):
    """Replay all history and yield an exact lazy parity projection until exit."""
    from .single_asset_oms import (
        SingleAssetPortfolioStateV1,
        replay_single_asset_oms_lifecycle,
    )

    # Validate once at the ownership boundary. No admission or scalar guard is skipped.
    initial = SingleAssetPortfolioStateV1.model_validate(
        initial_state.model_dump(mode="json", by_alias=True)
    )
    with TemporaryDirectory(prefix="oms-state-", dir=_event_temp_root()) as directory:
        db = sqlite3.connect(directory + "/state.sqlite")
        try:
            db.execute("PRAGMA cache_size=-2048")
            db.execute("PRAGMA temp_store=FILE")
            owner = _Owner(db, initial)
            replay_single_asset_oms_lifecycle(
                owner.state, intents=intents, events=events
            )
            yield owner.project()
        finally:
            db.close()
