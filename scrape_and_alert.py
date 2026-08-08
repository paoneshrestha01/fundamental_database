"""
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
DISCORD_WEBHOOK_URL = os.environ.get("https://discord.com/api/webhooks/1508014459279511786/NPpU0TalydsYNU-FwHcNqU8KUuuO0j32WiEtzo6CGDfyhNpf1hssopjxEzLSeAjzyQT6", "")

CHUKUL_BASE = os.environ.get("CHUKUL_BASE", "https://chukul.com/api")
REQUEST_DELAY = float(os.environ.get("REQUEST_DELAY", "0.4"))

# Sectors to exclude from the scrape universe (debentures / promoter-rights /
# closed mutual funds generally don't publish quarterly fundamentals)
EXCLUDE_SECTORS = {13, 14, 15}

# Only alert if |% change| in eps or net_profit is at least this. None = alert on every new report.
_threshold = os.environ.get("MIN_ABS_PCT_CHANGE_TO_ALERT", "")
MIN_ABS_PCT_CHANGE_TO_ALERT = float(_threshold) if _threshold else None

DISCORD_EMBEDS_PER_MESSAGE = 10  # Discord hard limit per message

FIELDS_TO_TRACK = ["eps", "eps_a", "net_profit", "roe"]

FLOAT_FIELDS = [
    "eps", "eps_a", "net_worth", "net_profit", "roe", "roa",
    "pe_ratio", "peg_value", "close", "discount_rate", "dps",
    "paidup_capital", "total_assets", "total_liabilities", "total_equity",
    "reserve", "retained_earning", "distributable_profit",
    "deposit", "loan", "loan_and_advance_bfi",
    "npl", "capital_fund_to_rwa", "cd_ratio",
    "cost_of_fund", "base_rate", "interest_spread",
    "net_interest_income", "net_fee_commission_income", "operating_profit",
    "prev_quarter_profit", "growth_rate",
]

HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "en-US,en;q=0.7",
    "referer": "https://chukul.com/",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/148.0.0.0 Safari/537.36"
    ),
}

session = requests.Session()
session.headers.update(HEADERS)


# ════════════════════════════════════════════════════════════
#  DB schema (same shape as the reference scraper notebook)
# ════════════════════════════════════════════════════════════

def init_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.executescript("""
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
    """)
    conn.commit()
    return conn


# ════════════════════════════════════════════════════════════
#  Snapshot / diff helpers
# ════════════════════════════════════════════════════════════

def fiscal_sort_key(fiscal_year: str, quarter: str):
    """('082/083', 'q3') -> (82, 3) so latest-quarter comparisons sort correctly."""
    try:
        fy = int(fiscal_year.split("/")[0])
    except (ValueError, AttributeError):
        fy = -1
    try:
        q = int(str(quarter).lower().replace("q", "") or -1)
    except ValueError:
        q = -1
    return (fy, q)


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
                "fiscal_year": fy, "quarter": q,
                "eps": eps, "eps_a": eps_a, "net_profit": net_profit, "roe": roe,
                "_key": key,
            }
    return latest


def pct_change(new, old):
    if new is None or old is None or old == 0:
        return None
    return round((new - old) / abs(old) * 100, 2)


# ════════════════════════════════════════════════════════════
#  Chukul API scraper
# ════════════════════════════════════════════════════════════

def api_get(path: str, params: dict = None, retries: int = 3):
    url = f'{CHUKUL_BASE}/{path.lstrip("/")}'
    for attempt in range(1, retries + 1):
        try:
            r = session.get(url, params=params, timeout=15)
            r.raise_for_status()
            return r.json()
        except requests.HTTPError as e:
            if e.response.status_code == 404:
                return None
            if attempt == retries:
                raise
            time.sleep(2 ** attempt)
        except requests.RequestException:
            if attempt == retries:
                raise
            time.sleep(2 ** attempt)


def get_all_stocks():
    return api_get("stock/") or []


def fetch_reports(stock_id: int):
    data = api_get(f"stock/{stock_id}/report/")
    return data if isinstance(data, list) else []


def row_from_quarter(symbol: str, stock_id: int, q: dict, ts: str) -> dict:
    row = {
        "symbol": symbol, "stock_id": stock_id,
        "fiscal_year": q.get("fiscal_year", ""), "quarter": q.get("quarter", ""),
        "file_name": q.get("file_name"), "scraped_at": ts,
    }
    for field in FLOAT_FIELDS:
        v = q.get(field)
        try:
            row[field] = float(v) if v is not None else None
        except (TypeError, ValueError):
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
        file_name, scraped_at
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
        :file_name, :scraped_at
    )
"""


