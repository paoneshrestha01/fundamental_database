"""
Shared PEAD metric calculations — SUE, EAR, RR, composite score.

Single source of truth for this math, imported by both
export_pead_metrics.py (full historical panel) and
export_stock_screener.py (live, all-stocks screening CSV). Keeping this in
one place matters: an earlier version had the EAR window defined two
different ways in two different scripts, which is exactly the kind of
silent drift that produces subtly-wrong numbers on a financial signal.

Conventions (matching the attached papers + the quantpedia reference
implementation, and cross-checked against pead-backtest-rr.ipynb):

  SUE: seasonal random-walk-with-drift earnings surprise, standardized by
       the trailing std. dev. of the symbol's own surprise history.
  EAR: market-adjusted return over a [-2, +1] trading-day window around the
       announcement date (Brandt et al. 2008's exact window).
  RR:  1 - (as_of_date - date_of_52wk_high) / 364, point-in-time.
"""

import numpy as np
import pandas as pd

MIN_SEASONAL_PERIODS = 4    # need >=4 prior same-quarter EPS values for a valid drift
MIN_SURPRISE_PERIODS = 4    # need >=4 prior surprises for a stable std dev

EAR_WINDOW_BEFORE = 2        # trading days before announcement
EAR_WINDOW_AFTER = 1         # trading days after announcement (matches papers' [-2,+1])
RR_LOOKBACK_DAYS = 364       # 52-week window for recency ratio
RR_MAX_STALENESS_DAYS = 10   # if price history doesn't reach within this many calendar
                              # days of as_of_date, treat RR as undefined rather than
                              # silently basing it on a stale, incomplete window


# ════════════════════════════════════════════════════════════
#  Fiscal quarter ordering
# ════════════════════════════════════════════════════════════

def fiscal_sort_key(fiscal_year: str, quarter: str):
    try:
        fy = int(str(fiscal_year).split("/")[0])
    except (ValueError, AttributeError):
        fy = -1
    try:
        q = int(str(quarter).lower().replace("q", "") or -1)
    except ValueError:
        q = -1
    return (fy, q)


# ════════════════════════════════════════════════════════════
#  SUE — seasonal random walk with drift
# ════════════════════════════════════════════════════════════

def compute_sue_for_symbol(rows: pd.DataFrame, value_col: str) -> pd.DataFrame:
    """rows: one symbol's fundamentals, sorted by fiscal_sort_key ascending.
    Returns the same rows with {value_col}_expected, {value_col}_surprise,
    {value_col}_sue, {value_col}_sue_periods_used columns added."""
    rows = rows.copy()
    n = len(rows)
    expected = [None] * n
    surprise = [None] * n
    sue = [None] * n
    periods_used = [0] * n

    fy_list = rows["_fy"].tolist()
    q_list = rows["_q"].tolist()
    val_list = rows[value_col].tolist()
    lookup = {(fy, q): v for fy, q, v in zip(fy_list, q_list, val_list) if v is not None and not pd.isna(v)}

    running_surprises = []

    for i in range(n):
        fy, q, actual = fy_list[i], q_list[i], val_list[i]
        if actual is None or pd.isna(actual):
            continue

        seasonal = []
        back = 1
        while (fy - back, q) in lookup:
            seasonal.append((fy - back, lookup[(fy - back, q)]))
            back += 1
        seasonal.reverse()  # oldest -> newest, ending just before current

        if len(seasonal) >= MIN_SEASONAL_PERIODS:
            vals = [v for _, v in seasonal]
            diffs = np.diff(vals)
            drift = float(np.mean(diffs))
            last_seasonal = vals[-1]
            exp = last_seasonal + drift
            sur = actual - exp
            expected[i] = exp
            surprise[i] = sur

            if len(running_surprises) >= MIN_SURPRISE_PERIODS:
                std = np.std(running_surprises)
                if std > 0:
                    sue[i] = sur / std
                    periods_used[i] = len(running_surprises)
            running_surprises.append(sur)

    rows[f"{value_col}_expected"] = expected
    rows[f"{value_col}_surprise"] = surprise
    rows[f"{value_col}_sue"] = sue
    rows[f"{value_col}_sue_periods_used"] = periods_used
    return rows


