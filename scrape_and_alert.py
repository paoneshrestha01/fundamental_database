13"""
Chukul Fundamentals Tracker + Discord Alert Bot
================================================
Runs on a GitHub Actions schedule. Storage is the git repo itself:

    1. The workflow checks out the repo, which already contains yesterday's
       `data/chukul_fundamentals.db` (or none, on the very first run).
    2. This script snapshots each symbol's current latest quarter ("before"),
       re-scrapes every symbol from the Chukul REST API, upserts into the DB,
       then snapshots again ("after") and diffs the two.
    3. Any symbol whose latest (fiscal_year, quarter) moved forward gets a
       Discord alert with the QoQ % change in EPS, EPS Annualized, Net Profit, ROE.
    4. The workflow (not this script) commits + pushes the updated DB back to git.

Config comes from environment variables (set as GitHub Actions secrets / vars),
not hardcoded — see SETUP.md.
"""

import os
import time
import json
import csv
import html
import re
import sqlite3
import warnings
from pathlib import Path
from datetime import datetime, timezone, date

import requests

warnings.simplefilter("ignore")

# ════════════════════════════════════════════════════════════
#  CONFIG (env vars — see SETUP.md for how to set these as
#  GitHub Actions secrets/variables)
# ════════════════════════════════════════════════════════════

DB_PATH = Path(os.environ.get("DB_PATH", "data/chukul_fundamentals.db"))
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")

CHUKUL_BASE = os.environ.get("CHUKUL_BASE", "https://chukul.com/api")
REQUEST_DELAY = float(os.environ.get("REQUEST_DELAY", "0.4"))

# Sectors to exclude from the scrape universe (debentures / promoter-rights /
# closed mutual funds generally don't publish quarterly fundamentals)
EXCLUDE_SECTORS = {13, 14, 15}

# Only alert if |% change| in eps or net_profit is at least this. None = alert on every new report.
_threshold = os.environ.get("MIN_ABS_PCT_CHANGE_TO_ALERT", "")
MIN_ABS_PCT_CHANGE_TO_ALERT = float(_threshold) if _threshold else None

DISCORD_EMBEDS_PER_MESSAGE = 10  # Discord hard limit per message

# Fields we compare QoQ for alerts
FIELDS_TO_TRACK = ("eps", "eps_a", "net_profit", "roe")

FLOAT_FIELDS = (
    "eps",
    "eps_a",
    "net_worth",
    "net_profit",
    "roe",
    "roa",
    "pe_ratio",
    "peg_value",
    "close",
    "discount_rate",
    "dps",
    "paidup_capital",
    "total_assets",
    "total_liabilities",
    "total_equity",
    "reserve",
    "retained_earning",
    "distributable_profit",
    "deposit",
    "loan",
    "loan_and_advance_bfi",
    "npl",
    "capital_fund_to_rwa",
    "cd_ratio",
    "cost_of_fund",
    "base_rate",
    "interest_spread",
    "net_interest_income",
    "net_fee_commission_income",
    "operating_profit",
    "prev_quarter_profit",
    "growth_rate",
)

HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "en-US,en;q=0.7",
    "referer": "https://chukul.com/",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
    ),
}

session = requests.Session()
session.headers.update(HEADERS)


# ════════════════════════════════════════════════════════════
#  Database Setup
# ════════════════════════════════════════════════════════════

