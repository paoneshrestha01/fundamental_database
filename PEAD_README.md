# All-stock PEAD screener

Copy this package's files into the existing `fundamental_database` repository and commit them. Keep the existing `data/` directory and database. The package deliberately contains no `.git` history, database snapshot, HAR, or webhook token.

## Run on GitHub

1. Under **Settings → Secrets and variables → Actions**, add repository secret **`DISCORD_PEAD_WEBHOOK_URL`** with the supplied webhook for **#pead-screener**. Keep `DISCORD_WEBHOOK_URL` for the existing new-report alerts. Webhook URLs are never embedded in the new source.
2. Commit the updated scripts and `.github/workflows/` files to **main**. These workflows explicitly use main, matching the original repository.
3. Run **Chukul Fundamentals Tracker** (`fundamentals-tracker.yml`). It creates the database when absent, or adds `fundamentals.announcementDate TEXT` without deleting existing fundamentals. It fetches the report announcements for every active ordinary stock and backfills matched dates while refreshing reports.
4. **Export Stock Screener** (`export-stock-screener.yml`) runs automatically after a successful tracker run on main, as in the supplied workflow. You can also run it manually after the tracker completes. It creates **`data/stock_screener.csv`**, uploads it to **#pead-screener**, saves a downloadable Actions artifact, and commits the CSV to main. Running it manually after the automatic export sends a second copy.

The tracker's cron remains commented out. Uncomment it when ready to resume scheduled runs. Both workflows share a concurrency group to serialize database/CSV writers. The repository must allow Actions to write repository contents; branch protection may require a different delivery approach if direct bot pushes to main are prohibited.

The export fails clearly if the database was not migrated, the required Discord secret is absent, LFS pointer files remain after download recovery, or the Discord upload fails. A generated CSV remains an Actions artifact if delivery fails. Missing symbol price files or a missing NEPSE file result in blank metrics with status columns. A total fundamentals scrape failure prevents the downstream automatic export. Partial scrape errors remain visible per symbol in the CSV.

## What the CSV includes

One row per current ordinary stock in `stocks`: excludes merged/delisted symbols and sector IDs 13 (mutual funds), 14 (promoter shares), 15 (debentures), matching the project's stock-only intent. Stocks without quarterly reports remain as rows with blank fundamentals. Universe completeness depends on Chukul's stock list; it is not an independently verified exchange listing.

The first 17 columns exactly match the supplied `new_quarterly_reports.csv`: previous/latest fiscal year and quarter, EPS, annualized EPS, net profit, ROE and percentage changes. Previous means the immediately preceding **available** fiscal report, not necessarily the previous calendar quarter; inspect `Comparison Quarter Gap` (1 means consecutive). Change percentages use `(new-old)/abs(old)*100`; zero/missing denominators stay blank.

Additional columns include:

- Expected earnings, earnings surprise, SUE and the number of prior surprise observations, for reported EPS and net profit.
- YoY earnings surprise, seasonal eight-quarter SUE and history counts for EPS and profit.
- EAR, its exact price endpoints, event trading date and completion/data status.
- RR at announcement, high date and price observation count; a separate RR as of the run date.
- Actual announcement date, calendar days since announcement, and trading sessions since announcement (through available NEPSE history; blank if that history is stale).
- Individual metric percentiles, complete-case z-scores, composite score/rank, recent-window flags/rank, source scrape status/time, latest price date/age, duplicate fiscal record count and run timestamp.

No available metric is fabricated or filled with zero. `0` is a valid surprise or return; blank means unavailable. `SUE Status`, history counts, `EAR Status`, `RR Status`, `Report Status`, `Scrape Status`, `Scrape Error` and `Price Age Days` explain availability and freshness.

## Announcement matching

The HAR shows `GET https://chukul.com/api/report/?symbol=ENL` returns quarterly report notices. The parser matches the explicit symbol, fiscal year and quarter in each notice and stores its **`date`** as ISO Gregorian `YYYY-MM-DD`. It does not use the update timestamp, scrape date, file name, fiscal year end or an assumed publication lag. Fiscal year aliases `082/083`, `2082/83` and `2082-2083` normalize to the same start year. Dividend notices, mismatched symbols, ambiguous periods and invalid dates are ignored. Earliest explicit publication wins when the same period is reposted.

