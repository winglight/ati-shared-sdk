from datetime import datetime
import pytest

from ati_shared_sdk.common.history_requirements import HistoryRequirement, SessionTimeHistoryWindow
from ati_shared_sdk.common.market_data.history_checkpoint import HistoryCoverageCheckpoint
from ati_shared_sdk.common.market_data.preparation import validate_replay_history_coverage
from test_noise_graph_continuation import source_rows


@pytest.mark.parametrize("first", [False, True])
def test_clock_only_continuation_keeps_calendar_and_upstream_warmup_decisions(first):
    rows = source_rows(40)
    # Include missing buckets and an early-close session across DST/weekends.
    rows = [r for i, r in enumerate(rows) if i % 79 != 7 or i // 79 % 3 == 0]
    requirement = HistoryRequirement(
        bar_warmup=2,
        calendar_windows=(
            SessionTimeHistoryWindow(
                14,
                "America/New_York",
                5,
                minimum_comparable_sessions=14,
                active_session_open="09:30",
                active_session_close="16:00",
            ),
        ),
    )
    owner = HistoryCoverageCheckpoint(requirement, "source-v1")
    for end in range(1, len(rows), 97):
        owner.advance(rows[:end])
        current = rows[end : min(end + 79, len(rows))]
        if not current:
            continue
        stamp = datetime.fromisoformat(current[0]["timestamp"])
        outcomes = []
        for call in (
            lambda: validate_replay_history_coverage(
                rows[:end] + current,
                requirement,
                stamp,
                symbol="MES",
                timeframe="5m",
                require_first_evaluation=first,
            ),
            lambda: owner.validate(
                current,
                stamp,
                identity="source-v1",
                symbol="MES",
                timeframe="5m",
                require_first_evaluation=first,
            ),
        ):
            try:
                call()
                outcomes.append(True)
            except ValueError:
                outcomes.append(False)
        assert outcomes[0] == outcomes[1]
        assert len(owner.prefix_rows()) <= 2 + 2 + 79 * 15
    with pytest.raises(ValueError, match="identity_changed"):
        owner.validate(rows[-1:], stamp, identity="other", symbol="MES", timeframe="5m")


def test_checkpoint_never_retains_prices_or_accepts_disordered_source():
    owner = HistoryCoverageCheckpoint(HistoryRequirement(bar_warmup=2), "source")
    rows = source_rows(2)
    with pytest.raises(ValueError, match="clock_order"):
        owner.advance(list(reversed(rows)))
    owner.advance(rows)
    assert all(set(row) == {"timestamp"} for row in owner.prefix_rows())
