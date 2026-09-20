"""Live-screen metrics; see PEAD_README.md for definitions and caveats."""
import numpy as np
import pandas as pd
from announcements import fiscal_year_start


def fiscal_sort_key(fiscal_year, quarter):
    return fiscal_year_start(fiscal_year), int(str(quarter).lower().replace('q', ''))


def compute_sue_for_symbol(rows, value_col):
    rows = rows.sort_values(['_fy', '_q']).copy()
    lookup = {(r['_fy'], r['_q']): r[value_col] for _, r in rows.iterrows()}
    history, output = [], []
    for _, row in rows.iterrows():
        fy, q, actual = row['_fy'], row['_q'], row[value_col]
        result = dict(expected=np.nan, surprise=np.nan, sue=np.nan,
                      sue_periods_used=len(history), seasonal_surprise=np.nan,
                      seasonal_sue=np.nan, seasonal_periods_used=0)
        seasonal = [lookup.get((fy - back, q), np.nan) for back in (4, 3, 2, 1)]
        if np.isfinite(actual) and np.isfinite(seasonal).all():
            result['expected'] = seasonal[-1] + np.mean(np.diff(seasonal))
            result['surprise'] = actual - result['expected']
            if len(history) >= 4 and np.std(history, ddof=0) > 0:
                result['sue'] = result['surprise'] / np.std(history, ddof=0)
            history.append(result['surprise'])
        prior = lookup.get((fy - 1, q), np.nan)
        if np.isfinite(actual) and np.isfinite(prior):
            result['seasonal_surprise'] = actual - prior
        diffs = []
        period = int(fy * 4 + q - 1)
        for p in range(period - 8, period):
            y, zero_q = divmod(p, 4)
            a, b = lookup.get((y, zero_q + 1), np.nan), lookup.get((y - 1, zero_q + 1), np.nan)
            if np.isfinite(a) and np.isfinite(b):
                diffs.append(a - b)
        result['seasonal_periods_used'] = len(diffs)
        if len(diffs) == 8 and np.std(diffs, ddof=1) > 0:
            result['seasonal_sue'] = result['seasonal_surprise'] / np.std(diffs, ddof=1)
        output.append(result)
    for key in output[0] if output else []:
        rows[f'{value_col}_{key}'] = [r[key] for r in output]
    return rows


def event_metrics(stock, market, announcement, as_of):
    """Four daily returns [-2,+1]: close[-3] to close[+1], NEPSE calendar."""
    result = {'EAR (%)': np.nan, 'EAR Status': 'missing_announcement',
              'EAR Start Date': None, 'EAR End Date': None,
              'Event Trading Date': None, 'Trading Days Since Announcement': np.nan}
    if pd.isna(announcement):
        return result
    if announcement > as_of:
        result['EAR Status'] = 'future_announcement'
        return result
    if market is None or market.empty:
        result['EAR Status'] = 'missing_market_prices'
        return result
    market = market.loc[market.index <= as_of]
    pos = market.index.searchsorted(announcement)
    if pos >= len(market):
        result['EAR Status'] = 'pending_event_session_or_stale_market'
        return result
    event = market.index[pos]
    if (event - announcement).days > 10:
        result['EAR Status'] = 'market_calendar_gap'
        return result
    result['Event Trading Date'] = event.date().isoformat()
    if (as_of - market.index.max()).days <= 10:
        result['Trading Days Since Announcement'] = len(market) - pos - 1
    if pos < 3 or pos + 1 >= len(market):
        result['EAR Status'] = 'incomplete_event_window'
        return result
    dates = market.index[pos - 3:pos + 2]
    result.update({'EAR Start Date': dates[0].date().isoformat(),
                   'EAR End Date': dates[-1].date().isoformat()})
    if stock is None:
        result['EAR Status'] = 'missing_stock_prices'
        return result
    if stock.attrs.get('invalid_date_rows', 0) or market.attrs.get('invalid_date_rows', 0):
        result['EAR Status'] = 'unlocatable_invalid_date_rows'
        return result
    values = stock.reindex(dates)['close']
    if values.isna().any() or (values <= 0).any():
        result['EAR Status'] = 'missing_stock_event_sessions'
        return result
    benchmark = market.loc[dates, 'close']
    if benchmark.isna().any() or (benchmark <= 0).any():
        result['EAR Status'] = 'invalid_market_prices'
        return result
    result['EAR (%)'] = ((values.iloc[-1] / values.iloc[0] - 1) -
                         (benchmark.iloc[-1] / benchmark.iloc[0] - 1)) * 100
    result['EAR Status'] = 'ok'
    return result


def recency_metrics(prices, as_of):
    result = {'value': np.nan, 'status': 'missing_date', 'high_date': None, 'observations': 0}
    if pd.isna(as_of):
        return result
    if prices is None or prices.empty:
        result['status'] = 'missing_stock_prices'
        return result
    if prices.attrs.get('invalid_date_rows', 0):
        result['status'] = 'unlocatable_invalid_date_rows'
        return result
    past = prices.loc[prices.index <= as_of]
    start = as_of - pd.Timedelta(days=364)
    window = past.loc[past.index > start, 'close']
    if window.isna().any():
        result['status'] = 'invalid_close_in_52_week_window'
        return result
    result['observations'] = len(window)
    if window.empty or (as_of - window.index[-1]).days > 10:
        result['status'] = 'stale_or_missing_prices'
        return result
    if past.index.min() > start + pd.Timedelta(days=10) or len(window) < 120:
        result['status'] = 'insufficient_52_week_history'
        return result
    high_date = window[window == window.max()].index[-1]
    result.update(value=1 - (as_of - high_date).days / 364, status='ok',
                  high_date=high_date.date().isoformat())
    return result


def add_scores(df, recent_days=7):
    factors = ['SUE (EPS)', 'EAR (%)', 'Recency Ratio (RR)']
    complete = df[factors].notna().all(axis=1) & df['Days Since Announcement'].ge(0)
    df['Composite Factors Used'] = df[factors].notna().sum(axis=1)
    for col in factors + ['SUE Seasonal 8Q (EPS)', 'SUE (Net Profit)']:
        df[col + ' Percentile'] = df[col].rank(pct=True, method='average') * 100
        std = df.loc[complete, col].std(ddof=1)
        df[col + ' Z'] = np.nan
        if pd.notna(std) and std > 0:
            df.loc[complete, col + ' Z'] = (df.loc[complete, col] - df.loc[complete, col].mean()) / std
    df['Composite Score'] = (2 * df['SUE (EPS) Z'] + df['Recency Ratio (RR) Z']) / 3
    df['Composite Rank'] = df['Composite Score'].rank(ascending=False, method='min')
    df['Within Recent Window'] = df['Days Since Announcement'].between(0, recent_days)
    df['Recent Complete Signal'] = complete & df['Within Recent Window'] & df['Composite Score'].notna()
    df['Recent Rank'] = df['Composite Score'].where(df['Recent Complete Signal']).rank(ascending=False, method='min')
    return df.sort_values(['Recent Complete Signal', 'Composite Score', 'Symbol'], ascending=[False, False, True], na_position='last')
