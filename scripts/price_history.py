"""
Loads adjusted daily OHLCV price history for NEPSE stocks + the NEPSE market
index from menaceXnadin/nepse-historical-market-data-csv (a GitHub repo using
Git LFS for the actual CSV content).

Defensive design: LFS pulls can silently fail and leave pointer-file text
("version https://git-lfs.github.com/spec/v1 ...") sitting in place of real
CSV content. Reading that as data would silently produce nonsense (e.g. an
EAR of 0% everywhere). This module checks for that explicitly and fails
loudly with a clear message rather than letting it happen quietly.
"""

import os
import re
import subprocess
from pathlib import Path

import pandas as pd
import numpy as np

PRICE_REPO_URL = "https://github.com/menaceXnadin/nepse-historical-market-data-csv.git"
LFS_POINTER_SIGNATURE = "git-lfs.github.com/spec"


class PriceDataUnavailable(Exception):
    """Raised when price history can't be loaded/verified — never fall back
    to silently treating pointer files as data."""


def clone_or_update_price_repo(repo_dir: Path, sparse_paths=("data/stock/adjusted", "data/index/adjusted")):
    repo_dir = Path(repo_dir)
    print(f"[price_history] Target dir: {repo_dir}")
    env = os.environ.copy()
    # HEAD does not exist during clone: never inherit an attribute-source override.
    # Use a full checkout, then download the required LFS paths explicitly.
    env.pop('GIT_ATTR_SOURCE', None)
    env.update(GIT_LFS_SKIP_SMUDGE="1", GIT_LFS_SKIP_DOWNLOAD_ERRORS="0")

    def git(*args):
        return subprocess.run(["git", "-C", str(repo_dir), *args], check=True, env=env)

    if not repo_dir.exists():
        print('[price_history] Cloning repository (normal full checkout) ...')
        subprocess.run(
            ["git", "clone", PRICE_REPO_URL, str(repo_dir)],
            check=True, env=env,
        )
    else:
        print("[price_history] Repo already present — pulling latest …")
        if not (repo_dir / '.git').is_dir():
            raise PriceDataUnavailable(f'{repo_dir} exists but is not a standalone Git checkout')
        git("fetch", "--depth", "1", "origin", "HEAD")
        git("reset", "--hard", "FETCH_HEAD")
    # Also repair working directories left by the previous sparse downloader.
    git("sparse-checkout", "disable")

    files = sorted(p for directory in sparse_paths for p in (repo_dir / directory).glob('*.csv'))
    if not files:
        raise PriceDataUnavailable('No adjusted price CSVs found in the price repository')
    includes = ','.join(f'{directory}/*.csv' for directory in sparse_paths)

    def hydrate():
        try:
            git('lfs', 'pull', f'--include={includes}', '--exclude=', 'origin')
        except subprocess.CalledProcessError as exc:
            raise PriceDataUnavailable(
                'Git LFS download/checkout failed. Check the preceding LFS output for '
                'missing objects, authentication, or repository bandwidth/quota errors.'
            ) from exc

    print('[price_history] Fetching current-revision LFS objects for adjusted stocks and indices ...')
    hydrate()
    remaining = [p for p in files if is_lfs_pointer(p)]
    if remaining:
        # Some upstream snapshots contain pointer blobs without matching attributes.
        # Restore attributes locally ONLY for verified pointers; do not alter upstream files.
        info = repo_dir / '.git' / 'info'
        info.mkdir(parents=True, exist_ok=True)
        attributes = info / 'attributes'
        existing = attributes.read_text(encoding='utf-8') if attributes.exists() else ''
        rules = [f'{p.relative_to(repo_dir).as_posix()} filter=lfs diff=lfs merge=lfs -text' for p in remaining]
        additions = [rule for rule in rules if rule not in existing.splitlines()]
        if additions:
            with attributes.open('a', encoding='utf-8') as stream:
                stream.write('\n' + '\n'.join(additions) + '\n')
        print(f'[price_history] Retrying {len(remaining)} pointers with explicit local LFS attributes ...')
        hydrate()
    remaining = [p for p in files if is_lfs_pointer(p)]
    if remaining:
        names = ', '.join(p.name for p in remaining[:5])
        raise PriceDataUnavailable(
            f'{len(remaining)} LFS pointer files remain after explicit fetch/checkout: {names}. '
            'Actual price data was not downloaded; refusing to calculate EAR/RR from pointers.'
        )
    if not list((repo_dir / sparse_paths[0]).glob('*.csv')) or find_symbol_file(repo_dir / sparse_paths[1], 'NEPSE') is None:
        raise PriceDataUnavailable('Adjusted stock CSVs or NEPSE adjusted index CSV are missing')
    print(f'[price_history] Verified {len(files)} adjusted CSV files: no LFS pointers remain.')

    return repo_dir


def is_lfs_pointer(path: Path) -> bool:
    with path.open('rb') as stream:
        return LFS_POINTER_SIGNATURE.encode('ascii') in stream.read(500)


def verify_real_data(sample_csv: Path):
    """Raise PriceDataUnavailable if `sample_csv` is still an LFS pointer file
    rather than actual CSV content."""
    with open(sample_csv, "r", errors="ignore") as f:
        head = f.read(500)
    if LFS_POINTER_SIGNATURE in head:
        raise PriceDataUnavailable(
            f"{sample_csv} is still a Git LFS pointer file, not real data. "
            f"LFS content did not download — check the git lfs pull output above. "
            f"First 200 chars of file: {head[:200]!r}"
        )
    df = pd.read_csv(sample_csv, nrows=5)
    date_col = "time" if "time" in df.columns else ("Date" if "Date" in df.columns else None)
    close_col = "close" if "close" in df.columns else ("Close" if "Close" in df.columns else None)
    if date_col is None or close_col is None:
        raise PriceDataUnavailable(
            f"{sample_csv} doesn't have the expected date/close columns. "
            f"Got columns: {list(df.columns)}"
        )
    print(f"[price_history] ✅ Verified real data in {sample_csv.name} "
          f"(columns: {list(df.columns)}, {len(df)}+ rows)")


