"""Export one row per current ordinary stock, including rows with no reports."""
import argparse
from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import sqlite3
import sys
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).parent))
from pead_metrics_lib import fiscal_sort_key, compute_sue_for_symbol, event_metrics, recency_metrics, add_scores
from price_history import PriceHistory, PriceDataUnavailable, clone_or_update_price_repo


def pct_change(new, old):
    if pd.isna(new) or pd.isna(old) or old == 0:
        return np.nan
    return (new - old) / abs(old) * 100


def load_data(db):
    if not Path(db).is_file():
        raise ValueError('Database missing. Run fundamentals-tracker.yml first.')
    with closing(sqlite3.connect(f'file:{Path(db).resolve().as_posix()}?mode=ro', uri=True)) as conn:
        cols = {r[1] for r in conn.execute('PRAGMA table_info(fundamentals)')}
        if 'announcementDate' not in cols:
            raise ValueError('announcementDate missing. Run the updated fundamentals tracker first.')
        universe = pd.read_sql_query('''SELECT symbol, name, sector FROM stocks
            WHERE COALESCE(is_delisted,0)=0 AND COALESCE(is_merged,0)=0
            AND (sector IS NULL OR sector NOT IN (13,14,15)) ORDER BY symbol''', conn)
        fund = pd.read_sql_query("SELECT * FROM fundamentals WHERE lower(quarter) IN ('q1','q2','q3','q4')", conn)
        logs = pd.read_sql_query('SELECT symbol, status, error, scraped_at FROM scrape_log', conn).set_index('symbol')
    if universe.empty:
        raise ValueError('No active stocks in database. Refresh the fundamentals tracker.')
    fund = fund[fund.symbol.isin(universe.symbol)].copy()
    fund['announcementDate'] = pd.to_datetime(fund['announcementDate'], format='%Y-%m-%d', errors='coerce')
    for col in ['eps', 'eps_a', 'net_profit', 'roe']:
        fund[col] = pd.to_numeric(fund[col], errors='coerce').replace([np.inf, -np.inf], np.nan)
    if not fund.empty:
        keys = fund.apply(lambda r: fiscal_sort_key(r.fiscal_year, r.quarter), axis=1)
        fund['_fy'] = [k[0] for k in keys]
        fund['_q'] = [k[1] for k in keys]
        keys = ['symbol', '_fy', '_q']
        duplicate = fund.duplicated(keys, keep=False)
        fund['_duplicate_periods'] = fund['symbol'].map(fund.loc[duplicate].groupby('symbol').size()).fillna(0)
        # Conflicting historical aliases must not become two quarters or an arbitrary value.
        for _, group in fund.loc[duplicate].groupby(keys):
            fields = ['eps', 'eps_a', 'net_profit', 'roe', 'announcementDate']
            for field in fields:
                if group[field].nunique(dropna=False) > 1:
                    fund.loc[group.index, field] = pd.NaT if field == 'announcementDate' else np.nan
        fund = fund.sort_values(keys + ['fiscal_year']).drop_duplicates(keys)
    return universe, fund, logs


