"""
Bikram Sambat (Nepali calendar) -> Gregorian (AD) conversion.

Only used as a FALLBACK: real announcement dates come from `actionDate`
(already in AD) for the large majority of rows. This is only needed for:
  (a) `period_end` — the last day of a BS fiscal quarter, used as the base
      for estimating an announcement date when `actionDate` is missing.

NEPSE fiscal years run Shrawan 1 -> Ashadh end (mid-July to mid-July).
Quarters:
    Q1: Shrawan-Ashwin   (BS months 4-6)
    Q2: Kartik-Poush     (BS months 7-9)
    Q3: Magh-Chaitra     (BS months 10-12)
    Q4: Baisakh-Ashadh, NEXT BS year (BS months 1-3)

A quarter's end date is computed as (start of the NEXT quarter) - 1 day,
which sidesteps needing a full BS month-length table — only the first day
of a BS month is ever converted here.

This uses a small hand-rolled BS->AD table (average month lengths), which
can be off by a day or two in some years. That's immaterial here since it
only feeds an already-approximate fallback estimate (announcement date =
quarter end + a lag of several weeks), never a load-bearing precise date.
"""

import datetime

_REF_BS = (2068, 1, 1)
_REF_AD = datetime.date(2011, 4, 14)  # Baisakh 1, 2068 BS
_FALLBACK_MONTH_DAYS = [31, 32, 31, 32, 31, 30, 30, 30, 29, 30, 29, 30]

# NEXT quarter's BS (year_offset, month) — used to derive THIS quarter's end date
_NEXT_QUARTER_BS_START = {"q1": (0, 7), "q2": (0, 10), "q3": (1, 1), "q4": (1, 4)}


def _bs_to_ad(year: int, month: int, day: int) -> datetime.date:
    total_days = 0
    y, m = _REF_BS[0], _REF_BS[1]
    while (y, m) != (year, month):
        total_days += _FALLBACK_MONTH_DAYS[m - 1]
        m += 1
        if m > 12:
            m = 1
            y += 1
    total_days += (day - _REF_BS[2])
    return _REF_AD + datetime.timedelta(days=total_days)


def parse_fy(fiscal_year: str) -> int:
    """'073/074' or '074/75' -> 2073 (the START BS year of the fiscal year)."""
    first = str(fiscal_year).split("/")[0].strip()
    y = int(first)
    if y < 100:
        y += 2000
    return y


def period_end_ad(fiscal_year: str, quarter: str) -> datetime.date:
    """Last calendar day of a BS fiscal quarter, converted to AD."""
    quarter = str(quarter).lower()
    y0 = parse_fy(fiscal_year)
    yoff, month = _NEXT_QUARTER_BS_START[quarter]
    next_start = _bs_to_ad(y0 + yoff, month, 1)
    return next_start - datetime.timedelta(days=1)