def init_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.executescript(
        """
        PRAGMA journal_mode = WAL;
        PRAGMA foreign_keys = ON;

        CREATE TABLE IF NOT EXISTS stocks (
            id          INTEGER PRIMARY KEY,
            symbol      TEXT NOT NULL UNIQUE,
            name        TEXT,
            sector      INTEGER,
            is_merged   INTEGER DEFAULT 0,
            is_delisted INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS fundamentals (
            symbol                TEXT    NOT NULL,
            stock_id              INTEGER NOT NULL,
            fiscal_year           TEXT    NOT NULL,
            quarter                TEXT    NOT NULL,
            eps                    REAL,
            eps_a                  REAL,
            net_worth              REAL,
            net_profit             REAL,
            roe                    REAL,
            roa                    REAL,
            pe_ratio               REAL,
            peg_value              REAL,
            close                  REAL,
            discount_rate          REAL,
            dps                    REAL,
            paidup_capital         REAL,
            total_assets           REAL,
            total_liabilities      REAL,
            total_equity           REAL,
            reserve                REAL,
            retained_earning       REAL,
            distributable_profit   REAL,
            deposit                REAL,
            loan                   REAL,
            loan_and_advance_bfi   REAL,
            npl                    REAL,
            capital_fund_to_rwa    REAL,
            cd_ratio               REAL,
            cost_of_fund           REAL,
            base_rate              REAL,
            interest_spread        REAL,
            net_interest_income        REAL,
            net_fee_commission_income  REAL,
            operating_profit           REAL,
            prev_quarter_profit    REAL,
            growth_rate             REAL,
            file_name              TEXT,
            scraped_at              TEXT NOT NULL,
            PRIMARY KEY (symbol, fiscal_year, quarter)
        );

        CREATE INDEX IF NOT EXISTS idx_fund_symbol ON fundamentals(symbol);

        CREATE TABLE IF NOT EXISTS scrape_log (
            symbol     TEXT PRIMARY KEY,
            stock_id   INTEGER,
            status     TEXT NOT NULL,
            rows       INTEGER DEFAULT 0,
            error      TEXT,
            scraped_at TEXT NOT NULL
        );
    """
    )
    columns = {r[1] for r in conn.execute("PRAGMA table_info(fundamentals)")}
    if "announcementDate" not in columns:
        conn.execute("ALTER TABLE fundamentals ADD COLUMN announcementDate TEXT")
    # Do not copy legacy actionDate: its provenance may be estimated/unknown.
    conn.commit()
    return conn


# ════════════════════════════════════════════════════════════
#  Helpers & Diffing
# ════════════════════════════════════════════════════════════

def fiscal_year_start(value: str) -> int:
    """Normalize a fiscal-year label to its starting BS year."""
    match = re.fullmatch(r"\s*(\d{2,4})\s*[/\-]\s*(\d{2,4})\s*", str(value))
    if not match:
        raise ValueError(f"Invalid fiscal year: {value}")
    start, end = map(int, match.groups())
    start = start + 2000 if start < 1000 else start
    if (start + 1) % 100 != end % 100:
        raise ValueError(f"Non-consecutive fiscal year: {value}")
    return start


def announcement_map(records: list, symbol: str) -> dict:
    """Match explicit quarterly report notices to (fiscal year, quarter)."""
    result = {}
    for record in records:
        if str(record.get("symbol", "")).upper() != symbol.upper():
            continue
        text = html.unescape(str(record.get("title", "")) + " " + str(record.get("message", "")))
        text = re.sub(r"<[^>]+>", " ", text).lower()
        if "quarter" not in text or "report" not in text:
            continue
        quarters = set()
        for quarter, token in enumerate(("first|1st|1", "second|2nd|2", "third|3rd|3", "fourth|4th|4"), 1):
            if re.search(rf"\b(?:{token})\s+quarter\b|\bq{quarter}\b", text):
                quarters.add(quarter)
        years = re.findall(r"(?:fiscal\s+year|f\.?\s*y\.?)\s*[:\-]?\s*(\d{2,4}\s*[/\-]\s*\d{2,4})", text)
        try:
            years = {fiscal_year_start(year) for year in years}
            disclosed = date.fromisoformat(str(record.get("date", "")))
        except ValueError:
            continue
        if len(quarters) != 1 or len(years) != 1:
            continue
        key = (years.pop(), quarters.pop())
        result[key] = min(result.get(key, disclosed.isoformat()), disclosed.isoformat())
    return result


def fiscal_sort_key(fiscal_year: str, quarter: str) -> tuple:
    """('082/083', 'q3') -> (82, 3) so latest-quarter comparisons sort correctly."""
    try:
        fy = fiscal_year_start(fiscal_year)
    except (ValueError, AttributeError):
        fy = 0
    try:
        q = int(str(quarter).lower().replace("q", "").strip())
    except (ValueError, AttributeError):
        q = 0
    return fy, q


