from ati_shared_sdk.common.ee_engine import EEContext, EEMarketSnapshot, EEPosition, evaluate_ee
from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec


def _reverse_signal_spec(*, ownership_scope: str) -> ExitEngineSpec:
    return ExitEngineSpec.model_validate(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee-route-ownership-test",
            "strategyEESpec": {
                "scope": "strategy_position",
                "layers": {
                    "state": [
                        {
                            "ruleId": "reverse-signal",
                            "layer": "state",
                            "type": "reverseSignal",
                            "params": {
                                "mode": "reduce_then_close",
                                "policy": "close_only",
                                "ownershipScope": ownership_scope,
                            },
                        }
                    ]
                },
            },
        }
    )


def _context() -> EEContext:
    return EEContext(
        position=EEPosition(
            symbol="MNQ",
            side="long",
            quantity=1,
            entryPrice=20_000,
            ownerRouteKey="branch_a",
            entryRouteEpisodeId="episode-a",
        )
    )


def test_reverse_signal_from_non_owner_route_cannot_close_position() -> None:
    decision = evaluate_ee(
        _reverse_signal_spec(ownership_scope="entry_route_only"),
        _context(),
        EEMarketSnapshot(
            price=20_010,
            signalAction="SELL",
            signalSide="short",
            signalRouteKey="branch_b",
            signalRouteEpisodeId="episode-b",
        ),
    )

    assert decision.action.type == "NO_ACTION"


def test_reverse_signal_from_owner_route_closes_position() -> None:
    decision = evaluate_ee(
        _reverse_signal_spec(ownership_scope="entry_route_only"),
        _context(),
        EEMarketSnapshot(
            price=20_010,
            signalAction="SELL",
            signalSide="short",
            signalRouteKey="branch_a",
            signalRouteEpisodeId="episode-a",
        ),
    )

    assert decision.action.type == "EXIT_POSITION"
    assert decision.explanation["ownerRouteKey"] == "branch_a"
    assert decision.explanation["signalRouteKey"] == "branch_a"


def test_reverse_signal_default_scope_keeps_legacy_cross_route_behavior() -> None:
    decision = evaluate_ee(
        _reverse_signal_spec(ownership_scope="any_route"),
        _context(),
        EEMarketSnapshot(
            price=20_010,
            signalAction="SELL",
            signalSide="short",
            signalRouteKey="branch_b",
        ),
    )

    assert decision.action.type == "EXIT_POSITION"
