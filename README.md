# Workday Scanner

Desktop app (Windows) that takes a list of company domains, finds which companies run their careers site on **Workday**, and pulls their job listings with full details. Script only: no AI, no login.

## What it does

1. **Scan domains** (tab 1). Paste domains/URLs or import a CSV/TXT. For each domain, the scanner:
   - fetches `/careers`, `/jobs`, `/careers/jobs`, `careers.{domain}`, `jobs.{domain}`, then the homepage, following career/job links (max 2 hops);
   - searches the final URL, the redirect chain and the HTML for `https://{tenant}.{wdN}.myworkdayjobs.com/[locale/]{site}` (also `myworkdaysite.com` forms);
   - if nothing is found, retries in headless Chromium (rendered DOM + every network request);
   - verifies each site via `POST /wday/cxs/{tenant}/{site}/jobs`. It is valid if the response is 200 and has `total`. The site with the most jobs is marked **primary**.
2. **Jobs** (tab 2). Tick companies and click *Pull jobs*. The app lists every job on the primary site, then fetches each job's details (description, location(s), time type, remote type, posted date, req ID). Re-pulls track changes: new jobs are added, missing jobs are marked **closed**, and details are fetched only for new jobs.

Results are stored in SQLite (`%APPDATA%\WorkdayScanner\workday_scanner.sqlite3`). Re-runs skip domains already checked unless **Re-check** is ticked. Both tables export to CSV (UTF-8, opens in Excel).

## Install (Windows)

Download `WorkdayScanner-Setup-x.y.z.exe` from the repo's **Actions** run (artifact) or **Releases** (when tagged `v*`) and run it. No admin rights are needed. Chromium is bundled.

## Run from source

```bash
pip install -r requirements-dev.txt
python -m playwright install chromium --only-shell
python -m workday_scanner            # GUI
python -m workday_scanner.cli scan samples/domains.txt
python -m workday_scanner.cli pull --all
python -m workday_scanner.cli export companies.csv --jobs jobs.csv
python -m pytest -q
```

## Settings

- **Concurrency**: domains, or companies when pulling, processed at once. Default 5.
- **Requests/sec per host**: default 2. Workday throttles **per data centre** (all tenants on `wd5` share one budget), so the limiter keys Workday hosts by `wdN`. After an HTTP 429, that data centre cools down (20 s, 40 s, … up to 5 min) before retrying.
- **Timeout**: 15 s per request.
- **Browser fallback**: on/off.

## Notes and limits

- Workday's listing API reports at most 2000 jobs and wraps around past offset 2000. For larger sites the listing is split by facets (job category, location, …) and merged, so all jobs are pulled.
- Some companies (e.g. Walmart, HP) put a custom careers front-end in front of Workday and link to Workday only from individual job pages. These are reported as "not found".
- **Workday security check.** Workday sits behind Cloudflare, which shows a "security check" to clients that send many requests quickly (seen after ~20 requests in ~20 s from one IP). The app identifies itself honestly, paces Workday requests per data centre (Settings → *Requests/sec per Workday data centre*), and never tries to get around the check. If it happens: domains show **yes (unverified)** with the Workday site still filled in, unfetched job details are retried on the next pull, and *Retry failed* re-checks them. *Settings → Test Workday connection* (or `python -m workday_scanner.cli diagnose`) tells you if your network is currently being challenged.
- Building the Windows installer needs Windows. The GitHub Actions workflow `.github/workflows/build-windows.yml` runs the tests, PyInstaller and Inno Setup on every push.