Verified against the supplied HAR: ENL `082/083`, `q4` → **2026-08-13**, giving **38 calendar days** on 2026-09-20. Some earlier ENL quarters have no matching notice in the capture; those dates remain blank.

Existing verified `announcementDate` values survive missing announcements or temporary announcement API failures. A legacy `actionDate` column, if present, is left untouched and is **not** copied because its original provenance could include estimates. The screener reads only `announcementDate`. To adapt the notebook separately, replace its SQL/date parsing with this field and ISO date format; its original estimated-date fallback and price-window behavior are not used here.

## Definitions and intentional notebook differences

**Notebook SUE (primary `SUE (EPS)`):** expected earnings equal the last same-quarter value plus the mean change across the four immediately preceding same-quarter annual observations. Surprise = reported earnings minus expected earnings. SUE divides this surprise by the population standard deviation (`ddof=0`) of all earlier valid drift surprises, with at least four earlier surprises. Current/future surprises never enter that denominator. Unlike the old library, the drift uses exactly four prior years. Unlike the notebook's gap edge case, those years must end at the immediately prior year. Profit-based SUE is auxiliary, not an additional composite earnings vote.

**Seasonal eight-quarter SUE:** `UE_t = E_t - E_(t-4)`; `SUE_t = UE_t / sample_std(UE_(t-8), …, UE_(t-1))`. All eight prior quarterly differences must exist and the denominator must be positive. This offers a transparent alternative to the notebook's longer expanding drift history. It uses Chukul's reported values; it is a model-based surprise, **not analyst-consensus surprise**. The prior-eight-quarter seasonal formulation is described in [the original research by Kim et al.](https://www.mdpi.com/2071-1050/11/18/5137).

**EAR (%):** a market-adjusted buy-and-hold return over daily-return event days **[-2,+1]**. Day 0 is the first NEPSE trading date on or after the publication date. Four daily returns require `close[+1]/close[-3]-1`, minus NEPSE's return over exactly the same endpoints, multiplied by 100. Every stock session in that window must exist; prices are never forward-filled across suspension/missing sessions. The notebook instead uses close[-2] to close[+1] (three daily returns); this implementation fixes that off-by-one and avoids independently indexed stock/market windows. EAR stays blank until the +1 session is available. [Brandt, Kishore, Santa-Clara and Venkatachalam](https://www.anderson.ucla.edu/documents/areas/fac/finance/santa_clara_surprises.pdf) motivate announcement-return screening; this implementation uses NEPSE adjustment, not their risk-matched benchmark methodology.

**RR:** `1 - calendar_days_since_52_week_high / 364`, using adjusted closing prices in `(date-364 days, date]`. The primary RR is frozen at the announcement date; `RR As Of Run` is a separate current measure. For tied highs, use the most recent occurrence (the notebook uses the first). Require at least 120 valid price observations, coverage reaching within 10 days of the window start, and a final price no more than 10 days stale. These completeness thresholds are explicit implementation choices, not a claim that every exchange session is present. No post-event price enters event RR. See [Ma, Whidbee and Zhang, Recency Bias and Post-Earnings Announcement Drift](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2469308).

**Comparison/ranking:** each factor's percentile compares its available values across active stocks, with average ranks for ties (`rank(pct=True)*100`). Z-scores use only stocks with SUE, EAR, event RR and a nonfuture announcement. Composite = `(2*z(SUE EPS)+z(RR))/3`, retaining the supplied notebook's actual weights **2:0:1**, including its EAR completeness requirement. This is a live cross-sectional score, not the notebook's trailing event distribution. It does not average arbitrary subsets of available factors. No score is assigned where required normalization has zero dispersion. `Recent Complete Signal` further requires age 0–7 calendar days by default; `Recent Rank` ranks that subset. Raw factor percentiles are retained even where the composite is unavailable.

For a recent-event shortlist, filter `Recent Complete Signal=True`, check `Scrape Status=ok`, blank `Scrape Error`, price freshness and earnings basis, then compare SUE, EAR, RR and `Recent Rank`. The seven-day filter is a user-selected screening horizon, not a forecast that drift lasts seven days. Old reports remain in the file for comparison.

## Data limitations

Chukul's historical EPS/net-profit fields are used as reported. The supplied ENL data contain EPS/annualized EPS and profit relationships that do not establish a consistent standalone-quarter versus cumulative/annualized earnings basis. The code does **not** silently deannualize or subtract cumulative amounts. Same-quarter YoY comparison reduces seasonal mismatch but cannot correct inconsistent source units, share-count changes, restatements or data errors. Verify underlying reports before treating the cross-stock scores as economically comparable.

The supplied database also has DDBL FY 2074 Q2 aliases `074/75` and `074/075` with conflicting EPS. The exporter collapses normalized duplicate periods and blanks conflicting fields rather than choosing an arbitrary value; the affected symbol is flagged by `Duplicate Fiscal Rows`. History requirements then determine whether SUE remains computable.

Adjusted prices come from [the configured NEPSE history repository](https://github.com/menaceXnadin/nepse-historical-market-data-csv), using real Git LFS content. Date-only notices cannot establish before/after-market publication time. Current fundamental snapshots may contain restatements; this is a live screener, **not a point-in-time backtest**. `--as-of` controls date/price cutoffs but does not reconstruct historical report availability. These research-inspired scores have not established a profitable one-week NEPSE strategy after liquidity, costs and execution constraints.

### LFS download verification

The downloader uses a normal full clone, removes any inherited `GIT_ATTR_SOURCE` override, and disables old sparse-checkout settings. It then runs `git lfs pull` for `data/stock/adjusted/*.csv` and `data/index/adjusted/*.csv`, clearing inherited exclude filters. LFS smudging is deferred until this explicit pull. The earlier `GIT_ATTR_SOURCE=HEAD` setting was a bug during clone, where HEAD does not yet exist; it has been removed from all subprocesses. If pointer files remain, it retries with local `.git/info/attributes` rules only for those verified pointers; this also handles upstream pointer blobs missing their LFS attributes. It checks every selected CSV for pointers before reporting success. Download errors remain visible and stop the run; no missing LFS prices are replaced by zero.

This addresses the reported `ACLBSL_adjusted.csv: Git LFS content not downloaded` failure even when the earlier plain `git lfs pull` returned exit status zero. The repository URL and directory layout are unchanged. See [Git LFS's sparse-checkout and attribute guidance](https://github.com/git-lfs/git-lfs/blob/main/docs/man/git-lfs-pull.adoc). Regression tests cover zero-exit/no-download behavior, local-attribute recovery and failure propagation. An offline integration test with real Git/LFS successfully hydrated both stock and index pointers from a local remote without upstream attributes; the external repository's current LFS availability was not verified locally.

## Local execution and verification

Use Python 3.11+:

```sh
pip install -r requirements.txt
python -m unittest discover -s tests -v
python scrape_and_alert.py
python scripts/export_stock_screener.py --db data/chukul_fundamentals.db --price-repo-dir /tmp/nepse-price-repo --out data/stock_screener.csv
```

Set `DISCORD_PEAD_WEBHOOK_URL` to send the export locally; omit it for a local-only CSV. `--require-discord` makes missing credentials an error. The existing report alerts likewise require `DISCORD_WEBHOOK_URL`; the previous hardcoded fallback has been removed. Use `--skip-price-clone` with an already-downloaded price repository. `--recent-days 7` and `--as-of YYYY-MM-DD` are optional.

Local validation covers schema migration/idempotence, announcement matching and preservation on API failure, active stocks with no reports, SUE arithmetic/no future contamination, missing history/zero variance, EAR alignment and incomplete windows, event-time RR and tied highs, incomplete composite rankings, LFS detection, newest dated CSV selection and Discord failure propagation. A separate replay of the attached HAR against a copy of the supplied database verified 304 active rows, the exact 17 original column headings and ENL's date/age. No live all-market scrape, GitHub Actions run or Discord message was performed during local verification.

## Invalid OHLCV rows

Invalid or nonpositive/nonfinite closes become missing values on their original dates, never zero or forward-filled prices. Bad dates are counted and removed; because their place in history is unknown, event EAR and RR remain unavailable for that symbol. Conflicting duplicate closes become missing. EAR requires valid closes throughout its event window; RR is unavailable if any close in its 52-week window is missing. CSV columns expose invalid-date, invalid-close and duplicate-date counts plus per-symbol and market file errors. Unreadable symbol files do not stop other stocks from exporting. The latest price date refers to a valid closing price.

This differs from the supplied notebook, whose loader reads OHLC values without an all-file close validation. Verified against 474 older local adjusted-price files (including SMH with three invalid closes) and 21 regression tests. The latest upstream SMH contents were not directly inspected.
