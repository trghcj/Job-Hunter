"""Salary view: reading Indian salary texts and typical ranges for your titles and cities."""

import pytest

from jobhunter.salary import MIN_JOBS, format_lakh, parse_lakhs, salary_report


@pytest.mark.parametrize("text, lakhs", [
    ("₹4.2L–₹6.2L a year", 5.2),       # Adzuna range
    ("₹25L a year", 25.0),             # Adzuna single value
    ("₹15L-₹25L a year", 20.0),        # plain hyphen
    ("35-50 Lacs PA", 42.5),           # Naukri
    ("1.75-3.25 Lacs PA", 2.5),
    ("6 Lacs P.A.", 6.0),
    ("8-12 LPA", 10.0),
    ("10 lakh per annum", 10.0),
])
def test_parse_rupee_salaries(text, lakhs):
    assert parse_lakhs(text) == pytest.approx(lakhs)


@pytest.mark.parametrize("text", [
    None, "", "$3.5k–$5k/month", "OTE $25k - $35k", "$50-$75 /hour", "70K-80K",
    "₹0.4L a year",          # too low to be a yearly salary
    "₹1L–₹21L a year",       # range too wide to mean anything
    "₹200L–₹300L a year",    # too high
    "Not disclosed", "₹50,000 a month",
])
def test_unusable_salaries_skipped(text):
    assert parse_lakhs(text) is None


def rows(*items):
    return [(title, city, text) for title, city, text in items]


def test_overall_median_and_middle_half():
    report = salary_report(rows(
        ("Python Developer", "Pune", "₹4L–₹6L a year"),       # 5
        ("Python Developer", "Pune", "₹6L–₹8L a year"),       # 7
        ("Backend Engineer", "Bengaluru", "₹8L–₹12L a year"),  # 10
        ("Backend Engineer", "Bengaluru", "₹12L–₹16L a year"),  # 14
        ("Data Analyst", None, "$5k/month"),                  # not rupees
    ), ["Python Developer", "Backend Engineer"])
    assert (report.listed, report.used) == (5, 4)
    o = report.overall
    assert (o.label, o.jobs, o.median) == ("All your matching jobs", 4, 8.5)
    assert o.low == pytest.approx(6.5) and o.high == pytest.approx(11.0)


def test_groups_by_title_and_city_need_three_jobs():
    data = [("Senior Python Developer", "Pune", f"₹{n}L a year") for n in (5, 6, 7)]
    data += [("Backend Engineer", "Bengaluru", f"₹{n}L a year") for n in (10, 12)]
    report = salary_report(rows(*data), ["Python Developer", "Backend Engineer", "Go Dev"])
    assert [(g.label, g.jobs, g.median) for g in report.by_title] == [
        ("Python Developer", 3, 6.0)]
    assert [(g.label, g.jobs) for g in report.by_city] == [("Pune", 3)]
    assert MIN_JOBS == 3


def test_cities_busiest_first_and_unknown_city_left_out():
    data = [("Dev", "Pune", "₹5L a year")] * 3 + [("Dev", "Hyderabad", "₹9L a year")] * 4
    data += [("Dev", None, "₹7L a year")] * 5
    report = salary_report(rows(*data), ["Dev"])
    assert [g.label for g in report.by_city] == ["Hyderabad", "Pune"]
    assert report.overall.jobs == 12


def test_too_few_salaries():
    report = salary_report(rows(("Dev", "Pune", "₹5L a year")), ["Dev"])
    assert report.overall is None and report.used == 1


@pytest.mark.parametrize("value, text", [(12.0, "₹12L"), (4.25, "₹4.3L"), (6.5, "₹6.5L")])
def test_format_lakh(value, text):
    assert format_lakh(value) == text