def get_latest_per_symbol(conn: sqlite3.Connection) -> dict:
    """{symbol: {'fiscal_year', 'quarter', 'eps', 'eps_a', 'net_profit', 'roe', '_key'}}"""
    rows = conn.execute(
        "SELECT symbol, fiscal_year, quarter, eps, eps_a, net_profit, roe FROM fundamentals"
    ).fetchall()

    latest = {}
    for symbol, fy, q, eps, eps_a, net_profit, roe in rows:
        key = fiscal_sort_key(fy, q)
        if symbol not in latest or key > latest[symbol]["_key"]:
            latest[symbol] = {
                "fiscal_year": fy,
                "quarter": q,
                "eps": eps,
                "eps_a": eps_a,
                "net_profit": net_profit,
                "roe": roe,
                "_key": key,
            }
    return latest


def pct_change(new: float | None, old: float | None) -> float | None:
    if new is None or old is None or old == 0:
        return None
    return round(((new - old) / abs(old)) * 100, 2)


# ════════════════════════════════════════════════════════════
#  Chukul API Operations
# ════════════════════════════════════════════════════════════

def api_get(path: str, params: dict = None, retries: int = 3) -> dict | list | None:
    url = f"{CHUKUL_BASE}/{path.lstrip('/')}"
    for attempt in range(1, retries + 1):
        try:
            r = session.get(url, params=params, timeout=15)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return r.json()
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return None
            if attempt == retries:
                raise
            time.sleep(2 * attempt)
        except requests.RequestException:
            if attempt == retries:
                raise
            time.sleep(2 * attempt)
    return None


def get_all_stocks() -> list:
    return api_get("stock/") or []


def fetch_reports(stock_id: int) -> list:
    data = api_get(f"stock/{stock_id}/report/")
    return data if isinstance(data, list) else []


def fetch_announcements(symbol: str) -> list:
    records, page, seen = [], "report/", set()
    params = {"symbol": symbol}
    while page:
        if page in seen:
            raise ValueError("Repeated announcement pagination URL")
        seen.add(page)
        data = api_get(page, params=params)
        if isinstance(data, list):
            return records + data
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise ValueError("Unexpected announcement response")
        records.extend(data["results"])
        next_url = data.get("next")
        if not next_url:
            break
        from urllib.parse import urljoin
        next_url = urljoin(CHUKUL_BASE + "/" + page, next_url)
        if not next_url.startswith(CHUKUL_BASE.rstrip("/") + "/"):
            raise ValueError("Unexpected pagination host")
        page = next_url[len(CHUKUL_BASE.rstrip("/")) + 1:]
        params = None
    return records


def row_from_quarter(symbol: str, stock_id: int, q: dict, ts: str) -> dict:
    row = {
        "symbol": symbol,
        "stock_id": stock_id,
        "fiscal_year": str(q.get("fiscal_year", "") or ""),
        "quarter": str(q.get("quarter", "") or ""),
        "file_name": q.get("file_name"),
        "announcementDate": q.get("announcementDate"),
        "scraped_at": ts,
    }
    for field in FLOAT_FIELDS:
        v = q.get(field)
        if v is not None:
            try:
                row[field] = float(v)
            except (TypeError, ValueError):
                row[field] = None
        else:
            row[field] = None
    return row


INSERT_SQL = """
    INSERT OR REPLACE INTO fundamentals (
        symbol, stock_id, fiscal_year, quarter,
        eps, eps_a, net_worth, net_profit, roe, roa,
        pe_ratio, peg_value, close, discount_rate, dps,
        paidup_capital, total_assets, total_liabilities, total_equity,
        reserve, retained_earning, distributable_profit,
        deposit, loan, loan_and_advance_bfi,
        npl, capital_fund_to_rwa, cd_ratio,
        cost_of_fund, base_rate, interest_spread,
        net_interest_income, net_fee_commission_income, operating_profit,
        prev_quarter_profit, growth_rate,
        file_name, scraped_at, announcementDate
    ) VALUES (
        :symbol, :stock_id, :fiscal_year, :quarter,
        :eps, :eps_a, :net_worth, :net_profit, :roe, :roa,
        :pe_ratio, :peg_value, :close, :discount_rate, :dps,
        :paidup_capital, :total_assets, :total_liabilities, :total_equity,
        :reserve, :retained_earning, :distributable_profit,
        :deposit, :loan, :loan_and_advance_bfi,
        :npl, :capital_fund_to_rwa, :cd_ratio,
        :cost_of_fund, :base_rate, :interest_spread,
        :net_interest_income, :net_fee_commission_income, :operating_profit,
        :prev_quarter_profit, :growth_rate,
        :file_name, :scraped_at, :announcementDate
    )
"""


