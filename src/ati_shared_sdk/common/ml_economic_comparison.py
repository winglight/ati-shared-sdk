"""Paired chronological economic comparisons; independent of OPE reward estimates."""
from __future__ import annotations
import numpy as np


def paired_net_comparison(candidate, baseline, *, comparisons=24, seed=20261023):
    if set(candidate) != set(baseline) or len(candidate) < 250:
        raise ValueError('economic_paired_complete_dates_required')
    dates = sorted(candidate)
    delta = np.asarray([candidate[d]-baseline[d] for d in dates], dtype=float)
    if not np.isfinite(delta).all():
        raise ValueError('economic_nonfinite_return')
    rng = np.random.default_rng(seed)
    # Moving (non-circular) blocks preserve local dependence, including at edges.
    length = len(delta); block = 5
    estimates = []
    for _ in range(10000):
        starts = rng.integers(0, length-block+1, size=(length+block-1)//block)
        indexes = (starts[:,None]+np.arange(block)).ravel()[:length]
        estimates.append(float(delta[indexes].mean()))
    lower = float(np.quantile(estimates, .05/comparisons))
    segments = [float(v.mean()) for v in np.array_split(delta, 3)]
    return {'meanDailyNetIncrementUsd':float(delta.mean()), 'simultaneousLowerUsd':lower,
            'segmentMeanIncrementsUsd':segments, 'passed':lower>0 and min(segments)>0,
            'days':length,'blockDays':5,'replicates':10000,'familyComparisons':comparisons,
            'confidence':.95,'method':'PAIRED_MOVING_BLOCK_BONFERRONI_ONE_SIDED',
            'limitation':'Reused development dates; local blocks do not eliminate regime or selection uncertainty.'}


def summarize_economics(rows, *, initial_cash):
    daily = {}; equity = float(initial_cash); peak=equity; drawdown=0.
    for row in rows:
        out=row['executionOutcome']; day=row['episodeId']
        item=daily.setdefault(day,{'netPnlUsd':0.,'grossPnlUsd':0.,'commissionUsd':0.})
        for target,source in [('netPnlUsd','netEquityDeltaUsd'),('grossPnlUsd','grossPnlUsd'),('commissionUsd','commissionUsd')]:
            item[target]+=float(out[source])
    for day in sorted(daily):
        equity+=daily[day]['netPnlUsd'];peak=max(peak,equity);drawdown=max(drawdown,peak-equity)
    totals={key:sum(v[key] for v in daily.values()) for key in ('netPnlUsd','grossPnlUsd','commissionUsd')}
    if abs(totals['grossPnlUsd']-totals['commissionUsd']-totals['netPnlUsd'])>1e-6:
        raise ValueError('economic_equity_fee_conservation_failed')
    return {**totals,'maxDailyCloseDrawdownUsd':drawdown,'daily':daily,'initialCashUsd':initial_cash}
