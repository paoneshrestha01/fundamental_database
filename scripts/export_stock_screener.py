"""
Export a live, all-stocks screening CSV: for every currently-tracked symbol
(not just ones with a fresh report this run), the fundamentals-change
columns matching new_quarterly_reports.csv's format, PLUS the PEAD signal
metrics — Earnings Surprise, SUE, EAR, Recency Ratio, composite score — and
a "days since announcement" freshness column, since the papers' drift decays
over roughly a quarter and matters most in the first couple of weeks.

Sent as a file attachment to the Discord fundamentals-alerts channel.

Usage:
    python scripts/export_stock_screener.py \
        --db data/chukul_fundamentals.db \
        --price-repo-dir /tmp/nepse-price-repo \
        --out data/stock_screener.csv \
        --discord-webhook "$DISCORD_FUNDAMENTALS_WEBHOOK_URL"
"""

import sys
import argparse
import sqlite3
from pathlib import Path
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).parent))
from pead_metrics_lib import (   # noqa: E402
    fiscal_sort_key, compute_sue_for_symbol, compute_ear, compute_rr, add_composite_score,
)
from bs_calendar import period_end_ad  # noqa: E402

ANNOUNCEMENT_LAG_DAYS_FALLBACK = 30  # only used when actionDate is missing


# ════════════════════════════════════════════════════════════
#  Announcement date: real actionDate, else estimated fallback
# ════════════════════════════════════════════════════════════

def resolve_announcement_date(row) -> tuple:
    """Returns (date, source) where source is 'actual' or 'estimated'."""
    if pd.notna(row["actionDate_parsed"]):
        return row["actionDate_parsed"], "actual"
    try:
        pe = period_end_ad(row["fiscal_year"], row["quarter"])
        est = pd.Timestamp(pe) + pd.Timedelta(days=ANNOUNCEMENT_LAG_DAYS_FALLBACK)
        return est, "estimated"
    except (KeyError, ValueError):
        return pd.NaT, "unknown"


def pct_change(new, old):
    if new is None or old is None or pd.isna(new) or pd.isna(old) or old == 0:
        return None
    return round((new - old) / abs(old) * 100, 2)


# ════════════════════════════════════════════════════════════
#  Discord file upload
# ════════════════════════════════════════════════════════════

