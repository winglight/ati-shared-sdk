"""Frozen New York validity and daily windows, intersected with broker calendars.

No weekday approximation authorizes an entry: Risk still requires native calendar
sessions for the selected date. The plan hash never changes on a date rollover.
"""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from .canonical import utc_datetime
from .errors import OptionDomainError, require

NY = ZoneInfo('America/New_York')


def ny_date(now):
    return now.astimezone(NY).date().isoformat()


def intraday_exit_day(details):
    policy = details.exit_policy_override or details.spec.exit_policy
    if policy.overnight != 'DENY':
        return None
    if details.intraday_close_requested_at:
        return ny_date(utc_datetime(details.intraday_close_requested_at))
    due = ny_date(utc_datetime(details.effective_due_at or policy.due_at))
    if details.entry_authorization is not None and not details.exit_policy_override and not details.effective_due_at:
        risk = details.entry_authorization.risk_evidence
        if risk is not None and risk.calendar is not None:
            return min(due, risk.calendar.query.trade_date)
    return due


def require_current_intraday_exit(details, now):
    day = intraday_exit_day(details)
    require(day is None or ny_date(now) <= day, 'EXIT_SESSION_EXPIRED',
            'The intraday exit expired. A new exit must be confirmed for the current session.')


def entry_window(spec, day):
    policy = spec.entry_policy
    schedule = policy.schedule
    if schedule is None:
        require(day == policy.trade_date, 'ENTRY_WINDOW_CLOSED', 'The confirmed trading date differs.')
        return utc_datetime(policy.valid_from), utc_datetime(policy.entry_deadline)
    require(schedule.valid_from <= day <= schedule.valid_to, 'ENTRY_WINDOW_CLOSED', 'Date is outside confirmed validity.')
    local_day = date.fromisoformat(day)
    start = datetime.combine(local_day, time.fromisoformat(schedule.entry_start), NY).astimezone(timezone.utc)
    end = datetime.combine(local_day, time.fromisoformat(schedule.entry_end), NY).astimezone(timezone.utc)
    return start, min(end, utc_datetime(spec.exit_policy.due_at) - timedelta(minutes=1))


def entry_day(spec, now, *, review=False):
    if spec.entry_policy.schedule is None:
        return spec.entry_policy.trade_date
    return max(ny_date(now), spec.entry_policy.schedule.valid_from) if review else ny_date(now)


def entry_deadline(spec, now):
    return entry_window(spec, entry_day(spec, now))[1]


def within_entry_window(spec, now):
    try:
        start, end = entry_window(spec, entry_day(spec, now))
        return start <= now < end
    except OptionDomainError:
        return False


def protection_deadline(spec, calendar):
    absolute = utc_datetime(spec.exit_policy.due_at)
    if spec.exit_policy.overnight == 'HOLD_TO_DEADLINE':
        return absolute
    # Overnight permission is re-evaluated separately before each session ends.
    return min(absolute, utc_datetime(calendar.due_at))


def matches_holding_window(spec, calendar):
    """The entry session and the planned last holding session have different clocks."""
    due = utc_datetime(spec.exit_policy.due_at)
    if spec.exit_policy.overnight == 'HOLD_TO_DEADLINE':
        first_expiry = min(leg.contract.expiry for leg in spec.legs)
        return calendar.query.trade_date < ny_date(due) <= first_expiry
    return due <= utc_datetime(calendar.due_at)


def automatic_day_eligible(spec, day, now):
    start, end = entry_window(spec, day)
    return (spec.entry_policy.schedule is not None and spec.entry_policy.mode == 'DAILY_FIRST_APPROVED'
            and utc_datetime(spec.confirmation.confirmed_at) < start and now < end)