def scrape_symbol(symbol: str, stock_id: int, conn: sqlite3.Connection, ts: str) -> int:
    reports = fetch_reports(stock_id)
    if not reports:
        return 0
    rows = [row_from_quarter(symbol, stock_id, q, ts) for q in reports]
    conn.executemany(INSERT_SQL, rows)
    return len(rows)


# ════════════════════════════════════════════════════════════
#  Discord alert
# ════════════════════════════════════════════════════════════

def fmt(v, suffix=""):
    return f"{v:,.2f}{suffix}" if isinstance(v, (int, float)) else "—"


def fmt_pct(v):
    if v is None:
        return "—"
    arrow = "🔺" if v > 0 else ("🔻" if v < 0 else "▪️")
    return f"{arrow} {v:+.2f}%"


def build_embed(r: dict) -> dict:
    s, prev, new, ch = r["symbol"], r["prev"], r["new"], r["changes"]
    color = 0x00C853 if (ch.get("eps") or 0) >= 0 else 0xFF1744

    description = (
        f"**New report:** `{r['prev_fiscal_year']}/{r['prev_quarter']}` → "
        f"`{r['new_fiscal_year']}/{r['new_quarter']}`\n\n"
        f"**EPS (reported):** {fmt(new['eps'])}  ({fmt_pct(ch['eps'])})\n"
        f"**EPS (annualized):** {fmt(new['eps_a'])}  ({fmt_pct(ch['eps_a'])})\n"
        f"**Net Profit:** {fmt(new['net_profit'])}  ({fmt_pct(ch['net_profit'])})\n"
        f"**ROE:** {fmt(new['roe'], '%')}  ({fmt_pct(ch['roe'])})\n"
    )
    return {
        "title": f"📊 {s} — new fundamentals released",
        "description": description,
        "color": color,
        "footer": {"text": f"Chukul Fundamentals Tracker · {date.today().isoformat()}"},
    }


def send_discord(embeds: list, webhook_url: str) -> bool:
    if not webhook_url:
        print("[Discord] DISCORD_WEBHOOK_URL not set — printing payload instead:")
        print(json.dumps({"embeds": embeds}, indent=2))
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
    print(f"Total stocks from API: {len(all_stocks)}")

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
        if s.get("sector") not in EXCLUDE_SECTORS and not s.get("is_delisted", False)
    ]
    print(f"Tradeable stocks to scrape: {len(tradeable)}")

    # ── Step 3: re-scrape every symbol ──────────────────────
    ts = datetime.now(timezone.utc).isoformat()
    stats = {"ok": 0, "no_data": 0, "error": 0, "total_rows": 0}

    for i, s in enumerate(tradeable, 1):
        symbol, stock_id = s["symbol"], s["id"]
        try:
            n_rows = scrape_symbol(symbol, stock_id, conn, ts)
            status = "ok" if n_rows > 0 else "no_data"
            err = None
            stats["ok" if n_rows > 0 else "no_data"] += 1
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
    else:
        print("No alerts to send this run.")

    print("=" * 60)
    print("DONE")
    print("=" * 60)


if __name__ == "__main__":
    main()
