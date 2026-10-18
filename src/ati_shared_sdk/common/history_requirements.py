"""Typed, composable history requirements for workflow feature computations."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, time
from typing import Any, Mapping
from zoneinfo import ZoneInfo


HISTORY_REQUIREMENT_VERSION = "history_requirement.v1"


@dataclass(frozen=True, order=True)
class SessionTimeHistoryWindow:
    sessions: int
    session_timezone: str
    bucket_minutes: int
    include_current: bool = False
    minimum_comparable_sessions: int | None = None
    active_session_open: str | None = None
    active_session_close: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.sessions, bool) or self.sessions < 1:
            raise ValueError("sessions must be a positive integer")
        if not self.session_timezone.strip():
            raise ValueError("session_timezone is required")
        if isinstance(self.bucket_minutes, bool) or self.bucket_minutes < 1 or 1440 % self.bucket_minutes:
            raise ValueError("bucket_minutes must be a positive divisor of 1440")
        minimum = self.minimum_comparable_sessions
        if minimum is not None and (isinstance(minimum, bool) or minimum < 1 or minimum > self.sessions):
            raise ValueError("minimum_comparable_sessions must be between 1 and sessions")

        if (self.active_session_open is None) != (self.active_session_close is None):
            raise ValueError("active session open and close must be supplied together")
        if self.active_session_open is not None:
            if not isinstance(self.active_session_open, str) or not isinstance(self.active_session_close, str):
                raise ValueError("active session bounds must be local time strings")
            opened, closed = time.fromisoformat(self.active_session_open), time.fromisoformat(self.active_session_close)
            if opened.tzinfo or closed.tzinfo or opened >= closed:
                raise ValueError("active session must be ordered local times")

    def active_at(self, timestamp: datetime) -> bool:
        if self.active_session_open is None:
            return True
        local = timestamp.astimezone(ZoneInfo(self.session_timezone)).time()
        return time.fromisoformat(self.active_session_open) <= local <= time.fromisoformat(self.active_session_close)

    @property
    def key(self) -> tuple[str, int, bool, str, str]:
        return (self.session_timezone, self.bucket_minutes, self.include_current,
                self.active_session_open or "", self.active_session_close or "")

    def merged_with(self, other: "SessionTimeHistoryWindow") -> "SessionTimeHistoryWindow":
        if self.key != other.key:
            raise ValueError("Only equivalent session-time windows can be merged")
        sessions = max(self.sessions, other.sessions)
        return SessionTimeHistoryWindow(
            sessions=sessions,
            session_timezone=self.session_timezone,
            bucket_minutes=self.bucket_minutes,
            include_current=self.include_current,
            active_session_open=self.active_session_open,
            active_session_close=self.active_session_close,
            minimum_comparable_sessions=max(
                self.minimum_comparable_sessions or self.sessions,
                other.minimum_comparable_sessions or other.sessions,
            ),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "type": "session_time",
            "sessions": self.sessions,
            "sessionTimezone": self.session_timezone,
            "bucketMinutes": self.bucket_minutes,
            "includeCurrent": self.include_current,
            "minimumComparableSessions": self.minimum_comparable_sessions or self.sessions,
            **({"activeSessionOpen": self.active_session_open, "activeSessionClose": self.active_session_close}
               if self.active_session_open is not None else {}),
        }


@dataclass(frozen=True)
class HistoryRequirement:
    bar_warmup: int = 0
    calendar_windows: tuple[SessionTimeHistoryWindow, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if isinstance(self.bar_warmup, bool) or self.bar_warmup < 0:
            raise ValueError("bar_warmup must be a non-negative integer")
        keys = [item.key for item in self.calendar_windows]
        if len(keys) != len(set(keys)):
            raise ValueError("calendar_windows must have unique session-time identities")

    @classmethod
    def bars(cls, count: int) -> "HistoryRequirement":
        return cls(bar_warmup=max(int(count), 0))

    @classmethod
    def coerce(cls, value: "HistoryRequirement | int | Mapping[str, Any] | None") -> "HistoryRequirement":
        if value is None:
            return cls()
        if isinstance(value, cls):
            return value
        if isinstance(value, bool):
            raise ValueError("history requirement cannot be boolean")
        if isinstance(value, int):
            return cls.bars(value)
        if not isinstance(value, Mapping):
            raise ValueError("history requirement must be an integer or object")
        contract_version = value.get("contractVersion")
        if contract_version is not None and contract_version != HISTORY_REQUIREMENT_VERSION:
            raise ValueError(
                f"history requirement contractVersion must be {HISTORY_REQUIREMENT_VERSION}"
            )
        bar_warmup = value.get("barWarmup", value.get("defaultBars", 0))
        raw_windows = value.get("calendarWindows") or []
        if not isinstance(raw_windows, list):
            raise ValueError("calendarWindows must be an array")
        windows: list[SessionTimeHistoryWindow] = []
        for raw in raw_windows:
            if not isinstance(raw, Mapping) or raw.get("type") != "session_time":
                raise ValueError("Only session_time calendar windows are supported")
            windows.append(
                SessionTimeHistoryWindow(
                    sessions=int(raw.get("sessions") or 0),
                    session_timezone=str(raw.get("sessionTimezone") or ""),
                    bucket_minutes=int(raw.get("bucketMinutes") or 0),
                    include_current=bool(raw.get("includeCurrent", False)),
                    active_session_open=raw.get("activeSessionOpen"),
                    active_session_close=raw.get("activeSessionClose"),
                    minimum_comparable_sessions=int(
                        raw.get("minimumComparableSessions") or raw.get("sessions") or 0
                    ),
                )
            )
        return cls(bar_warmup=max(int(bar_warmup or 0), 0), calendar_windows=tuple(windows))

    def union(self, *others: "HistoryRequirement") -> "HistoryRequirement":
        bar_warmup = self.bar_warmup
        windows: dict[tuple[str, int, bool, str, str], SessionTimeHistoryWindow] = {
            item.key: item for item in self.calendar_windows
        }
        for other in others:
            bar_warmup = max(bar_warmup, other.bar_warmup)
            for item in other.calendar_windows:
                existing = windows.get(item.key)
                windows[item.key] = item if existing is None else existing.merged_with(item)
        return HistoryRequirement(
            bar_warmup=bar_warmup,
            calendar_windows=tuple(sorted(windows.values(), key=lambda item: item.key)),
        )

    def then(self, downstream: "HistoryRequirement") -> "HistoryRequirement":
        """Compose two dependent computations along one causal DAG path."""

        combined = self.union(downstream)
        return HistoryRequirement(
            bar_warmup=self.bar_warmup + downstream.bar_warmup,
            calendar_windows=combined.calendar_windows,
        )

    @property
    def has_calendar_windows(self) -> bool:
        return bool(self.calendar_windows)

    @property
    def legacy_bar_count(self) -> int:
        """Bars-only compatibility view; calendar windows are intentionally not guessed."""

        return self.bar_warmup

    def as_dict(self, *, config_dependent: bool | None = None) -> dict[str, Any]:
        result: dict[str, Any] = {
            "contractVersion": HISTORY_REQUIREMENT_VERSION,
            "barWarmup": self.bar_warmup,
            "defaultBars": self.bar_warmup,
            "calendarWindows": [item.as_dict() for item in self.calendar_windows],
        }
        if config_dependent is not None:
            result["configDependent"] = config_dependent
        return result


EMPTY_HISTORY_REQUIREMENT = HistoryRequirement()


@dataclass(frozen=True)
class HistoryCoverageGap:
    requirement_type: str
    required: int
    available: int
    missing: int
    session_timezone: str | None = None
    bucket_minutes: int | None = None
    bucket_label: str | None = None

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "type": self.requirement_type,
            "required": self.required,
            "available": self.available,
            "missing": self.missing,
        }
        if self.session_timezone is not None:
            result["sessionTimezone"] = self.session_timezone
        if self.bucket_minutes is not None:
            result["bucketMinutes"] = self.bucket_minutes
        if self.bucket_label is not None:
            result["bucketLabel"] = self.bucket_label
        return result


@dataclass(frozen=True)
class HistoryCoverageReport:
    requirement: HistoryRequirement
    evaluation_index: int
    gaps: tuple[HistoryCoverageGap, ...] = ()

    @property
    def ready(self) -> bool:
        return not self.gaps

    def as_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "evaluationIndex": self.evaluation_index,
            "requirement": self.requirement.as_dict(),
            "gaps": [gap.as_dict() for gap in self.gaps],
        }


class HistoryCoveragePlanner:
    """Shared time-aware acquisition estimate and readiness validator."""

    _TIMESTAMP_FIELDS = ("eventTime", "timestamp", "time", "start", "end")

    def evaluate_live(
        self,
        rows: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
        requirement: HistoryRequirement,
    ) -> HistoryCoverageReport:
        """Admit the latest causal row using only currently active features.

        Inactive calendar features emit no value and cannot require a comparable
        bucket outside their own session. Keep raw rows for upstream indicators
        and retain ordinary bar warmup even when every calendar window is inactive.
        Readiness here is for this row only: callers must recheck on every live
        evaluation, especially the first active row. It is not a promise that the
        next session is warmed. Batch/backtest callers must use first_evaluation;
        evaluate remains the strict per-row coverage validator.
        """
        if not rows:
            return self.evaluate(rows, requirement)
        target = self._timestamp(rows[-1])
        active_requirement = HistoryRequirement(
            bar_warmup=requirement.bar_warmup,
            calendar_windows=tuple(
                window for window in requirement.calendar_windows if window.active_at(target)
            ),
        )
        report = self.evaluate(rows, active_requirement)
        # Preserve the declared contract in diagnostics, not a permanently relaxed
        # requirement that could accidentally be reused at the next active row.
        return HistoryCoverageReport(requirement, report.evaluation_index, report.gaps)

    def first_evaluation(self, rows, requirement: HistoryRequirement, evaluation_start: datetime) -> HistoryCoverageReport:
        """Check every calendar feature at its own first applicable causal row.

        Raw source rows remain intact for upstream indicators. A calendar feature
        inactive at the batch boundary must not hide a later active history gap.
        """
        stamps = [self._timestamp(row) for row in rows]
        if any(b <= a for a, b in zip(stamps, stamps[1:])):
            raise ValueError("history_coverage_invalid: historical bar timestamps must be unique and increasing")
        if not stamps:
            return self.evaluate((), requirement)
        boundary = evaluation_start.astimezone(UTC) if evaluation_start.tzinfo else evaluation_start.replace(tzinfo=UTC)
        first = next((i for i, stamp in enumerate(stamps) if stamp >= boundary), None)
        if first is None:
            # Context-only source: retain the existing last-causal-row obligation.
            return self.evaluate(tuple(rows), requirement)
        gaps = list(self.evaluate(tuple(rows[:first + 1]), HistoryRequirement.bars(requirement.bar_warmup)).gaps)
        reported = first
        for window in requirement.calendar_windows:
            index = next((i for i in range(first, len(rows)) if window.active_at(stamps[i])), None)
            if index is None:
                # No evaluation of this feature occurs in this batch.
                continue
            report = self.evaluate(tuple(rows[:index + 1]), HistoryRequirement(requirement.bar_warmup, (window,)))
            if report.gaps and not gaps:
                reported = index
            gaps.extend(report.gaps)
        return HistoryCoverageReport(requirement, reported, tuple(gaps))

    @staticmethod
    def conservative_start(
        end: datetime,
        requirement: HistoryRequirement,
        *,
        bar_interval_seconds: int | None = None,
    ) -> datetime:
        normalized_end = end if end.tzinfo is not None else end.replace(tzinfo=UTC)
        calendar_days = max(
            (
                # Weekends, ordinary exchange holidays, and a safety margin are
                # intentionally represented as elapsed time rather than bars.
                max(window.sessions * 3, window.sessions + 7)
                for window in requirement.calendar_windows
            ),
            default=0,
        )
        # ``bar_warmup`` belongs before the earliest comparable calendar
        # sample, not merely before the evaluation row.  Add it outside the
        # calendar window so a request boundary cannot leave the first selected
        # session one or two upstream bars short.  The gap factor covers normal
        # intraday/session closures while readiness remains timestamp-validated.
        warmup_seconds = 0
        if bar_interval_seconds is not None:
            if isinstance(bar_interval_seconds, bool) or bar_interval_seconds < 1:
                raise ValueError("bar_interval_seconds must be a positive integer")
            warmup_seconds = requirement.bar_warmup * bar_interval_seconds * 3
        return normalized_end.astimezone(UTC) - timedelta(
            days=calendar_days,
            seconds=warmup_seconds,
        )

    def evaluate(
        self,
        rows: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
        requirement: HistoryRequirement,
        *,
        evaluation_index: int | None = None,
    ) -> HistoryCoverageReport:
        if not rows:
            gap_count = max(requirement.bar_warmup, 1 if requirement.calendar_windows else 0)
            return HistoryCoverageReport(
                requirement=requirement,
                evaluation_index=0,
                gaps=(HistoryCoverageGap("bars", gap_count, 0, gap_count),) if gap_count else (),
            )
        index = len(rows) - 1 if evaluation_index is None else evaluation_index
        if index < 0 or index >= len(rows):
            raise ValueError("evaluation_index is outside the supplied rows")
        timestamps = [self._timestamp(row) for row in rows]
        target = timestamps[index]
        gaps: list[HistoryCoverageGap] = []
        if index < requirement.bar_warmup and not requirement.calendar_windows:
            gaps.append(
                HistoryCoverageGap(
                    "bars",
                    requirement.bar_warmup,
                    index,
                    requirement.bar_warmup - index,
                )
            )
        for window in requirement.calendar_windows:
            zone = ZoneInfo(window.session_timezone)
            target_local = target.astimezone(zone)
            target_bucket = self._bucket(target_local, window.bucket_minutes)
            target_session = target_local.date()
            comparable: dict[Any, int] = {}
            active_open = time.fromisoformat(window.active_session_open) if window.active_session_open is not None else None
            active_close = time.fromisoformat(window.active_session_close) if window.active_session_close is not None else None
            for row_index, timestamp in enumerate(timestamps[: index + 1]):
                local = timestamp.astimezone(zone)
                if active_open is not None and not active_open <= local.time() <= active_close:
                    continue
                if self._bucket(local, window.bucket_minutes) != target_bucket:
                    continue
                session = local.date()
                if not window.include_current and session == target_session:
                    continue
                if session > target_session:
                    continue
                comparable.setdefault(session, row_index)
            available_sessions = len(comparable)
            minimum = window.minimum_comparable_sessions or window.sessions
            if available_sessions < minimum:
                gaps.append(
                    HistoryCoverageGap(
                        "session_time",
                        minimum,
                        available_sessions,
                        minimum - available_sessions,
                        session_timezone=window.session_timezone,
                        bucket_minutes=window.bucket_minutes,
                        bucket_label=f"{target_bucket // 60:02d}:{target_bucket % 60:02d}",
                    )
                )
                continue
            selected_sessions = sorted(comparable)[-window.sessions :]
            earliest_index = min(comparable[session] for session in selected_sessions)
            available_warmup = earliest_index
            if available_warmup < requirement.bar_warmup:
                gaps.append(
                    HistoryCoverageGap(
                        "bars_before_calendar_window",
                        requirement.bar_warmup,
                        available_warmup,
                        requirement.bar_warmup - available_warmup,
                        session_timezone=window.session_timezone,
                        bucket_minutes=window.bucket_minutes,
                        bucket_label=f"{target_bucket // 60:02d}:{target_bucket % 60:02d}",
                    )
                )
        return HistoryCoverageReport(
            requirement=requirement,
            evaluation_index=index,
            gaps=tuple(gaps),
        )

    @classmethod
    def _timestamp(cls, row: Mapping[str, Any]) -> datetime:
        value = next((row.get(field) for field in cls._TIMESTAMP_FIELDS if row.get(field) is not None), None)
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, str) and value.strip():
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        else:
            raise ValueError("history coverage rows require an ISO timestamp")
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    @staticmethod
    def _bucket(value: datetime, bucket_minutes: int) -> int:
        minute = value.hour * 60 + value.minute
        return minute - (minute % bucket_minutes)


__all__ = [
    "EMPTY_HISTORY_REQUIREMENT",
    "HISTORY_REQUIREMENT_VERSION",
    "HistoryRequirement",
    "HistoryCoverageGap",
    "HistoryCoveragePlanner",
    "HistoryCoverageReport",
    "SessionTimeHistoryWindow",
]
