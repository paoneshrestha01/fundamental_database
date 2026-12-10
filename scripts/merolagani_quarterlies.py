"""Reconcile the full MeroLagani quarterly disclosure archive with Chukul."""
import os
from functools import lru_cache
from issuer_fallback import infer_batches, similarity
import argparse
import csv
import html
import json
import re
import sqlite3
import time
import unicodedata
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from announcements import fiscal_year_start

BASE = "https://merolagani.com"
PAGE_SIZE = 50
QUARTERS = ("first|1st", "second|2nd", "third|3rd", "fourth|4th")


def fetch_page(page):
    query = urlencode(dict(type="get_company_reports", symbol="", sectorID=0,
                           fiscalYear="", reportType="QUARTERLY", pageNumber=page,
                           pageSize=PAGE_SIZE))
    req = Request(BASE + "/handlers/webrequesthandler.ashx?" + query,
                  headers={"Accept": "application/json", "User-Agent": "QuarterlyReports/1.0"})
    for attempt in range(5):
        try:
            with urlopen(req, timeout=60) as response:
                return json.load(response)
        except (HTTPError, URLError, TimeoutError, ValueError) as exc:
            if isinstance(exc, HTTPError) and exc.code < 500 and exc.code != 429:
                raise
            if attempt == 4:
                raise
            time.sleep(2 ** attempt)


def scrape():
    seen = {}
    page = 1
    previous_batch_size = PAGE_SIZE
    while True:
        batch = fetch_page(page)
        # MeroLagani returns JSON null after its final short page.
        if batch is None and seen and previous_batch_size < PAGE_SIZE:
            return seen
        if not isinstance(batch, list):
            raise ValueError(f"Unexpected response on page {page}")
        if not batch:
            if not seen:
                raise ValueError("Empty quarterly archive")
            return seen
        previous = len(seen)
        for record in batch:
            ident = str(int(record["announcementID"]))
            if ident in seen and record != seen[ident]:
                raise ValueError(f"Conflicting source records for {ident}")
            seen[ident] = record
        if previous == len(seen):
            raise ValueError(f"Repeated page {page}")
        previous_batch_size = len(batch)
        page += 1
        time.sleep(0.35)


def norm(name):
    name = unicodedata.normalize("NFKC", name).casefold().replace("&", " and ")
    name = re.sub(r"\bltd\b", "limited", name)
    return "".join(c for c in name if c.isalnum())


def company_name(title):
    legacy = re.match(
        r"^(?:the\s+)?(?:first|second|third|fourth|[1-4](?:st|nd|rd|th))"
        r"\s+quarterly\s+(?:financial\s+)?(?:report|statement)\s+of\s+"
        r"(.+?)(?=\s+(?:for|from|of|as at)\s+(?:the\s+)?(?:fiscal|f\.?y\.?|20\d{2})|$)",
        title, re.I,
    )
    if legacy:
        return legacy[1].strip(" ,.")
    return re.split(r"\s+(?:has|have|had|published|publishes|reported|announced)\b", title,
                    maxsplit=1, flags=re.I)[0].strip(" ,.")


def legal_name(name):
    return norm(re.sub(r"\b(?:company|co\.?|limited|ltd\.?)\b", " ", name, flags=re.I))


# Explicit issuer spellings seen in the archive, checked against stocks.
ARCHIVE_NAMES = {
    "Jyoti Bikas Bank Limited": "JBBL", "Citizen Bank International Limited": "CZBIL",
    "Nepal Hydro Developer Limited": "NHDL", "Dibyashwari Hydropower Limited": "DHPL",
    "Nepal Doorsanchar Company Limited": "NTC", "Ankhu Khola Jalavidyut Company Limited": "AKJCL",
    "Jeevan Bikas Laghubitta Bittiya Sanstha Limited": "JBLB",
    "Hydroelectricity Investment and Development Company Limited": "HIDCL",
    "Chilime Jalvidyut Company Limited": "CHCL", "Mahila Laghubitta Bittiya Sanstha Limited": "MLBSL",
    "Dhaulagiri Laghubitta Bittiya Sanstha Limited": "DLBS",
    "Nesdo Sambridha Laghubitta Bittiya Sanstha Limited": "NESDO",
    "Himal Dolkha Hydropower Company Limited": "HDHPC",
    "United Idi Mardi and R.B Hydropower Limited": "UMRH",
    "Life Insurance Corporation (Nepal) Limited": "LICN",
}
def resolve_symbol(company, names, legal_names, known_symbols):
    explicit = re.search(r"\s*\(([A-Z][A-Z0-9]{1,11})\)$", company)
    ticker = explicit[1] if explicit and explicit[1] in known_symbols else ""
    name = company[:explicit.start()].strip() if ticker else company
    matches = names.get(norm(name)) or legal_names.get(legal_name(name), set())
    if ticker and ticker in matches:
        return ticker
    if len(matches) == 1 and not ticker:
        return next(iter(matches))
    return ""


