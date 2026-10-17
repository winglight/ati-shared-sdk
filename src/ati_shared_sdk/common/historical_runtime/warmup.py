"""Canonical EE warmup with no economic admission of context bars."""
from collections.abc import Sequence
from ati_shared_sdk.common.history_requirements import HistoryCoveragePlanner

class ExecutionBars(list):
    """Executable labels with their existing, unscored source context attached."""
    def __init__(self, rows, *, history_context):
        super().__init__(rows)
        self.history_context = history_context

def estimate_history_ee_atr_series(bars, spec):
    """Seed native EE ATR from warmup without admitting warmup to the ledger."""
    from ati_shared_sdk.common.ee_engine import estimate_ee_atr_series, extract_ee_atr_period
    period = extract_ee_atr_period(spec)
    if period <= 0:
        return estimate_ee_atr_series(bars, spec)
    context = getattr(bars, "history_context", None)
    if not context or not bars:
        return estimate_ee_atr_series(bars, spec)
    first = HistoryCoveragePlanner._timestamp(bars[0])
    stop = next((i for i, row in enumerate(context)
                 if HistoryCoveragePlanner._timestamp(row) >= first), len(context))
    prefix = context[max(0, stop - period - 1):stop]
    if not prefix:
        return estimate_ee_atr_series(bars, spec)
    class PrefixedBars(Sequence):
        def __len__(self):
            return len(prefix) + len(bars)
        def __getitem__(self, index):
            if index < 0:
                index += len(self)
            return prefix[index] if index < len(prefix) else bars[index - len(prefix)]
    return estimate_ee_atr_series(PrefixedBars(), spec)[len(prefix):]