def send_discord_file(webhook_url: str, file_path: Path, message: str) -> bool:
    if not webhook_url:
        print("[Discord] No webhook URL provided — skipping send.")
        return False
    try:
        with open(file_path, "rb") as f:
            files = {"file": (file_path.name, f, "text/csv")}
            data = {"content": message}
            r = requests.post(webhook_url, data=data, files=files, timeout=30)
        if r.status_code in (200, 204):
            print(f"[Discord] ✅ Sent {file_path.name} to fundamentals channel")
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
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--price-repo-dir", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--discord-webhook", default=None)
    ap.add_argument("--skip-price-clone", action="store_true")
    args = ap.parse_args()

    print("=" * 60)
    print("STOCK SCREENER EXPORT — SUE / EAR / RR / Composite")
    print("=" * 60)
    run_time = datetime.now(timezone.utc)
    print(f"Run time (UTC): {run_time.isoformat()}")

    # ── Load fundamentals ──────────────────────────────────
    print(f"\nLoading fundamentals from: {args.db}")
    conn = sqlite3.connect(args.db)
    fund = pd.read_sql_query(
        "SELECT symbol, fiscal_year, quarter, eps, eps_a, net_profit, roe, actionDate "
        "FROM fundamentals WHERE quarter IN ('q1','q2','q3','q4')", conn
    )
    conn.close()
    print(f"  {len(fund):,} rows, {fund['symbol'].nunique()} symbols")

    fund["actionDate_parsed"] = pd.to_datetime(fund["actionDate"], format="%Y/%m/%d", errors="coerce")
    fund[["_fy", "_q"]] = fund.apply(
        lambda r: pd.Series(fiscal_sort_key(r["fiscal_year"], r["quarter"])), axis=1
    )
    fund = fund.sort_values(["symbol", "_fy", "_q"]).reset_index(drop=True)

    # ── SUE (EPS + Net Profit) — needs full history per symbol ──
    print("\nComputing SUE (EPS-based + Net Profit-based) …")
    symbols = fund["symbol"].unique()
    sue_parts = []
    for i, sym in enumerate(symbols, 1):
        sub = fund[fund["symbol"] == sym].sort_values(["_fy", "_q"])
        sub = compute_sue_for_symbol(sub, "eps")
        sub = compute_sue_for_symbol(sub, "net_profit")
        sue_parts.append(sub)
        if i % 50 == 0:
            print(f"  … SUE computed for {i}/{len(symbols)} symbols")
    fund = pd.concat(sue_parts).sort_index()
    print(f"✅ SUE computed for {len(symbols)} symbols")

    # ── Announcement date resolution (actual + fallback) ────
    print("\nResolving announcement dates (real actionDate, else estimated) …")
    resolved = fund.apply(resolve_announcement_date, axis=1, result_type="expand")
    fund["announcement_date"] = resolved[0]
    fund["announcement_date_source"] = resolved[1]
    src_counts = fund["announcement_date_source"].value_counts()
    print(f"  actual: {src_counts.get('actual', 0):,}  "
          f"estimated: {src_counts.get('estimated', 0):,}  "
          f"unknown: {src_counts.get('unknown', 0):,}")

    # ── Take latest 2 quarters per symbol (prev/new comparison) ──
    print("\nBuilding prev/new comparison rows (latest quarter per symbol) …")
    latest_two_idx = (
        fund.groupby("symbol")[["_fy", "_q"]]
        .apply(lambda g: g.sort_values(["_fy", "_q"]).index[-2:])
    )
    screener_rows = []
    for sym in symbols:
        sub = fund[fund["symbol"] == sym].sort_values(["_fy", "_q"])
        if len(sub) == 0:
            continue
        new_row = sub.iloc[-1]
        prev_row = sub.iloc[-2] if len(sub) >= 2 else None
        screener_rows.append({"symbol": sym, "new_row": new_row, "prev_row": prev_row})

    # ── Price history (RR + EAR) ────────────────────────────
    print(f"\nLoading price history …")
    from price_history import clone_or_update_price_repo, verify_real_data, PriceHistory

    repo_dir = Path(args.price_repo_dir)
    if not args.skip_price_clone:
        clone_or_update_price_repo(repo_dir)

    stock_dir = repo_dir / "data" / "stock" / "adjusted"
    index_dir = repo_dir / "data" / "index" / "adjusted"

    sample = next((f for f in stock_dir.iterdir() if f.suffix == ".csv"), None) if stock_dir.exists() else None
    if sample is None:
        print(f"⚠️  No CSV files found in {stock_dir} — RR/EAR will be null for all rows this run.")
        price_hist = None
    else:
        verify_real_data(sample)
        price_hist = PriceHistory(stock_dir, index_dir)

    # ── Assemble output rows ────────────────────────────────
    print("\nAssembling screener rows (fundamentals change + RR + EAR + freshness) …")
    out_rows = []
    for i, item in enumerate(screener_rows, 1):
        sym, new_row, prev_row = item["symbol"], item["new_row"], item["prev_row"]
        ad = new_row["announcement_date"]
        ad_source = new_row["announcement_date_source"]

        rr = compute_rr(price_hist, sym, ad) if price_hist is not None else None
        ear = compute_ear(price_hist, sym, ad) if price_hist is not None else None

        days_since = (pd.Timestamp(run_time.date()) - ad).days if pd.notna(ad) else None

        row = {
            "Symbol": sym,
            "Prev Fiscal Year": prev_row["fiscal_year"] if prev_row is not None else None,
            "Prev Quarter": prev_row["quarter"] if prev_row is not None else None,
            "New Fiscal Year": new_row["fiscal_year"],
            "New Quarter": new_row["quarter"],
            "Prev EPS": prev_row["eps"] if prev_row is not None else None,
            "New EPS": new_row["eps"],
            "EPS Change (%)": pct_change(new_row["eps"], prev_row["eps"]) if prev_row is not None else None,
            "Prev EPS (Annualized)": prev_row["eps_a"] if prev_row is not None else None,
            "New EPS (Annualized)": new_row["eps_a"],
            "EPS Annualized Change (%)": pct_change(new_row["eps_a"], prev_row["eps_a"]) if prev_row is not None else None,
            "Prev Net Profit": prev_row["net_profit"] if prev_row is not None else None,
            "New Net Profit": new_row["net_profit"],
            "Net Profit Change (%)": pct_change(new_row["net_profit"], prev_row["net_profit"]) if prev_row is not None else None,
            "Prev ROE (%)": prev_row["roe"] if prev_row is not None else None,
            "New ROE (%)": new_row["roe"],
            "ROE Change (%)": pct_change(new_row["roe"], prev_row["roe"]) if prev_row is not None else None,
            "Earnings Surprise (EPS)": new_row.get("eps_surprise"),
            "SUE (EPS)": new_row.get("eps_sue"),
            "Earnings Surprise (Net Profit)": new_row.get("net_profit_surprise"),
            "SUE (Net Profit)": new_row.get("net_profit_sue"),
            "EAR (%)": ear,
            "Recency Ratio (RR)": rr,
            "Announcement Date": ad.strftime("%Y-%m-%d") if pd.notna(ad) else None,
            "Announcement Date Source": ad_source,
            "Days Since Announcement": days_since,
        }
        out_rows.append(row)
        if i % 50 == 0:
            print(f"  … {i}/{len(screener_rows)} symbols assembled")

    screener_df = pd.DataFrame(out_rows)
    print(f"✅ Assembled {len(screener_df)} symbol rows")

    # ── Composite score — whole-universe z-score (this is a live cross-section,
    #    not a per-quarter backtest bucket, so we rank everything against
    #    everything currently in the table) ──
    print("\nComputing composite score (whole-universe z-score) …")
    screener_df = add_composite_score(
        screener_df, ["SUE (EPS)", "SUE (Net Profit)", "Recency Ratio (RR)", "EAR (%)"]
    )
    screener_df = screener_df.rename(columns={
        "composite_score": "Composite Score", "composite_factors_used": "Composite Factors Used"
    })
    screener_df["Composite Rank"] = screener_df["Composite Score"].rank(ascending=False, method="min")
    screener_df = screener_df.sort_values("Composite Score", ascending=False)

    drop_z_cols = [c for c in screener_df.columns if c.endswith("_z")]
    screener_df = screener_df.drop(columns=drop_z_cols)

    screener_df.to_csv(args.out, index=False)
    print(f"\n✅ Wrote screener CSV → {args.out} ({len(screener_df)} rows)")

    print("\nCoverage summary:")
    for col in ["SUE (EPS)", "SUE (Net Profit)", "EAR (%)", "Recency Ratio (RR)", "Composite Score"]:
        n = screener_df[col].notna().sum()
        print(f"  {col:<26}: {n}/{len(screener_df)} ({n/len(screener_df)*100:.1f}%)")

    n_actual = (screener_df["Announcement Date Source"] == "actual").sum()
    print(f"  Announcement dates — actual: {n_actual}, "
          f"estimated: {(screener_df['Announcement Date Source']=='estimated').sum()}, "
          f"unknown: {(screener_df['Announcement Date Source']=='unknown').sum()}")

    print("\nTop 10 by composite score:")
    show_cols = ["Symbol", "New Fiscal Year", "New Quarter", "SUE (EPS)", "SUE (Net Profit)",
                 "EAR (%)", "Recency Ratio (RR)", "Days Since Announcement", "Composite Score"]
    print(screener_df[show_cols].head(10).to_string(index=False))

    # ── Send to Discord ─────────────────────────────────────
    if args.discord_webhook:
        top5 = screener_df.head(5)
        summary_lines = [
            f"**📊 Stock Screener — {date.today().isoformat()}**",
            f"{len(screener_df)} symbols ranked by composite SUE+EAR+RR score.",
            "",
            "**Top 5:**",
        ]
        for _, r in top5.iterrows():
            summary_lines.append(
                f"`{r['Symbol']}` — composite {r['Composite Score']:.2f} "
                f"(SUE {r['SUE (EPS)']}, EAR {r['EAR (%)']}%, RR {r['Recency Ratio (RR)']}, "
                f"{r['Days Since Announcement']}d since announcement)"
            )
        send_discord_file(args.discord_webhook, Path(args.out), "\n".join(summary_lines))

    print("\n" + "=" * 60)
    print("DONE")
    print("=" * 60)


if __name__ == "__main__":
    main()