def read_archive(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        records = {}
        for row in csv.DictReader(source):
            ident = str(int(row["announcement_id"]))
            if ident in records:
                raise ValueError(f"Duplicate announcement ID {ident}")
            records[ident] = dict(announcementDetail=row["title"],
                                  announcementDateAD=row["source_date"])
    if not records:
        raise ValueError("Empty quarterly archive CSV")
    return records


def period(text):
    quarters = {f"q{i}" for i, words in enumerate(QUARTERS, 1)
                if re.search(rf"\b(?:(?:{words}|{i})\s*[- ]?quarter(?:ly)?|q\s*{i})\b", text, re.I)}
    years = set()
    for match in re.finditer(r"(?<!\d)((?:20\d{2}|0?\d{2})\s*[/–-]\s*(?:20\d{2}|0?\d{2}))(?![\d/])", text):
        try:
            years.add(fiscal_year_start(match[1].replace("–", "-")))
        except ValueError:
            years.add(None)
    return (next(iter(years)) if len(years) == 1 else None,
            next(iter(quarters)) if len(quarters) == 1 else None)


def snapshot(conn):
    return {(s, y, q): d for s, y, q, d in conn.execute(
        "SELECT symbol,fiscal_year,quarter,announcementDate FROM fundamentals")}


# Transcribed from each notice's explicit Symbol and Announcement Date fields.
# ID alone is not enough: the archive record must match issuer, period and day.
VERIFIED_SOURCE_NOTICES = {
    "68440": ("JSLBB", "Janautthan Samudayic Laghubitta Bittiya Sanstha Limited", 2083, "q1", "2026-11-17"),
    "68400": ("DORDI", "Dordi Khola Jal Bidyut Company Limited", 2083, "q1", "2026-11-16"),
    "68430": ("IGI", "IGI Prudential Insurance Company Limited", 2083, "q1", "2026-11-16"),
    "68449": ("CHDC", "CEDB Holdings Limited", 2083, "q1", "2026-11-16"),
}
REVISION = re.compile(r"\b(corrected|revised|amended|re-?published|correction)\b", re.I)


def clean_title(record):
    return " ".join(html.unescape(re.sub("<[^>]+>", " ", record["announcementDetail"])).split())


def publication_day(record):
    try:
        return datetime.fromisoformat(str(record["announcementDateAD"])).date().isoformat()
    except ValueError:
        return ""


def verified_source_symbol(ident, title, day, known_symbols):
    symbol, issuer, year, quarter, expected_day = VERIFIED_SOURCE_NOTICES[ident]
    if (symbol in known_symbols and norm(company_name(title)) == norm(issuer)
            and period(title) == (year, quarter) and day == expected_day
            and not REVISION.search(title)):
        return symbol
    return ""


def replay_verified_sources(conn, records, apply=False):
    """Fill only verified blank dates; leave the main archive/audit CSVs untouched."""
    known_symbols = {row[0] for row in conn.execute("SELECT symbol FROM stocks")}
    rows = defaultdict(list)
    verified_symbols = {notice[0] for notice in VERIFIED_SOURCE_NOTICES.values()}
    for sym, year, quarter, day in conn.execute(
            "SELECT symbol,fiscal_year,quarter,announcementDate FROM fundamentals"):
        if sym not in verified_symbols:
            continue
        try:
            rows[sym, fiscal_year_start(year), quarter.lower()].append((year, quarter, day))
        except ValueError:
            continue
    results = []
    for ident, (symbol, _, year, quarter, expected_day) in VERIFIED_SOURCE_NOTICES.items():
        record = records.get(ident)
        matched = rows.get((symbol, year, quarter), [])
        if record is None:
            status = "missing_notice"
        elif not verified_source_symbol(ident, clean_title(record), publication_day(record), known_symbols):
            status = "source_mismatch"
        elif len(matched) != 1:
            status = "missing_database_row" if not matched else "ambiguous_database_period"
        else:
            db_year, db_quarter, old = matched[0]
            if old is not None and str(old).strip():
                status = "already_confirmed" if old == expected_day else "existing_conflict"
            elif not apply:
                status = "would_fill"
            else:
                changed = conn.execute(
                    "UPDATE fundamentals SET announcementDate=? WHERE symbol=? AND fiscal_year=? AND quarter=? "
                    "AND announcementDate IS ?", (expected_day, symbol, db_year, db_quarter, old))
                if changed.rowcount != 1:
                    raise RuntimeError(f"Expected exactly one update for {symbol} {year} {quarter}")
                status = "filled"
        results.append(dict(announcement_id=ident, symbol=symbol, fiscal_year=year,
                            quarter=quarter, source_date=expected_day, status=status,
                            url=f"{BASE}/AnnouncementDetail.aspx?id={ident}"))
    return results


def reconcile(conn, records, before, directory):
    names, legal_names = defaultdict(set), defaultdict(set)
    known_symbols = set()
    for sym, name in conn.execute("SELECT symbol,name FROM stocks WHERE name IS NOT NULL"):
        names[norm(name)].add(sym)
        legal_names[legal_name(name)].add(sym)
        known_symbols.add(sym)
    listings = list(conn.execute("SELECT symbol,name FROM stocks WHERE name IS NOT NULL"))
    aliases = {norm(k): v for k, v in ARCHIVE_NAMES.items() if v in known_symbols}
    @lru_cache(maxsize=None)
    def identify(company):
        symbol = resolve_symbol(company, names, legal_names, known_symbols)
        if symbol:
            return symbol, "directory", ""
        if norm(company) in aliases:
            return aliases[norm(company)], "archive_alias", ""
        return "", "unresolved", ""

    titles = {ident: clean_title(record) for ident, record in records.items()}
    rankings = {}
    if os.getenv("ISSUER_AI") == "1":
        companies = dict.fromkeys(company_name(title) for ident, title in titles.items()
                                  if ident not in VERIFIED_SOURCE_NOTICES)
        normalized = [(sym, name, legal_name(name)) for sym, name in listings]
        for company in companies:
            if not company or identify(company)[0]:
                continue
            name_key = legal_name(company)
            rankings[company] = sorted(
                ((similarity(name_key, key), sym, name) for sym, name, key in normalized),
                reverse=True,
            )[:5]
    suggestions = infer_batches({company: tuple((sym, name) for _, sym, name in ranked)
                                 for company, ranked in rankings.items() if ranked}) if rankings else {}

    current = snapshot(conn)
    keys = defaultdict(list)
    for sym, year, quarter in current:
        try:
            keys[sym, fiscal_year_start(year), quarter.lower()].append((sym, year, quarter))
        except ValueError:
            pass
    notices, candidates, audit = [], defaultdict(list), []
    for ident, record in records.items():
        title = titles[ident]
        company = company_name(title)
        day = publication_day(record)
        if ident in VERIFIED_SOURCE_NOTICES:
            symbol = verified_source_symbol(ident, title, day, known_symbols)
            method = "source_symbol" if symbol else "source_mismatch"
            suggestion, provider = "", ""
        else:
            symbol, method, _ = identify(company)
            suggestion, provider = suggestions.get(company, ("", ""))
        if suggestion and not symbol:
            ranked = rankings[company]
            score, leader, label = ranked[0]
            if (len(ranked) >= 2 and suggestion == leader and score >= .96
                    and score - ranked[1][0] >= .06
                    and not re.search(r"promoter|debenture|preference|fund", label, re.I)
                    and not re.search(r"\([A-Z0-9]+\)", company)):
                symbol, method = suggestion, "ai_corroborated"
            else:
                method = "review"
        year, quarter = period(title)
        raw = str(record["announcementDateAD"])
        issues = ["verified_notice_mismatch"] if method == "source_mismatch" else []
        for ok, issue in [(symbol, "unresolved_symbol"), (year, "unresolved_fiscal_year"),
                          (quarter, "unresolved_quarter"), (day, "invalid_publication_date")]:
            if not ok:
                issues.append(issue)
        if REVISION.search(title):
            issues.append("revision")
        matched = keys.get((symbol, year, quarter), [])
        if symbol and year and quarter and len(matched) != 1:
            issues.append("missing_database_row" if not matched else "ambiguous_database_period")
        notice = dict(match_method=method, ai_suggestion=suggestion, ai_provider=provider, announcement_id=ident, company=company, symbol=symbol, fiscal_year=year,
                      quarter=quarter, announcement_date=day, source_date=raw, title=title,
                      url=f"{BASE}/AnnouncementDetail.aspx?id={ident}", issues="|".join(issues))
        notices.append(notice)
        if issues:
            audit.append(dict(status="source_issue", **notice))
        else:
            candidates[matched[0]].append((day, ident))
    for key, old in sorted(current.items()):
        choices = sorted(candidates.get(key, []))
        prior = before.get(key)
        if choices:
            day, ident = choices[0]
            if ident in VERIFIED_SOURCE_NOTICES and old is not None and str(old).strip() and old != day:
                audit.append(dict(status="existing_unverified", symbol=key[0], fiscal_year=key[1],
                                  quarter=key[2], before_refresh=prior, before_reconciliation=old,
                                  final_date=old, announcement_id=ident,
                                  candidate_ids="|".join(i for _, i in choices), issues="verified_date_conflict"))
                continue
            if old != day:
                conn.execute("UPDATE fundamentals SET announcementDate=? WHERE symbol=? AND fiscal_year=? AND quarter=?",
                             (day, *key))
            status = ("replaced" if prior else "filled") if prior != day else "confirmed"
        else:
            day, ident = old, ""
            status = "existing_unverified" if old else "unfilled"
        audit.append(dict(status=status, symbol=key[0], fiscal_year=key[1], quarter=key[2],
                          before_refresh=prior, before_reconciliation=old, final_date=day,
                          announcement_id=ident, candidate_ids="|".join(i for _, i in choices)))
    for filename, rows in [("merolagani_quarterly_announcements.csv", notices),
                           ("merolagani_date_audit.csv", audit)]:
        with (directory / filename).open("w", encoding="utf-8", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=list(dict.fromkeys(k for row in rows for k in row)))
            writer.writeheader()
            writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/chukul_fundamentals.db"))
    parser.add_argument("--before-refresh", type=Path)
    parser.add_argument("--archive-csv", type=Path, help="Replay a saved announcements CSV")
    parser.add_argument("--source-only", action="store_true", help="Preview only the verified notice backfill")
    parser.add_argument("--apply", action="store_true", help="Apply the source-only backfill instead of previewing")
    args = parser.parse_args()
    if args.source_only:
        if not args.archive_csv or args.before_refresh:
            parser.error("--source-only requires --archive-csv and cannot use --before-refresh")
        records = read_archive(args.archive_csv)
        mode = "rw" if args.apply else "ro"
        with sqlite3.connect(args.db.resolve().as_uri() + "?mode=" + mode, uri=True) as conn:
            if args.apply:
                conn.execute("BEGIN IMMEDIATE")
            results = replay_verified_sources(conn, records, args.apply)
        print(json.dumps(results, indent=2))
        return
    if args.apply:
        parser.error("--apply requires --source-only")
    records = read_archive(args.archive_csv) if args.archive_csv else scrape()
    with sqlite3.connect(args.db.resolve().as_uri() + "?mode=rw", uri=True) as conn:
        before = snapshot(conn)
        if args.before_refresh:
            with sqlite3.connect(args.before_refresh.resolve().as_uri() + "?mode=ro", uri=True) as baseline:
                before = snapshot(baseline)
        reconcile(conn, records, before, args.db.parent)
    print(f"Reconciled {len(records)} distinct quarterly announcements.")


if __name__ == "__main__":
    main()
