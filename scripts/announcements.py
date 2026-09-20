"""Match disclosure dates to symbol + fiscal year + quarter, never by proximity."""
import html
import re
from datetime import date


def fiscal_year_start(value):
    match = re.fullmatch(r"\s*(\d{2,4})\s*[/\-]\s*(\d{2,4})\s*", str(value))
    if not match:
        raise ValueError(f"Invalid fiscal year: {value}")
    start, end = map(int, match.groups())
    start = start + 2000 if start < 1000 else start
    if (start + 1) % 100 != end % 100:
        raise ValueError(f"Non-consecutive fiscal year: {value}")
    return start


def announcement_map(records, symbol):
    result = {}
    for record in records:
        if str(record.get("symbol", "")).upper() != symbol.upper():
            continue
        text = html.unescape(str(record.get("title", "")) + " " + str(record.get("message", "")))
        text = re.sub(r"<[^>]+>", " ", text).lower()
        # Require explicit quarterly disclosure language, not dividend/AGM notices.
        if "quarter" not in text or "report" not in text:
            continue
        quarters = set()
        for q, token in enumerate(("first|1st|1", "second|2nd|2", "third|3rd|3", "fourth|4th|4"), 1):
            if re.search(rf"\b(?:{token})\s+quarter\b|\bq{q}\b", text):
                quarters.add(q)
        years = re.findall(r"(?:fiscal\s+year|f\.?\s*y\.?)\s*[:\-]?\s*(\d{2,4}\s*[/\-]\s*\d{2,4})", text)
        try:
            years = {fiscal_year_start(y) for y in years}
            disclosed = date.fromisoformat(str(record.get("date", "")))
        except ValueError:
            continue
        if len(quarters) != 1 or len(years) != 1:
            continue
        key = (years.pop(), quarters.pop())
        # Earliest explicit publication is the event; later reposts aren't new earnings.
        result[key] = min(result.get(key, disclosed.isoformat()), disclosed.isoformat())
    return result
