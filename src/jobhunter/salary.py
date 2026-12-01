"""Salary view (feature 8): typical pay for your titles and cities, from jobs that list one.

Only Indian salaries per year are used ("₹4.2L–₹6.2L a year" from Adzuna, "5-6 Lacs PA" from
Naukri). Each job counts once, at the middle of its range; values that cannot be a yearly
salary and ranges too wide to mean anything are left out. Most jobs list no pay, so the
page says how many salaries each line is based on.
"""

import math
import re
import statistics
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from jobhunter.matching.filters import title_score

MIN_LAKH = 1.5
MAX_LAKH = 150.0
MAX_SPREAD = 5.0  # a range whose top is more than 5x its bottom says little
MIN_JOBS = 3
MAX_CITIES = 6
OVERALL = "All your matching jobs"

_NOT_YEARLY_RUPEES = re.compile(r"\$|month|hour|per task|\bk\b|\dk", re.I)
_LAKH_UNIT = re.compile(r"\d\s*(?:l\b|lacs?\b|lakhs?\b|lpa\b)", re.I)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def parse_lakhs(text: str | None) -> float | None:
    """The middle of a yearly Indian salary in lakhs, or None when it cannot be used."""
    if not text or _NOT_YEARLY_RUPEES.search(text) or not _LAKH_UNIT.search(text):
        return None
    numbers = [float(n) for n in _NUMBER.findall(text)[:2]]
    low, high = min(numbers), max(numbers)
    if low <= 0 or high / low > MAX_SPREAD:
        return None
    middle = (low + high) / 2
    return middle if MIN_LAKH <= middle <= MAX_LAKH else None


def format_lakh(value: float) -> str:
    """12.0 -> "₹12L", 4.25 -> "₹4.3L"."""
    rounded = math.floor(value * 10 + 0.5) / 10
    return f"₹{rounded:.1f}".removesuffix(".0") + "L"


@dataclass(frozen=True)
class SalaryLine:
    label: str
    jobs: int
    low: float  # lakhs a year: bottom of the middle half
    median: float
    high: float  # top of the middle half


@dataclass(frozen=True)
class SalaryReport:
    listed: int  # jobs that list any salary
    used: int  # of those, usable yearly rupee salaries
    overall: SalaryLine | None
    by_title: tuple[SalaryLine, ...]
    by_city: tuple[SalaryLine, ...]


def _line(label: str, values: list[float]) -> SalaryLine | None:
    if len(values) < MIN_JOBS:
        return None
    low, median, high = statistics.quantiles(values, n=4, method="inclusive")
    return SalaryLine(label, len(values), low, median, high)


def salary_report(rows: Iterable[tuple[str, str | None, str | None]],
                  titles: list[str]) -> SalaryReport:
    """From (job title, city, salary text) of the user's matching jobs and their titles."""
    listed, usable = 0, []
    for title, city, text in rows:
        listed += 1
        lakhs = parse_lakhs(text)
        if lakhs is not None:
            usable.append((title, city, lakhs))
    by_title = [_line(t, [v for jt, _, v in usable if title_score(jt, [t]) == 1.0])
                for t in titles]
    cities = Counter(city for _, city, _ in usable if city)
    by_city = [_line(c, [v for _, jc, v in usable if jc == c])
               for c, _ in cities.most_common(MAX_CITIES)]
    return SalaryReport(listed, len(usable), _line(OVERALL, [v for *_, v in usable]),
                        tuple(g for g in by_title if g), tuple(g for g in by_city if g))
