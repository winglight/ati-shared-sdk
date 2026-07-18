"""Prometheus metrics instrumentation shared across services."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

try:  # pragma: no cover - optional dependency for local test environments
    from prometheus_client import (
        CONTENT_TYPE_LATEST,
        CollectorRegistry,
        Gauge,
        Histogram,
        generate_latest,
    )
except ImportError:  # pragma: no cover - fallback when prometheus_client is unavailable
    CONTENT_TYPE_LATEST = "text/plain; version=0.0.4; charset=utf-8"

    class CollectorRegistry:  # type: ignore[override]
        def __init__(self, *_, **__):
            self._metrics: list["_BaseMetric"] = []

        def register(self, metric: "_BaseMetric") -> None:
            self._metrics.append(metric)

        def collect(self) -> list["_BaseMetric"]:
            return list(self._metrics)


    class _MetricSample:
        def __init__(self, metric: "_BaseMetric", key: tuple[tuple[str, str], ...]):
            self._metric = metric
            self._key = key

        def observe(self, value: float) -> None:
            self._metric.samples[self._key] = float(value)

        def set(self, value: float) -> None:
            self._metric.samples[self._key] = float(value)


    class _BaseMetric:
        def __init__(
            self,
            name: str,
            documentation: str,
            *,
            labelnames: tuple[str, ...] = (),
            registry: CollectorRegistry | None = None,
            metric_type: str = "gauge",
            **_: object,
        ) -> None:
            self.name = name
            self.documentation = documentation
            self.labelnames = labelnames
            self.metric_type = metric_type
            self.samples: dict[tuple[tuple[str, str], ...], float] = {}
            if registry is not None:
                registry.register(self)

        def labels(self, **kwargs: str) -> _MetricSample:
            key = tuple(sorted((str(k), str(v)) for k, v in kwargs.items()))
            if key not in self.samples:
                self.samples[key] = 0.0
            return _MetricSample(self, key)


    class Gauge(_BaseMetric):  # type: ignore[override]
        def __init__(self, name: str, documentation: str, *, labelnames=(), registry=None, **kwargs):
            super().__init__(
                name,
                documentation,
                labelnames=tuple(labelnames),
                registry=registry,
                metric_type="gauge",
                **kwargs,
            )

        def set(self, value: float) -> None:
            self.samples[tuple()] = float(value)


    class Histogram(_BaseMetric):  # type: ignore[override]
        def __init__(self, name: str, documentation: str, *, labelnames=(), registry=None, **kwargs):
            super().__init__(
                name,
                documentation,
                labelnames=tuple(labelnames),
                registry=registry,
                metric_type="histogram",
                **kwargs,
            )

        def observe(self, value: float) -> None:
            self.samples[tuple()] = float(value)


    def generate_latest(registry: CollectorRegistry) -> bytes:  # type: ignore[override]
        lines: list[str] = []
        for metric in registry.collect():
            lines.append(f"# HELP {metric.name} {metric.documentation}")
            lines.append(f"# TYPE {metric.name} {metric.metric_type}")
            if metric.samples:
                for labels, value in metric.samples.items():
                    if labels:
                        label_text = ",".join(f'{k}="{v}"' for k, v in labels)
                        lines.append(f"{metric.name}{{{label_text}}} {value}")
                    else:
                        lines.append(f"{metric.name} {value}")
            else:
                lines.append(f"{metric.name} 0")
        return "\n".join(lines).encode("utf-8")

__all__ = [
    "ObservabilityMetrics",
    "get_metrics",
]


_DEFAULT_RUN_LATENCY_BUCKETS = (
    0.25,
    0.5,
    1.0,
    2.0,
    5.0,
    10.0,
    30.0,
    60.0,
    120.0,
    300.0,
    600.0,
)

_DEFAULT_MATCH_LATENCY_BUCKETS = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
)


@dataclass(slots=True)
class ObservabilityMetrics:
    """Container for Prometheus metrics used across services."""

    registry: CollectorRegistry = field(
        default_factory=lambda: CollectorRegistry(auto_describe=True)
    )
    run_latency: Histogram = field(init=False)
    run_dispatch_latency: Histogram = field(init=False)
    run_active: Gauge = field(init=False)
    queue_depth: Gauge = field(init=False)
    queue_inflight: Gauge = field(init=False)
    matching_latency: Histogram = field(init=False)
    broker_switch_duration: Histogram = field(init=False)
    broker_switch_operations: Gauge = field(init=False)
    _queue_snapshot: dict[str, Mapping[str, float]] = field(
        default_factory=dict, init=False
    )
    _run_snapshot: dict[str, float] = field(default_factory=dict, init=False)
    _last_dispatch_latency: float | None = field(default=None, init=False)
    _last_matching_latency: dict[str, float] = field(
        default_factory=dict, init=False
    )
    _active_runs_value: float = field(default=0.0, init=False)
    _broker_switch_snapshot: dict[str, float] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        self.run_latency = Histogram(
            "backtest_run_latency_seconds",
            "Time spent executing a backtest run end-to-end.",
            labelnames=("status",),
            registry=self.registry,
            buckets=_DEFAULT_RUN_LATENCY_BUCKETS,
        )
        self.run_dispatch_latency = Histogram(
            "backtest_run_dispatch_delay_seconds",
            "Time a run spends waiting in the dispatch queue before execution.",
            registry=self.registry,
            buckets=_DEFAULT_RUN_LATENCY_BUCKETS,
        )
        self.run_active = Gauge(
            "backtest_active_runs",
            "Number of backtest runs currently executing.",
            registry=self.registry,
        )
        self.queue_depth = Gauge(
            "task_queue_depth",
            "Depth of in-memory task queues managed by the API gateway.",
            labelnames=("queue_name",),
            registry=self.registry,
        )
        self.queue_inflight = Gauge(
            "task_queue_inflight",
            "Number of tasks currently acknowledged but not completed.",
            labelnames=("queue_name",),
            registry=self.registry,
        )
        self.matching_latency = Histogram(
            "matching_engine_execution_seconds",
            "Latency introduced by the backtest order matching engine.",
            labelnames=("symbol",),
            registry=self.registry,
            buckets=_DEFAULT_MATCH_LATENCY_BUCKETS,
        )
        self.broker_switch_duration = Histogram(
            "broker_adapter_switch_duration_seconds",
            "Duration of controlled broker adapter switch operations.",
            labelnames=("status",),
            registry=self.registry,
            buckets=_DEFAULT_RUN_LATENCY_BUCKETS,
        )
        self.broker_switch_operations = Gauge(
            "broker_adapter_switch_operations_total",
            "Controlled broker adapter switch operations by terminal status and blocker.",
            labelnames=("status", "reason"),
            registry=self.registry,
        )

    @property
    def content_type(self) -> str:
        """Return the media type for Prometheus exposition."""

        return CONTENT_TYPE_LATEST

    def render(self) -> bytes:
        """Render all registered metrics in Prometheus exposition format."""

        return generate_latest(self.registry)

    def observe_run_latency(self, seconds: float, *, status: str = "completed") -> None:
        """Record the elapsed time for a run with the provided ``status``."""

        if seconds < 0:
            seconds = 0.0
        self.run_latency.labels(status=status).observe(seconds)
        self._run_snapshot[status] = seconds

    def observe_run_dispatch_delay(self, seconds: float) -> None:
        """Record queue latency prior to a run beginning execution."""

        if seconds < 0:
            seconds = 0.0
        self.run_dispatch_latency.observe(seconds)
        self._last_dispatch_latency = seconds

    def set_active_runs(self, count: int) -> None:
        """Set the number of currently executing runs."""

        if count < 0:
            count = 0
        value = float(count)
        self.run_active.set(value)
        self._active_runs_value = value

    def update_queue_depth(
        self, queue_name: str, *, depth: int | None = None, inflight: int | None = None
    ) -> None:
        """Update queue depth gauges for ``queue_name``."""

        snapshot: dict[str, float] = {}
        if depth is not None:
            normalized = max(depth, 0)
            self.queue_depth.labels(queue_name=queue_name).set(float(normalized))
            snapshot["depth"] = float(normalized)
        if inflight is not None:
            normalized = max(inflight, 0)
            self.queue_inflight.labels(queue_name=queue_name).set(float(normalized))
            snapshot["inflight"] = float(normalized)
        if snapshot:
            self._queue_snapshot[queue_name] = snapshot

    def observe_matching_duration(self, symbol: str, seconds: float) -> None:
        """Record matching latency for ``symbol``."""

        if seconds < 0:
            seconds = 0.0
        label = symbol or "unknown"
        self.matching_latency.labels(symbol=label).observe(seconds)
        self._last_matching_latency[label] = seconds

    def record_broker_switch(
        self,
        *,
        status: str,
        duration_seconds: float,
        reason: str = "none",
    ) -> None:
        normalized_status = str(status or "unknown")
        normalized_reason = str(reason or "none")
        duration = max(float(duration_seconds), 0.0)
        self.broker_switch_duration.labels(status=normalized_status).observe(duration)
        key = f"{normalized_status}:{normalized_reason}"
        count = self._broker_switch_snapshot.get(key, 0.0) + 1.0
        self._broker_switch_snapshot[key] = count
        self.broker_switch_operations.labels(
            status=normalized_status,
            reason=normalized_reason,
        ).set(count)

    def snapshot(self) -> Mapping[str, object]:
        """Return the latest observed metrics for health reporting."""

        return {
            "queues": dict(self._queue_snapshot),
            "recent_runs": dict(self._run_snapshot),
            "last_dispatch_latency": self._last_dispatch_latency,
            "matching_latency": dict(self._last_matching_latency),
            "active_runs": self._active_runs_value,
            "broker_switches": dict(self._broker_switch_snapshot),
        }


_global_metrics = ObservabilityMetrics()


def get_metrics() -> ObservabilityMetrics:
    """Return the process-wide metrics collector instance."""

    return _global_metrics
