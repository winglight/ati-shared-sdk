"""Position and continuation state shared by historical runners."""

from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from ati_shared_sdk.common.ee_engine import EEContext
from ati_shared_sdk.common.order_lifecycle import PendingEntryOrder, PendingExitOrder
from ati_shared_sdk.common.prop_evaluation import AccountRuleState
from ati_shared_sdk.common.filled_entry_budget import FilledEntryBudget
from ati_shared_sdk.common.source_execution_contract import PineAtrState


@dataclass
class _OpenPosition:
    symbol: str
    side: str
    quantity: float
    entry_time: datetime
    entry_price: float
    entry_raw_price: float | None = None
    entry_slippage_points: float = 0.0
    ee_context: EEContext | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    entry_bar_index: int = 0
    mae: float = 0.0
    mfe: float = 0.0
    entry_order: dict[str, Any] = field(default_factory=dict)
    owner_route_key: str | None = None
    entry_route_episode_id: str | None = None
    entry_producer_node_id: str | None = None
    opening_range_trail_active: bool = False


@dataclass
class _ReplaySession:
    cash: float
    point_value: float
    equity_peak: float
    position: _OpenPosition | None = None
    pending_order: PendingEntryOrder | None = None
    pending_exit_order: PendingExitOrder | None = None
    # Completed previous chunk bar; next-bar-open fills must not lose its ATR.
    previous_bar_ee_atr: float | None = None
    minute_matching_previous_close: datetime | None = None
    opening_range_atr: PineAtrState | None = None
    daily_clock_previous: dict[str, Any] | None = None
    processed_bars: int = 0
    account_rule_state: AccountRuleState | None = None
    stateful_workflow: Any | None = None
    # Same lifetime as positions/pending orders; never restore in isolation.
    entry_capacity: Any | None = None
    execution_feedback: Any | None = None
    risk_trade_count_by_day: dict[str, int] = field(default_factory=dict)
    risk_last_order_by_key: dict[str, datetime] = field(default_factory=dict)
    filled_entry_budget: FilledEntryBudget = field(default_factory=FilledEntryBudget)
    source_session_entry_budget: Any | None = None
    source_execution: Any | None = None

    def __getstate__(self):
        # Native daily-entry budgets already expose a versioned checkpoint;
        # serialize those facts instead of a process-local thread lock. The
        # report owner persists its own trades/curves alongside this session.
        state = dict(vars(self))
        execution = state.pop("source_execution")
        execution = execution if isinstance(execution, dict) else execution.snapshot() if execution is not None else None
        budget = state.pop("filled_entry_budget").snapshot()
        source = state.pop("source_session_entry_budget")
        from copy import deepcopy
        source = deepcopy(source) if isinstance(source, dict) else source.snapshot() if source is not None else None
        return {
            "schemaVersion": "historical-replay-session.v1",
            "state": state,
            "filledEntryBudget": budget,
            **({"sourceExecution": execution} if execution is not None else {}),
            **({"sourceSessionEntryBudget": source} if source is not None else {}),
        }

    def __setstate__(self, checkpoint):
        from dataclasses import fields

        # Preserve legacy checkpoints: the opt-in daily owner state was absent.
        if isinstance(checkpoint.get("state"), dict):
            state = {name: None for name in (
                "daily_clock_previous", "minute_matching_previous_close", "opening_range_atr"
            )}
            checkpoint = {**checkpoint, "state": {**state, **checkpoint["state"]}}
        source = checkpoint.get("sourceSessionEntryBudget")
        execution = checkpoint.get("sourceExecution")
        if (
            checkpoint.get("schemaVersion") != "historical-replay-session.v1"
            or set(checkpoint) != {"schemaVersion", "state", "filledEntryBudget"} | ({"sourceSessionEntryBudget"} if source is not None else set()) | ({"sourceExecution"} if execution is not None else set())
            or set(checkpoint["state"])
            != {item.name for item in fields(self)} - {"filled_entry_budget", "source_session_entry_budget", "source_execution"}
        ):
            raise ValueError("historical_replay_checkpoint_version_mismatch")
        self.__dict__.update(checkpoint["state"])
        self.filled_entry_budget = FilledEntryBudget.restore(checkpoint["filledEntryBudget"])
        # Restore is bound to the frozen request by replay before any entry.
        self.source_session_entry_budget = source
        self.source_execution = execution
        if self.entry_capacity is not None:
            self.entry_capacity.assert_invariants()


