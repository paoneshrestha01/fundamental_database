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

PRICE_REPO_URL = "https://github.com/menaceXnadin/nepse-historical-market-data-csv.git"
LFS_POINTER_SIGNATURE = "git-lfs.github.com/spec"


class PriceDataUnavailable(Exception):
    """Raised when price history can't be loaded/verified — never fall back
    to silently treating pointer files as data."""


def clone_or_update_price_repo(repo_dir: Path, sparse_paths=("data/stock/adjusted", "data/index/adjusted")):
    repo_dir = Path(repo_dir)
    print(f"[price_history] Target dir: {repo_dir}")

    if not repo_dir.exists():
        print(f"[price_history] Cloning (sparse: {', '.join(sparse_paths)}) …")
        subprocess.run(
            ["git", "clone", "--filter=blob:none", "--sparse", PRICE_REPO_URL, str(repo_dir)],
            check=True,
        )
        subprocess.run(["git", "-C", str(repo_dir), "sparse-checkout", "set", *sparse_paths], check=True)
    else:
        print("[price_history] Repo already present — pulling latest …")
        subprocess.run(["git", "-C", str(repo_dir), "fetch", "--depth", "1", "origin"], check=True)
        subprocess.run(["git", "-C", str(repo_dir), "reset", "--hard", "origin/HEAD"], check=True)

    print("[price_history] Running git lfs pull …")
    result = subprocess.run(
        ["git", "-C", str(repo_dir), "lfs", "pull"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print("[price_history] ⚠️  git lfs pull reported an error:")
        print(result.stdout)
        print(result.stderr)
    else:
        print("[price_history] ✅ git lfs pull completed")

    return repo_dir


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
    df = pd.read_csv(csv_path)
    if not ({'time', 'Date', 'date'} & set(df.columns)) or not ({'close', 'Close'} & set(df.columns)):
        raise PriceDataUnavailable(f'{csv_path.name}: missing date/close columns')
    date_col = next(c for c in ('time', 'Date', 'date') if c in df.columns)
    df.rename(columns={date_col: "date", "Close": "close", "Open": "open",
                        "High": "high", "Low": "low", "Volume": "volume"}, inplace=True)
    raw_dates = df['date']
    numeric_dates = pd.to_numeric(raw_dates, errors='coerce')
    if numeric_dates.notna().all() and len(numeric_dates):
        magnitude = numeric_dates.abs().median()
        if magnitude < 100_000_000:
            df['date'] = pd.to_datetime(raw_dates.astype(str), format='%Y%m%d', errors='raise')
        else:
            df['date'] = pd.to_datetime(numeric_dates, unit='ms' if magnitude > 100_000_000_000 else 's', utc=True).dt.tz_convert('Asia/Kathmandu').dt.tz_localize(None)
    else:
        df['date'] = pd.to_datetime(raw_dates, errors='raise')
        if df['date'].dt.tz is not None:
            df['date'] = df['date'].dt.tz_convert('Asia/Kathmandu').dt.tz_localize(None)
    df['date'] = df['date'].dt.normalize()
    df['close'] = pd.to_numeric(df['close'], errors='coerce')
    if df['date'].isna().any() or df['close'].isna().any() or (df['close'] <= 0).any():
        raise PriceDataUnavailable(f'{csv_path.name}: invalid date or close')
    df = df.sort_values("date").drop_duplicates(subset="date").set_index("date")
    keep = [c for c in ["open", "high", "low", "close", "volume"] if c in df.columns]
    return df[keep]


class PriceHistory:
    """Lazily loads + caches per-symbol OHLCV and the NEPSE market index."""

    def __init__(self, stock_dir: Path, index_dir: Path):
        self.stock_dir = Path(stock_dir)
        self.index_dir = Path(index_dir)
        self._cache = {}
        self._market = None

    def get(self, symbol: str) -> pd.DataFrame:
        if symbol in self._cache:
            return self._cache[symbol]
        fpath = find_symbol_file(self.stock_dir, symbol)
        if fpath is None:
            self._cache[symbol] = None
            return None
        df = load_ohlcv(fpath)
        self._cache[symbol] = df
        return df

    def market(self) -> pd.DataFrame:
        if self._market is None:
            fpath = find_symbol_file(self.index_dir, "NEPSE")
            if fpath is None:
                raise PriceDataUnavailable("NEPSE_adjusted.csv not found in index data dir")
            self._market = load_ohlcv(fpath)
        return self._market
