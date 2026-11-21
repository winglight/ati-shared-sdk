"""Actual entry fills and pending capacity are distinct, order-idempotent facts."""
from collections import Counter
from datetime import datetime, timezone
from threading import RLock
from zoneinfo import ZoneInfo
import math

FILLED_ENTRY_BUDGET_VERSION = "filled-entry-budget.v1"


def trading_day_key(value, *, timezone_name="UTC", session_day=None):
    try:
        stamp=value if isinstance(value,datetime) else datetime.fromisoformat(str(value).replace("Z","+00:00"))
        if stamp.tzinfo is None: stamp=stamp.replace(tzinfo=timezone.utc)
        day=stamp.astimezone(ZoneInfo(timezone_name)).date().isoformat()
        if session_day is not None:
            return datetime.fromisoformat(str(session_day)).date().isoformat()
        return day
    except (TypeError,ValueError,KeyError):
        return None


class FilledEntryBudget:
    """One scope owns the ledger; repeated/partial entry fills count once.

    Reservations never increment filled counts. Unfilled active reservations
    retain capacity across a date boundary because they can still fill today.
    Cancelling a partly filled order releases capacity, never its confirmed fill.
    """
    def __init__(self, *, timezone_name="UTC"):
        ZoneInfo(timezone_name)
        self.timezone_name=timezone_name
        self._filled={};self._reserved={};self._lock=RLock()
        self._filled_by_day = Counter()

    def counts(self):
        with self._lock:
            return dict(self._filled_by_day)

    def reserved_count(self, *, exclude_order_id=None):
        with self._lock:
            if exclude_order_id is None:
                return len(self._reserved)
            return sum(key != exclude_order_id for key in self._reserved)

    def has_capacity(self, timestamp, *, limit, session_day=None, exclude_order_id=None):
        """Read the same filled/reserved facts without consuming a reservation."""
        day=trading_day_key(timestamp,timezone_name=self.timezone_name,session_day=session_day)
        if day is None: raise ValueError("entry_budget_identity_or_clock_missing")
        with self._lock:
            return self._has_capacity_on(day, limit, exclude_order_id)

    def _has_capacity_on(self, day, limit, exclude_order_id=None):
        if limit <= 0:
            return True
        reserved = self.reserved_count(exclude_order_id=exclude_order_id)
        return self._filled_by_day[day] + reserved < limit

    def reserve(self, order_id, timestamp, *, limit, session_day=None):
        key=str(order_id or "").strip()
        day=trading_day_key(timestamp,timezone_name=self.timezone_name,session_day=session_day)
        if not key or day is None: raise ValueError("entry_budget_identity_or_clock_missing")
        with self._lock:
            if key in self._filled or key in self._reserved: return True
            if not self._has_capacity_on(day, limit): return False
            self._reserved[key]=day
            return True

    def record_fill(self, order_id, timestamp, *, quantity, entry=True, session_day=None):
        if not entry: return False
        if isinstance(quantity,bool) or not isinstance(quantity,(int,float)) or not math.isfinite(quantity):
            raise ValueError("entry_fill_quantity_invalid")
        if quantity<=0: return False
        key=str(order_id or "").strip()
        day=trading_day_key(timestamp,timezone_name=self.timezone_name,session_day=session_day)
        if not key or day is None: raise ValueError("entry_budget_identity_or_clock_missing")
        with self._lock:
            self._reserved.pop(key,None)
            if key in self._filled: return False
            self._filled[key]=day
            self._filled_by_day[day] += 1
            return True

    def release(self, order_id):
        with self._lock: return self._reserved.pop(str(order_id),None) is not None

    def snapshot(self):
        with self._lock:
            return {"schemaVersion":FILLED_ENTRY_BUDGET_VERSION,"timezone":self.timezone_name,
                    "firstFilledOrders":dict(self._filled),"pendingReservations":dict(self._reserved)}

    @classmethod
    def restore(cls, snapshot):
        if snapshot.get("schemaVersion")!=FILLED_ENTRY_BUDGET_VERSION: raise ValueError("entry_budget_version_invalid")
        result=cls(timezone_name=snapshot["timezone"])
        result._filled=dict(snapshot["firstFilledOrders"]);result._reserved=dict(snapshot["pendingReservations"])
        if result._filled.keys() & result._reserved.keys(): raise ValueError("entry_budget_state_inconsistent")
        result._filled_by_day.update(result._filled.values())
        return result

    def __deepcopy__(self,memo): return self.restore(self.snapshot())