def scrape_symbol(symbol: str, stock_id: int, conn: sqlite3.Connection, ts: str) -> tuple[int, str, str]:
    reports = fetch_reports(stock_id)
    if not reports:
        return 0, "no_data", None
    rows = [row_from_quarter(symbol, stock_id, q, ts) for q in reports if q.get("fiscal_year") and q.get("quarter")]
    if not rows:
        return 0, "no_data", None
    dates_error = None
    try:
        dates = announcement_map(fetch_announcements(symbol), symbol)
    except (requests.RequestException, ValueError) as exc:
        dates = {}
        dates_error = "announcement_fetch_failed:" + type(exc).__name__
    existing = {(fy, q): d for fy, q, d in conn.execute(
        "SELECT fiscal_year, quarter, announcementDate FROM fundamentals WHERE symbol=?", (symbol,))}
    for row in rows:
        key = fiscal_sort_key(row["fiscal_year"], row["quarter"])
        row["announcementDate"] = dates.get(key) or existing.get((row["fiscal_year"], row["quarter"]))
    conn.executemany(INSERT_SQL, rows)
    return len(rows), "ok", dates_error


# ════════════════════════════════════════════════════════════
#  Discord Alerts & Formatting
# ════════════════════════════════════════════════════════════

def fmt(v, suffix="") -> str:
    if isinstance(v, (int, float)):
        return f"{v:,.2f}{suffix}"
    return "—"


def fmt_pct(v) -> str:
    if not isinstance(v, (int, float)):
        return "—"
    arrow = "🔺" if v > 0 else ("🔻" if v < 0 else "➡️")
    return f"{arrow} {v:+.2f}%"


def build_embed(r: dict) -> dict:
    s = r["symbol"]
    prev, new, ch = r["prev"], r["new"], r["changes"]

    color = 0x2ECC71 if (ch.get("eps") or 0) >= 0 else 0xE74C3C
    description = (
        f"**Quarter Updated:** `{r['prev_fiscal_year']}/{r['prev_quarter']}` → `{r['new_fiscal_year']}/{r['new_quarter']}`\n\n"
        f"• **EPS:** {fmt(prev.get('eps'))} → **{fmt(new.get('eps'))}** ({fmt_pct(ch.get('eps'))})\n"
        f"• **EPS (Ann.):** {fmt(prev.get('eps_a'))} → **{fmt(new.get('eps_a'))}** ({fmt_pct(ch.get('eps_a'))})\n"
        f"• **Net Profit:** {fmt(prev.get('net_profit'))} → **{fmt(new.get('net_profit'))}** ({fmt_pct(ch.get('net_profit'))})\n"
        f"• **ROE:** {fmt(prev.get('roe'), '%')} → **{fmt(new.get('roe'), '%')}** ({fmt_pct(ch.get('roe'))})"
    )

    return {
        "title": f"🚨 {s} — New Quarterly Fundamentals Report",
        "color": color,
        "description": description,
        "footer": {"text": f"Chukul Fundamental Tracker • {date.today().isoformat()}"},
    }


def send_discord(embeds: list, webhook_url: str) -> bool:
    if not webhook_url:
        print("[Discord] DISCORD_WEBHOOK_URL not set — skipping alerts.")
        return True

    try:
        r = requests.post(webhook_url, json={"embeds": embeds}, timeout=10)
        if r.status_code in (200, 204):
            return True
        print(f"[Discord] Error {r.status_code}: {r.text}")
        return False
    except requests.RequestException as e:
        print(f"[Discord] Request failed: {e}")
        return False


