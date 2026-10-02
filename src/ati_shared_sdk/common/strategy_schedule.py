"""Strategy scheduling utilities."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
import logging
from typing import Iterable, List, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ati_shared_sdk.common.market_hours import is_market_open, next_market_open

__all__ = ["TimeWindow", "StrategySchedule", "StrategyRuntimeConfig"]


LOGGER = logging.getLogger(__name__)

DEFAULT_TIMEZONE = "UTC"
NEW_YORK_TIMEZONE = "America/New_York"
_NEW_YORK_TZINFO: ZoneInfo | None = None


def _resolve_new_york_tzinfo() -> ZoneInfo:
    global _NEW_YORK_TZINFO
    if _NEW_YORK_TZINFO is not None:
        return _NEW_YORK_TZINFO
    try:
        tzinfo = ZoneInfo(NEW_YORK_TIMEZONE)
    except ZoneInfoNotFoundError:
        LOGGER.warning(
            "Unknown timezone '%s'; defaulting weekend checks to UTC", NEW_YORK_TIMEZONE
        )
        tzinfo = ZoneInfo(DEFAULT_TIMEZONE)
    _NEW_YORK_TZINFO = tzinfo
    return tzinfo


def _to_timezone(moment: datetime, tzinfo: ZoneInfo) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=tzinfo)
    return moment.astimezone(tzinfo)


def _coerce_time(value: time | str) -> time:
    if isinstance(value, time):
        return value
    if isinstance(value, str):
        parts = value.strip().split(":")
        if not 1 <= len(parts) <= 3:
            raise ValueError(f"Invalid time string: {value!r}")
        try:
            hour = int(parts[0])
            minute = int(parts[1]) if len(parts) > 1 else 0
            second = int(parts[2]) if len(parts) > 2 else 0
        except ValueError as exc:  # pragma: no cover - defensive
            raise ValueError(f"Invalid time component in {value!r}") from exc
        if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
            raise ValueError(f"Time components out of range in {value!r}")
        return time(hour, minute, second)
    raise TypeError(f"Unsupported time value: {value!r}")


@dataclass(frozen=True, slots=True)
class TimeWindow:
    """Represents a daily time window for strategy activation."""

    start: time
    end: time

    def __post_init__(self) -> None:
        start = _coerce_time(self.start)
        end = _coerce_time(self.end)
        if start >= end:
            raise ValueError("start must be earlier than end")
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)

    @classmethod
    def full_day(cls) -> "TimeWindow":
        """Return a window that spans the entire day."""

        return cls(time(0, 0, 0), time(23, 59, 59))

    def contains(self, target: time) -> bool:
        """Return True if *target* is inside this window."""

        return self.start <= target < self.end


@dataclass(slots=True)
class StrategySchedule:
    """Collection of windows describing when a strategy may run."""

    windows: List[TimeWindow] = field(default_factory=lambda: [TimeWindow.full_day()])
    skip_weekends: bool = True
    timezone: str | None = DEFAULT_TIMEZONE
    _tzinfo: ZoneInfo | None = field(default=None, init=False, repr=False, compare=False)
    _timezone_inferred: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        coerced = [self._coerce_window(window) for window in self.windows]
        if not coerced:
            coerced = [TimeWindow.full_day()]
        coerced.sort(key=lambda window: window.start)
        self.windows = coerced
        self._apply_timezone(self.timezone)

    @staticmethod
    def _coerce_window(window: TimeWindow | Sequence[time | str]) -> TimeWindow:
        if isinstance(window, TimeWindow):
            return window
        if isinstance(window, Sequence) and len(window) == 2:
            start, end = window
            return TimeWindow(_coerce_time(start), _coerce_time(end))
        raise TypeError("windows entries must be TimeWindow or (start, end) sequences")

    def add_window(self, window: TimeWindow | Sequence[time | str]) -> None:
        """Append an additional active window."""

        coerced = self._coerce_window(window)
        self.windows.append(coerced)
        self.windows.sort(key=lambda item: item.start)

    def is_active_at(
        self,
        moment: datetime,
        *,
        symbol: str | None = None,
        exchange: str | None = None,
        sec_type: str | None = None,
    ) -> bool:
        """Return True if the strategy is allowed to run at *moment*."""

        tzinfo = self.get_tzinfo()
        moment = _to_timezone(moment, tzinfo)
        if self.skip_weekends:
            if not is_market_open(
                _to_timezone(moment, _resolve_new_york_tzinfo()),
                symbol=symbol,
                exchange=exchange,
                sec_type=sec_type,
            ):                
                return False
        current_time = moment.time()
        return any(window.contains(current_time) for window in self.windows)

    def is_market_open(
        self,
        moment: datetime,
        *,
        symbol: str | None = None,
        exchange: str | None = None,
        sec_type: str | None = None,
    ) -> bool:
        tzinfo = self.get_tzinfo()
        moment = _to_timezone(moment, tzinfo)
        return is_market_open(
            _to_timezone(moment, _resolve_new_york_tzinfo()),
            symbol=symbol,
            exchange=exchange,
            sec_type=sec_type,
        )

    def next_market_open(
        self,
        moment: datetime,
        *,
        symbol: str | None = None,
        exchange: str | None = None,
        sec_type: str | None = None,
    ) -> datetime:
        tzinfo = self.get_tzinfo()
        local_moment = _to_timezone(moment, tzinfo)
        return next_market_open(
            _to_timezone(local_moment, _resolve_new_york_tzinfo()),
            symbol=symbol,
            exchange=exchange,
            sec_type=sec_type,
        )

    def next_active_at(
        self,
        moment: datetime,
        *,
        symbol: str | None = None,
        exchange: str | None = None,
        sec_type: str | None = None,
        lookahead: timedelta = timedelta(days=14),
    ) -> datetime | None:
        if self.is_active_at(
            moment,
            symbol=symbol,
            exchange=exchange,
            sec_type=sec_type,
        ):
            return moment
        cursor = moment + timedelta(minutes=1)
        deadline = moment + lookahead
        while cursor <= deadline:
            if self.is_active_at(
                cursor,
                symbol=symbol,
                exchange=exchange,
                sec_type=sec_type,
            ):
                return cursor
            cursor += timedelta(minutes=1)
        return None

    def describe(self) -> List[dict]:
        """Return a serializable description of the schedule."""

        description: List[dict] = []
        for window in self.windows:
            description.append(
                {
                    "start": window.start.strftime("%H:%M:%S"),
                    "end": window.end.strftime("%H:%M:%S"),
                }
            )
        return description

    def get_tzinfo(self) -> ZoneInfo:
        tzinfo = self._tzinfo
        if tzinfo is not None:
            return tzinfo
        timezone_name = self.timezone
        if not isinstance(timezone_name, str) or not timezone_name.strip():
            self._apply_timezone(None)
            return self._tzinfo  # type: ignore[return-value]
        try:
            tzinfo = self._load_zoneinfo(timezone_name.strip())
        except ZoneInfoNotFoundError:
            LOGGER.warning(
                "Unknown timezone '%s'; defaulting strategy schedule to UTC", timezone_name
            )
            self._apply_timezone(None)
            return self._tzinfo  # type: ignore[return-value]
        self._tzinfo = tzinfo
        return tzinfo

    def set_timezone(self, timezone_name: str | None) -> None:
        """Update the timezone used by the schedule."""

        self._apply_timezone(timezone_name)

    # ------------------------------------------------------------------
    def was_timezone_inferred(self) -> bool:
        """Return ``True`` if the timezone fell back to the default value."""

        return self._timezone_inferred

    def _apply_timezone(self, timezone_name: str | None) -> None:
        cleaned = self._normalise_timezone(timezone_name)
        inferred = cleaned != (timezone_name or "").strip()
        try:
            tzinfo = self._load_zoneinfo(cleaned)
        except ZoneInfoNotFoundError:
            LOGGER.warning(
                "Unknown timezone '%s'; defaulting strategy schedule to UTC", cleaned
            )
            cleaned = DEFAULT_TIMEZONE
            tzinfo = self._load_zoneinfo(cleaned)
            inferred = True
        self.timezone = cleaned
        self._tzinfo = tzinfo
        self._timezone_inferred = inferred

    @staticmethod
    def _normalise_timezone(timezone_name: str | None) -> str:
        if timezone_name is None:
            return DEFAULT_TIMEZONE
        text = timezone_name.strip()
        return text or DEFAULT_TIMEZONE

    @staticmethod
    def _load_zoneinfo(timezone_name: str) -> ZoneInfo:
        return ZoneInfo(timezone_name)


@dataclass(slots=True)
class StrategyRuntimeConfig:
    """Represents configurable runtime options for a strategy."""

    name: str
    schedule: StrategySchedule = field(default_factory=StrategySchedule)
    timezone: str | None = DEFAULT_TIMEZONE
    primary_symbol: str | None = None
    primary_exchange: str | None = None
    primary_sec_type: str | None = None
    _tzinfo: ZoneInfo | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.schedule, StrategySchedule):
            self.schedule = StrategySchedule()
        if self.timezone is None:
            self.timezone = self.schedule.timezone
        else:
            self.schedule.set_timezone(self.timezone)
            self.timezone = self.schedule.timezone

    def is_available(
        self,
        moment: datetime | None = None,
        *,
        symbol: str | None = None,
        exchange: str | None = None,
        sec_type: str | None = None,
    ) -> bool:
        """Return True if the strategy may start at *moment* (default now)."""

        tzinfo = self.get_tzinfo()
        if moment is None:
            moment = datetime.now(tzinfo)
        elif moment.tzinfo is None:
            moment = moment.replace(tzinfo=tzinfo)
        else:
            moment = moment.astimezone(tzinfo)
        resolved_symbol = symbol if symbol is not None else self.primary_symbol
        resolved_exchange = exchange if exchange is not None else self.primary_exchange
        resolved_sec_type = sec_type if sec_type is not None else self.primary_sec_type
        return self.schedule.is_active_at(
            moment,
            symbol=resolved_symbol,
            exchange=resolved_exchange,
            sec_type=resolved_sec_type,
        )

    def update_schedule(
        self,
        *,
        windows: Iterable[TimeWindow | Sequence[time | str]] | None = None,
        skip_weekends: bool | None = None,
        timezone: str | None = None,
    ) -> None:
        """Update the configured schedule in-place."""

        if windows is not None:
            coerced = [StrategySchedule._coerce_window(window) for window in windows]
            coerced.sort(key=lambda window: window.start)
            self.schedule.windows = coerced or [TimeWindow.full_day()]
        if skip_weekends is not None:
            self.schedule.skip_weekends = bool(skip_weekends)
        if timezone is not None:
            self.set_timezone(timezone)

    def get_tzinfo(self) -> ZoneInfo:
        tzinfo = self._tzinfo
        if tzinfo is not None:
            return tzinfo
        if self.schedule is not None:
            if self.timezone is not None and self.schedule.timezone != self.timezone:
                self.schedule.set_timezone(self.timezone)
            tzinfo = self.schedule.get_tzinfo()
            self.timezone = self.schedule.timezone
            self._tzinfo = tzinfo
            return tzinfo
        cleaned = StrategySchedule._normalise_timezone(self.timezone)
        try:
            tzinfo = StrategySchedule._load_zoneinfo(cleaned)
        except ZoneInfoNotFoundError:
            LOGGER.warning(
                "Unknown timezone '%s'; defaulting runtime config to UTC", cleaned
            )
            cleaned = DEFAULT_TIMEZONE
            tzinfo = StrategySchedule._load_zoneinfo(cleaned)
        self.timezone = cleaned
        self._tzinfo = tzinfo
        return tzinfo

    def set_timezone(self, timezone_name: str | None) -> None:
        self.schedule.set_timezone(timezone_name)
        self.timezone = self.schedule.timezone
        self._tzinfo = self.schedule.get_tzinfo()
