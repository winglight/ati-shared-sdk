"""Scheduled equity-index matching exceptions by Chicago grouping date.

These are exchange schedules, not an assertion of continuous data availability.
Never infer an exception from bars (or remove expected bars for an outage).
The source digest pins the normalized date/close transcription, not PDF bytes.
"""
from datetime import date, time
import hashlib
import json

_CME = 'https://www.cmegroup.com/'
_PGM = 'https://www.paragonglobalmarkets.com/wp-content/uploads/'
_DTN = 'https://iqhelp.dtn.com/'
_INDEX = 'https://support.ninjatrader.com/s/article/2026-Holiday-Trading-Hours?language=en_US'

# The PGM schedules use the Globex INDICES row (ES, NQ), DTN the CME
# Globex Equities row. Product scope including micros is pinned in v1.
_ROWS = (
    (_CME + 'trading-hours/files/new-years-day-2024.pdf', '2024-01-01 closed'),
    (_PGM + '2024/01/PGM_MLK-Holiday-Schedule_2024.pdf', '2024-01-15 12:00'),
    (_PGM + '2024/02/PGM_Presidents-Day-Holiday-Schedule_2024.pdf', '2024-02-19 12:00'),
    (_PGM + '2024/03/PGM_Good-Friday-Trading-Schedule_2024.pdf', '2024-03-29 closed'),
    (_PGM + '2024/05/PGM_Memorial-Day-Holiday-Schedule_2024.pdf', '2024-05-27 12:00'),
    (_DTN + 'juneteenth-2024-holiday-exchange-schedule/', '2024-06-19 12:00'),
    (_PGM + '2024/07/PGM_Independence-Day-Holiday-Schedule_2024.pdf', '2024-07-03 12:15 2024-07-04 12:00'),
    (_DTN + 'labor-day-holiday-schedule-2024/', '2024-09-02 12:00'),
    (_PGM + '2024/11/PGM_Thanksgiving-Holiday-Schedule_2024.pdf', '2024-11-28 12:00 2024-11-29 12:15'),
    (_PGM + '2024/12/PGM_Christmas-Day-Holiday-Schedule_2024.pdf', '2024-12-24 12:15 2024-12-25 closed'),
    (_PGM + '2024/12/PGM_New-Years-Day-Holiday-Schedule_2024.2025.pdf', '2025-01-01 closed'),
    # The file name says 2024. The dated exchange notice explicitly says January 9, 2025.
    (_CME + 'content/dam/cmegroup/trading-hours/files/day-of-mourning-january-9-2024.pdf', '2025-01-09 08:30'),
    (_PGM + '2025/01/PGM_MLK-Holiday-Schedule_2025.pdf', '2025-01-20 12:00'),
    (_PGM + '2025/02/PGM_Presidents-Day-Holiday-Schedule_2025.pdf', '2025-02-17 12:00'),
    (_PGM + '2025/04/PGM_Good-Friday-Trading-Schedule_2025.pdf', '2025-04-18 closed'),
    (_PGM + '2025/05/PGM_Memorial-Day-Holiday-Schedule_2025.pdf', '2025-05-26 12:00'),
    (_PGM + '2025/06/PGM_Juneteenth-Holiday-Schedule_2025.pdf', '2025-06-19 12:00'),
    (_PGM + '2025/07/PGM_Independence-Day-Holiday-Schedule_2025.pdf', '2025-07-03 12:15 2025-07-04 12:00'),
    (_PGM + '2025/08/PGM_Labor-Day-Holiday-Schedule_2025.pdf', '2025-09-01 12:00'),
    ('https://www.cannontrading.com/tools/support-resistance-levels/thanksgiving-hrs/', '2025-11-27 12:00 2025-11-28 12:15'),
    (_DTN + 'christmas-new-year-holiday-hours-2025/', '2025-12-24 12:15 2025-12-25 closed'),
    (_CME + 'trading-hours', '2026-01-01 closed'),
    (_INDEX, '2026-01-19 12:00 2026-02-16 12:00 2026-04-03 08:15 2026-05-25 12:00 '
     '2026-06-19 12:00 2026-07-03 12:00 2026-09-07 12:00 2026-11-26 12:00 '
     '2026-11-27 12:15 2026-12-24 12:15 2026-12-25 closed 2026-12-31 16:00'),
)


def _transcribe():
    closes = {}
    sources = []
    for url, row in _ROWS:
        tokens = row.split()
        values = {}
        for label, value in zip(tokens[::2], tokens[1::2], strict=True):
            day = date.fromisoformat(label)
            if day in closes or day.weekday() >= 5 or not 2024 <= day.year <= 2026:
                raise ValueError(f'invalid CME session exception: {day}')
            closes[day] = None if value == 'closed' else time.fromisoformat(value)
            values[label] = value
        payload = json.dumps(values, sort_keys=True, separators=(',', ':')).encode()
        sources.append({'url': url, 'chicagoCloses': values,
                        'normalizedScheduleSha256': hashlib.sha256(payload).hexdigest()})
    return closes, tuple(sources)


CHICAGO_CLOSES, SCHEDULE_SOURCES = _transcribe()