def find_symbol_file(data_dir: Path, symbol: str):
    """Locate CSV for a symbol. Handles dated (SYMBOL_YYYY_MM_DD_adjusted.csv)
    and plain (SYMBOL_adjusted.csv) filenames."""
    if not Path(data_dir).exists():
        return None
    all_files = os.listdir(data_dir)
    pattern = re.compile(rf"^{re.escape(symbol)}_(\d{{4}}_\d{{2}}_\d{{2}})_adjusted\.csv$", re.IGNORECASE)
    for fname in sorted(all_files, reverse=True):
        if pattern.match(fname):
            return Path(data_dir) / fname
    fallback = f"{symbol.upper()}_adjusted.csv"
    if fallback in all_files:
        return Path(data_dir) / fallback
    return None


def load_ohlcv(csv_path: Path) -> pd.DataFrame:
    with open(csv_path, encoding='utf-8', errors='replace') as stream:
        if LFS_POINTER_SIGNATURE in stream.read(500):
            raise PriceDataUnavailable(f'{csv_path.name}: Git LFS content not downloaded')
    try:
        df = pd.read_csv(csv_path)
    except (pd.errors.EmptyDataError, pd.errors.ParserError, UnicodeError) as exc:
        raise PriceDataUnavailable(f'{csv_path.name}: unreadable CSV ({type(exc).__name__})') from exc
    if not ({'time', 'Date', 'date'} & set(df.columns)) or not ({'close', 'Close'} & set(df.columns)):
        raise PriceDataUnavailable(f'{csv_path.name}: missing date/close columns')
    date_col = next(c for c in ('time', 'Date', 'date') if c in df.columns)
    df.rename(columns={date_col: "date", "Close": "close", "Open": "open",
                        "High": "high", "Low": "low", "Volume": "volume"}, inplace=True)
    raw_dates = df['date']
    numeric_dates = pd.to_numeric(raw_dates, errors='coerce')
    if numeric_dates[raw_dates.notna()].notna().all() and raw_dates.notna().any():
        magnitude = numeric_dates.abs().median()
        if magnitude < 100_000_000:
            df['date'] = pd.to_datetime(numeric_dates.astype('Int64').astype(str), format='%Y%m%d', errors='coerce')
        else:
            df['date'] = pd.to_datetime(numeric_dates, unit='ms' if magnitude > 100_000_000_000 else 's', utc=True, errors='coerce').dt.tz_convert('Asia/Kathmandu').dt.tz_localize(None)
    else:
        df['date'] = pd.to_datetime(raw_dates, format='mixed', errors='coerce')
        if df['date'].dt.tz is not None:
            df['date'] = df['date'].dt.tz_convert('Asia/Kathmandu').dt.tz_localize(None)
    df['date'] = df['date'].dt.normalize()
    df['close'] = pd.to_numeric(df['close'], errors='coerce')
    bad_dates = int(df['date'].isna().sum())
    bad_close = ~np.isfinite(df['close']) | (df['close'] <= 0)
    bad_closes = int(bad_close.sum())
    # Keep dated invalid closes as NaN: do not hide gaps or fill them forward.
    df.loc[bad_close, 'close'] = np.nan
    df = df.dropna(subset=['date']).copy()
    duplicates = int(df.duplicated('date', keep=False).sum())
    for _, group in df.loc[df.duplicated('date', keep=False)].groupby('date'):
        if group['close'].nunique(dropna=False) > 1:
            df.loc[group.index, 'close'] = np.nan
    df = df.sort_values("date").drop_duplicates(subset="date").set_index("date")
    keep = [c for c in ["open", "high", "low", "close", "volume"] if c in df.columns]
    df = df[keep]
    df.attrs.update(invalid_date_rows=bad_dates, invalid_close_rows=bad_closes,
                    duplicate_date_rows=duplicates)
    if bad_dates or bad_closes or duplicates:
        print(f'[price_history] {csv_path.name}: {bad_dates} invalid dates, '
              f'{bad_closes} invalid closes, {duplicates} duplicate-date rows; retained as data-quality flags.')
    return df


class PriceHistory:
    """Lazily loads + caches per-symbol OHLCV and the NEPSE market index."""

    def __init__(self, stock_dir: Path, index_dir: Path):
        self.stock_dir = Path(stock_dir)
        self.index_dir = Path(index_dir)
        self._cache = {}
        self._market = None
        self.errors = {}

    def get(self, symbol: str) -> pd.DataFrame:
        if symbol in self._cache:
            return self._cache[symbol]
        fpath = find_symbol_file(self.stock_dir, symbol)
        if fpath is None:
            self.errors[symbol] = 'missing_price_file'
            self._cache[symbol] = None
            return None
        try:
            df = load_ohlcv(fpath)
        except PriceDataUnavailable as exc:
            self.errors[symbol] = str(exc)
            print(f'[price_history] {exc}; price metrics unavailable for {symbol}.')
            self._cache[symbol] = None
            return None
        self._cache[symbol] = df
        return df

    def market(self) -> pd.DataFrame:
        if self._market is None:
            fpath = find_symbol_file(self.index_dir, "NEPSE")
            if fpath is None:
                raise PriceDataUnavailable("NEPSE_adjusted.csv not found in index data dir")
            self._market = load_ohlcv(fpath)
        return self._market
