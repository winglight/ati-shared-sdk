"""Convert the published Globex table (rendered plain text) to a planning CSV.

Run with YEAR SOURCE.txt DESTINATION.csv. The input must include the exact
Globex section heading and pipe-separated table, not the clearing notices.
This command never updates the verified matching calendar.
"""
import argparse
import csv
from datetime import date, timedelta
from pathlib import Path
import re
import tempfile

from .cme_outlook import WINDOWS, project_windows

_MONTHS = "January February March April May June July August September October November December".split()
_NAMES = {
    "New Year's": "New Year",
    "Dr. Martin Luther King, Jr.": "Martin Luther King Jr. Day",
    "Presidents Day": "Presidents Day", "Good Friday": "Good Friday",
    "Memorial Day": "Memorial Day", "Juneteenth": "Juneteenth",
    "Independence Day": "Independence Day", "Labor Day": "Labor Day",
    "Thanksgiving": "Thanksgiving", "Christmas": "Christmas",
    "New Year's Eve": "New Year's Eve",
}
_SPAN = re.compile(r"(?:(\d{1,2})(?: ([A-Za-z]+)(?: (\d{4}))?)? *- *)?(\d{1,2}) ([A-Za-z]+) (\d{4})(?: Markets Open)?")


def parse_schedule(year: int, text: str) -> tuple[tuple[str, str, str], ...]:
    heading = f"{year} CME Globex Trading Schedule"
    lines = [re.sub(r"^L\d+:\s*", "", row).strip(" #\t") for row in text.splitlines()]
    if lines.count(heading) != 1:
        raise ValueError("missing or ambiguous CME Globex section")
    rows = []
    for line in lines[lines.index(heading) + 1:]:
        if not line:
            continue
        fields = [item.strip() for item in line.strip("|").split("|")]
        if len(fields) < 2:
            if rows:
                break
            if re.match(r"\d{4} CME", line):
                raise ValueError("missing CME Globex table")
            continue
        label = fields[0].replace("’", "'")
        if not rows and label == "U.S. HOLIDAY":
            continue
        span = _SPAN.fullmatch(" ".join(fields[1].replace("–", "-").split()))
        if not span or label not in _NAMES:
            raise ValueError("unrecognized Globex holiday or dates")
        d1, m1, y1, d2, m2, y2 = span.groups()
        start = date(int(y1 or y2), _MONTHS.index(m1 or m2) + 1, int(d1 or d2))
        end = date(int(y2), _MONTHS.index(m2) + 1, int(d2))
        if (not start.year <= year <= end.year or not timedelta(0) <= end - start <= timedelta(days=10)
                or (rows and start.isoformat() <= rows[-1][1])):
            raise ValueError("invalid or overlapping CME dates")
        rows.append((start.isoformat(), end.isoformat(), _NAMES[label]))
    if (len(rows) != len(_NAMES) or {row[2] for row in rows} != set(_NAMES.values())
            or rows[0][0] > f"{year}-01-01" or rows[-1][1] < f"{year}-12-31"):
        raise ValueError("incomplete CME annual schedule")
    return tuple(rows)


def export_schedule(year: int, source: Path, destination: Path) -> None:
    windows = parse_schedule(year, source.read_text(encoding="utf-8-sig"))
    if year in WINDOWS and windows != WINDOWS[year]:
        raise ValueError("published dates differ from reviewed windows, review changes before replacing")
    rows = project_windows(year, windows)
    with tempfile.NamedTemporaryFile(mode="w", dir=destination.parent, delete=False,
                                     newline="", encoding="utf-8-sig") as stream:
        temporary = Path(stream.name)
        try:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
            stream.flush()
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("year", type=int)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    export_schedule(**vars(parser.parse_args()))
