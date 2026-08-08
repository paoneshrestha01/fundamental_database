# Setup — one-time, no credit card needed

This runs entirely on **GitHub Actions' free tier** (2,000 free minutes/month for private
repos, unlimited for public repos) and needs no cloud account, billing, or card. The git
repo itself is the storage: each run reads yesterday's `data/chukul_fundamentals.db`,
scrapes fresh data, diffs it, alerts Discord, and commits the updated DB back.

## 1. Push these files to your repo

Put `scrape_and_alert.py`, `requirements.txt`, and `.github/workflows/fundamentals-tracker.yml`
at the root of a repo (e.g. your existing `fundamental_database` repo on GitHub). The `data/`
folder will be created automatically on the first run — you don't need to create it yourself.

## 2. Add your Discord webhook as a repo secret

In your GitHub repo: **Settings → Secrets and variables → Actions → New repository secret**

| Name | Value |
|---|---|
| `DISCORD_WEBHOOK_URL` | your Discord webhook URL |

## 3. Enable Actions write permissions

By default GitHub Actions can only *read* your repo. Since this workflow commits the
updated DB back, you need to allow that:

**Settings → Actions → General → Workflow permissions** → select
**"Read and write permissions"** → Save.

(The workflow file also declares `permissions: contents: write` itself, but this repo-level
setting has to be turned on too, or the push step will fail with a 403.)

## 4. That's it — trigger it

- It runs automatically on the schedule in the workflow file (`cron: "0 11 * * *"` = 16:45
  Nepal time daily — edit this if you want a different time; cron in GitHub Actions is always UTC).
- To test it right now without waiting for the schedule: go to the **Actions** tab → select
  "Chukul Fundamentals Tracker" → **Run workflow**.
- Check the run logs in the Actions tab — the script prints scrape stats and any new
  reports/alerts it detected.

## Notes

- **First run** just seeds the database — it won't send any alerts (nothing to diff
  against yet). From the second run onward, alerts fire for any symbol whose latest
  quarter moved forward.
- **Runtime**: ~670 symbols at 0.4s/request is roughly 5-8 minutes including API overhead —
  comfortably inside the 30-minute timeout set in the workflow and inside the free minutes budget
  even at a daily cadence (≈150-250 min/month).
- **`MIN_ABS_PCT_CHANGE_TO_ALERT`**: uncomment the line in the workflow file to only alert on
  moves above a threshold (e.g. `5.0` for ±5%). Left unset, it alerts on every new report
  regardless of size.
- If a run ever fails partway through the scrape, nothing is lost — the DB in the repo stays
  at its last successfully-committed state, and the next scheduled run just re-scrapes fresh again.