# ════════════════════════════════════════════════════════════
#  EAR — [-2,+1] trading-day window abnormal return
# ════════════════════════════════════════════════════════════

def trading_return(prices: pd.DataFrame, center_date, days_before: int, days_after: int):
    """Return over [center - days_before, center + days_after] trading days.
    `center_date` is snapped forward to the next available trading day if it
    isn't one itself. Returns None if there isn't enough history on either side."""
    if prices is None or prices.empty or pd.isna(center_date):
        return None
    idx = prices.index

    pos = idx.searchsorted(center_date, side="left")
    if pos >= len(idx):
        return None

    start_pos = pos - days_before
    end_pos = pos + days_after
    if start_pos < 0 or end_pos > len(idx) - 1:
        return None

    start_price = prices["close"].iloc[start_pos]
    end_price = prices["close"].iloc[end_pos]
    if pd.isna(start_price) or pd.isna(end_price) or start_price == 0:
        return None
    return float(end_price / start_price - 1)


def compute_ear(price_hist, symbol: str, announce_date) -> float:
    """price_hist: a price_history.PriceHistory instance."""
    from price_history import PriceDataUnavailable

    if pd.isna(announce_date):
        return None
    stock_prices = price_hist.get(symbol)
    if stock_prices is None:
        return None
    try:
        market_prices = price_hist.market()
    except PriceDataUnavailable:
        return None

    stock_ret = trading_return(stock_prices, announce_date, EAR_WINDOW_BEFORE, EAR_WINDOW_AFTER)
    market_ret = trading_return(market_prices, announce_date, EAR_WINDOW_BEFORE, EAR_WINDOW_AFTER)
    if stock_ret is None or market_ret is None:
        return None
    return round((stock_ret - market_ret) * 100, 4)  # percent


# ════════════════════════════════════════════════════════════
#  RR — Recency Ratio (timing of 52-week high), point-in-time
# ════════════════════════════════════════════════════════════

def compute_rr(price_hist, symbol: str, as_of_date) -> float:
    if pd.isna(as_of_date):
        return None
    prices = price_hist.get(symbol)
    if prices is None or prices.empty:
        return None

    # Guard against silently computing RR from a stale window: if the price
    # series doesn't actually reach near as_of_date, we don't really know
    # where the 52-week high sits relative to "now" — better to say
    # undefined than quietly answer based on old data.
    latest_available = prices.index.max()
    if (as_of_date - latest_available).days > RR_MAX_STALENESS_DAYS:
        return None

    window_start = as_of_date - pd.Timedelta(days=RR_LOOKBACK_DAYS)
    window = prices.loc[(prices.index > window_start) & (prices.index <= as_of_date)]
    if window.empty or "close" not in window.columns:
        return None

    high_date = window["close"].idxmax()
    rr = 1 - (as_of_date - high_date).days / RR_LOOKBACK_DAYS
    return round(float(rr), 4)


# ════════════════════════════════════════════════════════════
#  Composite score — cross-sectional z-score, NaN-safe average
# ════════════════════════════════════════════════════════════

def zscore(series: pd.Series) -> pd.Series:
    s = series.astype(float)
    mean, std = s.mean(), s.std()
    if std is None or std == 0 or pd.isna(std):
        return pd.Series([np.nan] * len(s), index=s.index)
    return (s - mean) / std


def add_composite_score(df: pd.DataFrame, factor_cols: list, group_col: str = None) -> pd.DataFrame:
    """Z-score each factor (within group_col groups if given, else across the
    whole DataFrame) and average NaN-safely across whichever factors are
    present for that row."""
    df = df.copy()
    z_cols = []
    for col in factor_cols:
        z_col = f"{col}_z"
        if group_col:
            df[z_col] = df.groupby(group_col)[col].transform(zscore)
        else:
            df[z_col] = zscore(df[col])
        z_cols.append(z_col)

    df["composite_score"] = df[z_cols].mean(axis=1, skipna=True)
    df["composite_factors_used"] = df[z_cols].notna().sum(axis=1)
    df.loc[df["composite_factors_used"] == 0, "composite_score"] = np.nan
    return df