def build_screener(db, price_hist, as_of, recent_days=7):
    universe, fund, logs = load_data(db)
    market = None
    market_error = None
    if price_hist:
        try:
            market = price_hist.market()
        except PriceDataUnavailable as exc:
            market_error = str(exc)
    rows = []
    for stock in universe.itertuples(index=False):
        sub = fund[fund.symbol == stock.symbol].copy()
        if not sub.empty:
            sub = sub.sort_values(['_fy', '_q'])
            for col in ['eps', 'net_profit']:
                sub = compute_sue_for_symbol(sub, col)
        new = sub.iloc[-1] if len(sub) else pd.Series(dtype=object)
        prev = sub.iloc[-2] if len(sub) > 1 else pd.Series(dtype=object)
        row = {'Symbol': stock.symbol,
               'Prev Fiscal Year': prev.get('fiscal_year'), 'Prev Quarter': prev.get('quarter'),
               'New Fiscal Year': new.get('fiscal_year'), 'New Quarter': new.get('quarter')}
        for key, label, change in [('eps', 'EPS', 'EPS Change (%)'),
                                   ('eps_a', 'EPS (Annualized)', 'EPS Annualized Change (%)'),
                                   ('net_profit', 'Net Profit', 'Net Profit Change (%)'),
                                   ('roe', 'ROE (%)', 'ROE Change (%)')]:
            a, b = new.get(key, np.nan), prev.get(key, np.nan)
            row['Prev ' + label], row['New ' + label] = b, a
            row[change] = pct_change(a, b)
        for col, label in [('eps', 'EPS'), ('net_profit', 'Net Profit')]:
            for suffix, heading in [('expected', 'Expected Earnings'), ('surprise', 'Earnings Surprise'),
                                    ('sue', 'SUE'), ('sue_periods_used', 'SUE History Count'),
                                    ('seasonal_surprise', 'YoY Earnings Surprise'),
                                    ('seasonal_sue', 'SUE Seasonal 8Q'),
                                    ('seasonal_periods_used', 'Seasonal History Count')]:
                row[f'{heading} ({label})'] = new.get(f'{col}_{suffix}', np.nan)
            row[f'SUE Status ({label})'] = ('ok' if pd.notna(new.get(f'{col}_sue', np.nan))
                else 'insufficient_seasonal_history' if pd.isna(new.get(f'{col}_surprise', np.nan))
                else 'insufficient_surprise_history_or_zero_variance')
        ad = new.get('announcementDate', pd.NaT)
        age = (as_of - ad).days if pd.notna(ad) else np.nan
        prices = price_hist.get(stock.symbol) if price_hist else None
        rr = recency_metrics(prices, ad if pd.notna(ad) and ad <= as_of else pd.NaT)
        rr_now = recency_metrics(prices, as_of)
        price_past = prices.loc[prices.index <= as_of] if prices is not None else None
        if price_past is not None:
            price_past = price_past.dropna(subset=['close'])
        latest_price_date = price_past.index.max() if price_past is not None and not price_past.empty else pd.NaT
        log = logs.loc[stock.symbol] if stock.symbol in logs.index else pd.Series(dtype=object)
        row.update({
            'EAR (%)': np.nan, 'Recency Ratio (RR)': rr['value'],
            'RR Status': rr['status'], 'RR High Date': rr['high_date'],
            'RR Price Observations': rr['observations'],
            'RR As Of Run': rr_now['value'], 'RR As Of Run Status': rr_now['status'],
            'Announcement Date': ad.date().isoformat() if pd.notna(ad) else None,
            'Announcement Date Source': 'chukul_report_date' if pd.notna(ad) else 'missing',
            'Days Since Announcement': age,
            'Announcement Status': 'missing' if pd.isna(ad) else ('future' if age < 0 else 'matched'),
            'Company': stock.name, 'Sector ID': stock.sector,
            'Report Status': 'no_quarterly_report' if sub.empty else 'available',
            'Comparison Quarter Gap': (new['_fy']-prev['_fy'])*4+new['_q']-prev['_q'] if len(sub)>1 else np.nan,
            'Latest Price Date': latest_price_date.date().isoformat() if pd.notna(latest_price_date) else None,
            'Price Age Days': (as_of-latest_price_date).days if pd.notna(latest_price_date) else np.nan,
            'Scrape Status': log.get('status', 'not_scraped'),
            'Scrape Error': log.get('error'), 'Fundamentals Scraped At': new.get('scraped_at'),
            'As Of Date (Nepal)': as_of.date().isoformat(),
            'Recent Window Calendar Days': recent_days,
            'Earnings Basis': 'Chukul reported EPS/profit; quarterly vs YTD not verified',
            'Duplicate Fiscal Rows': new.get('_duplicate_periods', 0),
            'Price Load Error': price_hist.errors.get(stock.symbol) if price_hist else 'prices_not_loaded',
            'Invalid Price Date Rows': prices.attrs.get('invalid_date_rows', 0) if prices is not None else np.nan,
            'Invalid Close Rows': prices.attrs.get('invalid_close_rows', 0) if prices is not None else np.nan,
            'Duplicate Price Date Rows': prices.attrs.get('duplicate_date_rows', 0) if prices is not None else np.nan,
            'Market Price Load Error': market_error,
        })
        row.update(event_metrics(prices, market, ad, as_of))
        rows.append(row)
    return add_scores(pd.DataFrame(rows), recent_days)


def send_discord_file(webhook_url, path, message):
    # Never print request exceptions/URLs, which may contain the webhook token.
    try:
        with open(path, 'rb') as stream:
            response = requests.post(webhook_url, data={'content': message},
                                     files={'files[0]': (Path(path).name, stream, 'text/csv')}, timeout=60)
        if response.status_code not in (200, 204):
            raise RuntimeError(f'Discord upload failed (HTTP {response.status_code})')
    except requests.RequestException:
        raise RuntimeError('Discord upload failed: network error') from None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--db', required=True)
    parser.add_argument('--price-repo-dir', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--skip-price-clone', action='store_true')
    parser.add_argument('--as-of', help='YYYY-MM-DD, for reproducible screening; not a point-in-time backtest')
    parser.add_argument('--recent-days', type=int, default=7)
    parser.add_argument('--discord-webhook', default=os.environ.get('DISCORD_PEAD_WEBHOOK_URL', ''))
    parser.add_argument('--require-discord', action='store_true')
    args = parser.parse_args()
    if args.recent_days < 0:
        parser.error('--recent-days must be nonnegative')
    if args.require_discord and not args.discord_webhook:
        parser.error('Set repository secret DISCORD_PEAD_WEBHOOK_URL for #pead-screener')
    now = datetime.now(ZoneInfo('Asia/Kathmandu'))
    as_of = pd.Timestamp(args.as_of or now.date()).normalize()
    repo = Path(args.price_repo_dir)
    if not args.skip_price_clone:
        clone_or_update_price_repo(repo)
    prices = PriceHistory(repo/'data/stock/adjusted', repo/'data/index/adjusted')
    frame = build_screener(args.db, prices, as_of, args.recent_days)
    frame['Run Timestamp (Nepal)'] = now.isoformat()
    path = Path(args.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(path, index=False, encoding='utf-8-sig', float_format='%.6f')
    print(f'Exported {len(frame)} active stocks to {path}')
    for col in ['SUE (EPS)', 'SUE Seasonal 8Q (EPS)', 'EAR (%)', 'Recency Ratio (RR)']:
        print(f'{col}: {frame[col].notna().sum()}/{len(frame)} available')
    if args.discord_webhook:
        send_discord_file(args.discord_webhook, path,
                         f'PEAD screener | {as_of.date()} Nepal | {len(frame)} active stocks. '
                         f'{frame["Recent Complete Signal"].sum()} complete signals within '
                         f'{args.recent_days} calendar days. Blank metrics mean missing/insufficient data; see status columns.')


if __name__ == '__main__':
    main()
