"""Single sealed ML decision-to-signal projection, shared with Studio."""
from __future__ import annotations
from datetime import UTC, datetime
from typing import Any, Mapping
from .ml_signal import filter_signal
from .order_lifecycle import historical_bar_close_time
from .historical_runtime.owner_helpers import normalize_utc_datetime
_ReplayData = Any
StudioSimulationRunCreateRequest = Any

class MlOverlaySignalsMixin:
    @staticmethod
    def _overlay_timestamp_iso(value):
        if value is None:
            return None
        try:
            parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace('Z','+00:00'))
            return normalize_utc_datetime(parsed).isoformat()
        except ValueError:
            return str(value).strip() or None

    @staticmethod
    def _overlay_bar_close_timestamp_iso(bar, timeframe):
        return historical_bar_close_time(bar, timeframe).isoformat()

    def _signals_from_ml_signal_score_overlay(
        self,
        *,
        replay_data: _ReplayData,
        request: StudioSimulationRunCreateRequest,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Project a sealed direct-model Holdout stream into standard signals.

        The overlay is internal evidence, not executable code. Every decision is
        matched to one exact closed bar before BUY/SELL signals enter the normal
        Risk, Exit Engine and Order simulation path. NO_SCORE remains observable
        in metrics but never becomes an entry signal.
        """

        overlay = request.ml_signal_score_overlay
        if overlay is None:
            raise ValueError("ml_signal_score_overlay_required")
        bars_by_close: dict[str, Mapping[str, Any]] = {}
        for bar in replay_data.primary_bars:
            close_time = self._overlay_bar_close_timestamp_iso(bar, request.timeframe)
            if close_time in bars_by_close:
                raise ValueError("ml_signal_score_overlay_duplicate_bar_close")
            bars_by_close[close_time] = bar
        signals: list[dict[str, Any]] = []
        counts = {"BUY": 0, "SELL": 0, "NO_SCORE": 0}
        for decision in overlay.decisions:
            decision_time = self._overlay_timestamp_iso(decision.decision_time)
            bar = bars_by_close.get(str(decision_time or ""))
            if bar is None:
                raise ValueError(
                    f"ml_signal_score_overlay_bar_not_found:{decision.source_ordinal}"
                )
            symbol = str(decision.symbol or "").strip().upper()
            if symbol != replay_data.primary_symbol.strip().upper():
                raise ValueError(
                    f"ml_signal_score_overlay_symbol_mismatch:{decision.source_ordinal}"
                )
            counts[decision.action] += 1
            if decision.action == "NO_SCORE":
                continue
            timestamp = self._overlay_timestamp_iso(bar.get("timestamp") or bar.get("time"))
            price = bar.get("close")
            if timestamp is None or isinstance(price, bool) or not isinstance(
                price, (int, float)
            ):
                raise ValueError(
                    f"ml_signal_score_overlay_bar_invalid:{decision.source_ordinal}"
                )
            signals.append(
                {
                    "action": decision.action,
                    "side": decision.action,
                    "symbol": symbol,
                    "timestamp": timestamp,
                    "entryPrice": float(price),
                    "price": float(price),
                    "reason": "verified_ml_signal_score",
                    "modelDecision": {
                        "sourceOrdinal": decision.source_ordinal,
                        "action": decision.action,
                        "score": decision.score,
                        "modelStrategyId": overlay.model_strategy_id,
                        "stageAttemptId": overlay.stage_attempt_id,
                        **({"signalReceipt": decision.signal_receipt.model_dump(by_alias=True, mode="json"),
                            "confidenceFilter": filter_signal(decision.signal_receipt, overlay.confidence_policy)}
                           if decision.signal_receipt is not None else {}),
                    },
                }
            )
        return signals, {
            "schemaVersion": overlay.schema_version,
            "modelStrategyId": overlay.model_strategy_id,
            "stageAttemptId": overlay.stage_attempt_id,
            "candidateModelsHash": overlay.candidate_models_hash,
            "decisionPolicyHash": overlay.decision_policy_hash,
            "datasetHash": overlay.dataset_hash,
            "expectedHoldoutDecisions": len(overlay.decisions),
            "matchedHoldoutDecisions": sum(counts.values()),
            "buyDecisions": counts["BUY"],
            "sellDecisions": counts["SELL"],
            "noScoreDecisions": counts["NO_SCORE"],
            "coverageComplete": sum(counts.values()) == len(overlay.decisions),
        }


    def _signals_from_ml_target_position_overlay(
        self,
        *,
        replay_data: _ReplayData,
        request: StudioSimulationRunCreateRequest,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Project sealed target-position proposals into canonical transitions.

        The model supplies only ``-1/0/+1`` proposals. This adapter binds every
        proposal to an exact closed bar and emits position transitions that are
        subsequently processed by the normal Risk, Exit Engine and Order
        simulation phases. Repeated targets remain observable but do not create
        duplicate orders.
        """

        overlay = request.ml_target_position_overlay
        if overlay is None:
            raise ValueError("ml_target_position_overlay_required")
        bars_by_close: dict[str, Mapping[str, Any]] = {}
        for bar in replay_data.primary_bars:
            close_time = self._overlay_bar_close_timestamp_iso(bar, request.timeframe)
            if close_time in bars_by_close:
                raise ValueError("ml_target_position_overlay_duplicate_bar_close")
            bars_by_close[close_time] = bar
        signals: list[dict[str, Any]] = []
        counts = {-1: 0, 0: 0, 1: 0}
        previous_target = getattr(request, '_previous_target_position', 0)
        transitions = 0
        for decision in overlay.decisions:
            decision_time = self._overlay_timestamp_iso(decision.decision_time)
            bar = bars_by_close.get(str(decision_time or ""))
            if bar is None:
                raise ValueError(
                    f"ml_target_position_overlay_bar_not_found:{decision.source_ordinal}"
                )
            symbol = str(decision.symbol or "").strip().upper()
            if symbol != replay_data.primary_symbol.strip().upper():
                raise ValueError(
                    f"ml_target_position_overlay_symbol_mismatch:{decision.source_ordinal}"
                )
            target = int(decision.target_position)
            counts[target] += 1
            if target == previous_target:
                continue
            timestamp = self._overlay_timestamp_iso(bar.get("timestamp") or bar.get("time"))
            price = bar.get("close")
            if timestamp is None or isinstance(price, bool) or not isinstance(
                price, (int, float)
            ):
                raise ValueError(
                    f"ml_target_position_overlay_bar_invalid:{decision.source_ordinal}"
                )
            action = (
                "BUY"
                if target == 1
                else "SELL"
                if target == -1
                else "EXIT_LONG"
                if previous_target == 1
                else "EXIT_SHORT"
            )
            signals.append(
                {
                    "action": action,
                    "side": action,
                    "symbol": symbol,
                    "timestamp": timestamp,
                    "entryPrice": float(price),
                    "price": float(price),
                    "reason": "verified_ml_target_position_transition",
                    "targetPosition": target,
                    "previousTargetPosition": previous_target,
                    "targetPositionTransition": True,
                    "modelDecision": {
                        "sourceOrdinal": decision.source_ordinal,
                        "targetPosition": target,
                        "confidence": decision.confidence,
                        "modelStrategyId": overlay.model_strategy_id,
                        "stageAttemptId": overlay.stage_attempt_id,
                    },
                }
            )
            previous_target = target
            transitions += 1
        return signals, {
            "schemaVersion": overlay.schema_version,
            "modelStrategyId": overlay.model_strategy_id,
            "stageAttemptId": overlay.stage_attempt_id,
            "policyCandidatesHash": overlay.policy_candidates_hash,
            "decisionPolicyHash": overlay.decision_policy_hash,
            "datasetHash": overlay.dataset_hash,
            "actionSpecHash": overlay.action_spec_hash,
            "expectedHoldoutDecisions": len(overlay.decisions),
            "matchedHoldoutDecisions": sum(counts.values()),
            "shortDecisions": counts[-1],
            "flatDecisions": counts[0],
            "longDecisions": counts[1],
            "positionTransitions": transitions,
            "coverageComplete": sum(counts.values()) == len(overlay.decisions),
            "orderAuthority": "EXTERNAL_ONLY",
        }

