"""Bounded projection of a validated sealed ML decision stream.

Uses the same scalar projection as Studio; target state survives page borders.
Raw bars are retained only for the current batch.
"""
from types import SimpleNamespace
from .ml_overlay_signals import MlOverlaySignalsMixin
from .order_lifecycle import historical_bar_close_time


class MlOverlayStream:
    def __init__(self, overlay, *, symbol, timeframe, target=False):
        self.overlay, self.symbol, self.timeframe, self.target = overlay, symbol, timeframe, target
        self.index = 0
        self.previous_target = 0
        self.metrics = {}
        self.projector = MlOverlaySignalsMixin()

    def project(self, bars):
        last = historical_bar_close_time(bars[-1], self.timeframe)
        begin = self.index
        while self.index < len(self.overlay.decisions) and self.overlay.decisions[self.index].decision_time <= last:
            self.index += 1
        selected = self.overlay.decisions[begin:self.index]
        if not selected:
            return []
        overlay = self.overlay.model_copy(update={'decisions': selected})
        request = SimpleNamespace(timeframe=self.timeframe, _previous_target_position=self.previous_target,
            ml_target_position_overlay=overlay if self.target else None,
            ml_signal_score_overlay=None if self.target else overlay)
        replay = SimpleNamespace(primary_bars=bars, primary_symbol=self.symbol)
        signals, metrics = (self.projector._signals_from_ml_target_position_overlay(replay_data=replay,request=request)
            if self.target else self.projector._signals_from_ml_signal_score_overlay(replay_data=replay,request=request))
        if self.target:
            self.previous_target = selected[-1].target_position
        for key,value in metrics.items():
            if type(value) is int:
                self.metrics[key] = self.metrics.get(key,0)+value
            else:
                self.metrics[key] = value
        return signals

    def finish(self):
        if self.index != len(self.overlay.decisions) or self.metrics.get('matchedHoldoutDecisions') != self.index:
            raise ValueError('ml_overlay_stream_incomplete')
        return dict(self.metrics)
