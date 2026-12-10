# Replay verified MeroLagani notices

Four Q1 2083/84 notices have an explicit source ticker, period, and publication
date: [JSLBB](https://merolagani.com/AnnouncementDetail.aspx?id=68440),
[DORDI](https://merolagani.com/AnnouncementDetail.aspx?id=68400),
[IGI](https://merolagani.com/AnnouncementDetail.aspx?id=68430), and
[CHDC](https://merolagani.com/AnnouncementDetail.aspx?id=68449).

The refresh uses this small allowlist before requesting AI guesses for these
notices. This is not a full-archive crawl for explicit symbols and does not
resolve the earlier batch of 52 unprocessed issuer names.

Preview against the current database and a saved announcements CSV from the
repository root:

```sh
python scripts/merolagani_quarterlies.py --archive-csv data/merolagani_quarterly_announcements.csv --source-only
```

Add `--apply` to fill the four verified blank dates in the selected database;
use `--db PATH` to target a copy first. Missing rows, ambiguous periods, changed
notices and conflicting nonblank dates are skipped. The targeted replay prints
a JSON audit and does not rewrite the two reconciliation CSVs. A normal refresh
rebuilds those CSVs and includes the source match method.
