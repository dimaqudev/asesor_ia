"""Fiscal calendar shared by the documents and the financial facts of knowledge.db (SPEC-company-db)."""
from __future__ import annotations

from datetime import date, timedelta

QUARTER = 365.25 / 4
FYE_TOLERANCE = timedelta(days=7)      # 52/53-week calendars end within a week of the nominal date


# ------------------------------------------------------------------------------------------- fiscal calendar
def _fye(year: int, fiscal_year_end: str) -> date:
    month, day = (int(x) for x in fiscal_year_end.split("-"))
    return date(year, month, day)


def fiscal_year_of(d: date, fiscal_year_end: str) -> int:
    """Fiscal year = calendar year in which that fiscal year ends (AAPL FY2026 ends 2026-09-26, NVDA FY2026 ends
    2026-01-25). A date up to a week after the nominal year end still belongs to that year (52/53-week years)."""
    year = d.year - 1
    while d > _fye(year, fiscal_year_end) + FYE_TOLERANCE:
        year += 1
    return year


def fiscal_quarter_of(d: date, fiscal_year_end: str) -> tuple[int, int | None]:
    """(fiscal_year, quarter 1..4) of a period END date; quarter is None when d is not near a quarter end."""
    fy = fiscal_year_of(d, fiscal_year_end)
    days = (d - _fye(fy - 1, fiscal_year_end)).days
    q = max(1, min(4, round(days / QUARTER)))
    return fy, (q if abs(days - q * QUARTER) <= 12 else None)