def generate_reports_csv(new_reports: list, csv_path: Path) -> Path:
    """Generates a CSV report summarizing all newly detected quarterly reports and changes."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    headers = [
        "Symbol",
        "Prev Fiscal Year",
        "Prev Quarter",
        "New Fiscal Year",
        "New Quarter",
        "Prev EPS",
        "New EPS",
        "EPS Change (%)",
        "Prev EPS (Annualized)",
        "New EPS (Annualized)",
        "EPS Annualized Change (%)",
        "Prev Net Profit",
        "New Net Profit",
        "Net Profit Change (%)",
        "Prev ROE (%)",
        "New ROE (%)",
        "ROE Change (%)",
    ]
    with open(csv_path, mode="w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for r in new_reports:
            prev = r["prev"]
            new = r["new"]
            ch = r["changes"]
            writer.writerow([
                r["symbol"],
                r["prev_fiscal_year"],
                r["prev_quarter"],
                r["new_fiscal_year"],
                r["new_quarter"],
                prev.get("eps") if prev.get("eps") is not None else "",
                new.get("eps") if new.get("eps") is not None else "",
                ch.get("eps") if ch.get("eps") is not None else "",
                prev.get("eps_a") if prev.get("eps_a") is not None else "",
                new.get("eps_a") if new.get("eps_a") is not None else "",
                ch.get("eps_a") if ch.get("eps_a") is not None else "",
                prev.get("net_profit") if prev.get("net_profit") is not None else "",
                new.get("net_profit") if new.get("net_profit") is not None else "",
                ch.get("net_profit") if ch.get("net_profit") is not None else "",
                prev.get("roe") if prev.get("roe") is not None else "",
                new.get("roe") if new.get("roe") is not None else "",
                ch.get("roe") if ch.get("roe") is not None else "",
            ])
    return csv_path


def send_discord_csv(csv_path: Path, webhook_url: str) -> bool:
    """Uploads the generated CSV file directly as an attachment to the Discord webhook."""
    if not webhook_url:
        print("[Discord CSV] DISCORD_WEBHOOK_URL not set — skipping CSV upload.")
        return True
    payload = {
        "content": f"📊 **New Fundamentals Report Spreadsheet attached:** `{csv_path.name}` ({date.today().isoformat()})"
    }
    try:
        with open(csv_path, "rb") as f:
            files = {
                "file": (csv_path.name, f, "text/csv")
            }
            r = requests.post(
                webhook_url,
                data={"payload_json": json.dumps(payload)},
                files=files,
                timeout=15,
            )
        if r.status_code in (200, 204):
            print(f"Discord CSV: successfully attached and sent {csv_path.name}")
            return True
        print(f"[Discord CSV] Error {r.status_code}: {r.text}")
        return False
    except requests.RequestException as e:
        print(f"[Discord CSV] Upload failed: {e}")
        return False


# ════════════════════════════════════════════════════════════
#  Main
# ════════════════════════════════════════════════════════════

def main():
    print("=" * 60)
    print(f"CHUKUL FUNDAMENTALS TRACKER — {datetime.now(timezone.utc).isoformat()}")
    print(f"DB path: {DB_PATH.resolve()}")
    print("=" * 60)

    is_first_run = not DB_PATH.exists()
    conn = init_db(DB_PATH)

    # ── Step 1: snapshot "before" ──────────────────────────
    before_snapshot = get_latest_per_symbol(conn)
    print(f"Snapshot taken — {len(before_snapshot)} symbols had prior data"
          + (" (first run, DB was just created)" if is_first_run else ""))

    # ── Step 2: refresh stock universe ─────────────────────
    all_stocks = get_all_stocks()
    if not isinstance(all_stocks, list) or not all_stocks:
        raise RuntimeError("Empty stock universe; refusing to replace existing universe")
    print(f"Total stocks from API: {len(all_stocks)}")
    conn.execute("DELETE FROM stocks")

    conn.executemany(
        "INSERT OR REPLACE INTO stocks (id, symbol, name, sector, is_merged, is_delisted) "
        "VALUES (:id, :symbol, :name, :sector, :is_merged, :is_delisted)",
        [{
            "id": s["id"], "symbol": s["symbol"], "name": s["name"],
            "sector": s.get("sector"), "is_merged": int(s.get("is_merged", False)),
            "is_delisted": int(s.get("is_delisted", False)),
        } for s in all_stocks]
    )
    conn.commit()

    tradeable = [
        s for s in all_stocks
        if s.get("sector") not in EXCLUDE_SECTORS and not s.get("is_delisted", False) and not s.get("is_merged", False)
    ]
    print(f"Tradeable stocks to scrape: {len(tradeable)}")

    # ── Step 3: re-scrape every symbol ──────────────────────
    ts = datetime.now(timezone.utc).isoformat()
    stats = {"ok": 0, "no_data": 0, "error": 0, "total_rows": 0}

    for i, s in enumerate(tradeable, 1):
        symbol, stock_id = s["symbol"], s["id"]
        try:
            n_rows, status, err = scrape_symbol(symbol, stock_id, conn, ts)
            stats[status] += 1
            stats["total_rows"] += n_rows
        except Exception as e:
            n_rows, status, err = 0, "error", str(e)
            stats["error"] += 1

        conn.execute(
            "INSERT OR REPLACE INTO scrape_log (symbol, stock_id, status, rows, error, scraped_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (symbol, stock_id, status, n_rows, err, ts)
        )
        if i % 50 == 0:
            conn.commit()
            print(f"  … {i}/{len(tradeable)} symbols processed")
        time.sleep(REQUEST_DELAY)

    conn.commit()
    print("SCRAPE COMPLETE:", stats)
    if not tradeable or stats['ok'] == 0:
        conn.close()
        raise RuntimeError('No fundamentals were refreshed; see scrape_log for failures')

    # ── Step 4: diff ─────────────────────────────────────────
    after_snapshot = get_latest_per_symbol(conn)
    conn.close()

    new_reports = []
    if not is_first_run:
        for symbol, after in after_snapshot.items():
            before = before_snapshot.get(symbol)
            if before is None or after["_key"] <= before["_key"]:
                continue  # new symbol we've never tracked, or no new quarter

            changes = {f: pct_change(after.get(f), before.get(f)) for f in FIELDS_TO_TRACK}

            if MIN_ABS_PCT_CHANGE_TO_ALERT is not None:
                magnitudes = [abs(v) for v in (changes.get("eps"), changes.get("net_profit")) if v is not None]
                if not magnitudes or max(magnitudes) < MIN_ABS_PCT_CHANGE_TO_ALERT:
                    continue

            new_reports.append({
                "symbol": symbol,
                "prev_fiscal_year": before["fiscal_year"], "prev_quarter": before["quarter"],
                "new_fiscal_year": after["fiscal_year"], "new_quarter": after["quarter"],
                "prev": before, "new": after, "changes": changes,
            })
    else:
        print("First run — DB just seeded, skipping diff/alerts this time.")

    print(f"New quarterly reports detected: {len(new_reports)}")
    for r in new_reports:
        print(f"  {r['symbol']:<10} {r['prev_fiscal_year']}/{r['prev_quarter']} → "
              f"{r['new_fiscal_year']}/{r['new_quarter']}   "
              f"EPS Δ{r['changes']['eps']}%  NetProfit Δ{r['changes']['net_profit']}%")

    # ── Step 5: alert ────────────────────────────────────────
    if new_reports:
        all_embeds = [build_embed(r) for r in new_reports]
        chunks = [all_embeds[i:i + DISCORD_EMBEDS_PER_MESSAGE]
                  for i in range(0, len(all_embeds), DISCORD_EMBEDS_PER_MESSAGE)]
        sent = 0
        for chunk in chunks:
            ok = send_discord(chunk, DISCORD_WEBHOOK_URL)
            sent += len(chunk) if ok else 0
        print(f"Discord: {sent}/{len(all_embeds)} symbol alert(s) sent")

        csv_path = Path(os.environ.get("CSV_OUTPUT_PATH", "data/new_quarterly_reports.csv"))
        generate_reports_csv(new_reports, csv_path)
        print(f"CSV report generated: {csv_path.resolve()}")
        send_discord_csv(csv_path, DISCORD_WEBHOOK_URL)
    else:
        print("No alerts to send this run.")

    print("=" * 60)
    print("DONE")
    print("=" * 60)


if __name__ == "__main__":
    main()
