# Workday Scanner

Desktop app (Windows) that takes a list of company domains, finds which companies run their careers site on **Workday**, and pulls their job listings. Script only: no AI, no login.

## Built-in browser

The app has a real browser built in (tab **3. Browser**, Chromium via Qt WebEngine). In the app, **all traffic goes through it**:

- company careers pages are opened in *Site* tabs; the scanner reads the rendered page and every URL it requested;
- Workday API calls are made with `fetch()` from a tab that has that Workday site open, so they carry the browser's normal cookies and identity;
- double-clicking a company or job opens it in a *View* tab.

You can watch it work and browse normally (address bar, back/forward/reload). Cookies persist between runs (`%APPDATA%\WorkdayScanner\browser`). If Workday shows its security check, the app switches to that tab and waits (up to 15 min) for you to complete it, then continues. The CLI has no window, so it still uses plain HTTP plus headless Chromium.

## What it does

1. **Scan domains** (tab 1). Paste domains/URLs or import a CSV/TXT. For each domain, the scanner:
   - fetches `/careers`, `/jobs`, `/careers/jobs`, `careers.{domain}`, `jobs.{domain}`, then the homepage, following career/job links (max 2 hops);
   - searches the final URL, the redirect chain and the HTML for `https://{tenant}.{wdN}.myworkdayjobs.com/[locale/]{site}` (also `myworkdaysite.com` forms);
   - in the app every page is rendered in the built-in browser (rendered DOM + every network request); the CLI fetches plain HTML and retries in headless Chromium;
   - verifies each site via `POST /wday/cxs/{tenant}/{site}/jobs`. It is valid if the response is 200 and has `total`. The site with the most jobs is marked **primary**.
2. **Jobs** (tab 2). Tick companies and click *Pull jobs*. The app lists every job on the primary site and saves what the listing shows: title, location, posted date, req ID and link. It does not open each job (double-click a job to see the full posting). Re-pulls track changes: new jobs are added, missing jobs are marked **closed**.

Results are stored in SQLite (`%APPDATA%\WorkdayScanner\workday_scanner.sqlite3`). Re-runs skip domains already checked unless **Re-check** is ticked. Both tables export to CSV (UTF-8, opens in Excel).

## Install (Windows)

Download `WorkdayScanner-Setup-x.y.z.exe` from the repo's **Actions** run (artifact) or **Releases** (when tagged `v*`) and run it. No admin rights are needed. The built-in browser is bundled.

## Run from source

```bash
pip install -r requirements-dev.txt
python -m playwright install chromium --only-shell   # CLI only
python -m workday_scanner            # GUI
python -m workday_scanner.cli scan samples/domains.txt
python -m workday_scanner.cli pull --all
python -m workday_scanner.cli export companies.csv --jobs jobs.csv
python -m pytest -q
```

## Settings

- **Concurrency**: domains, or companies when pulling, processed at once. Default 5.
- **Requests/sec per company website**: default 2.
- **Requests/sec per Workday data centre**: default 0.25. Workday limits per data centre (all tenants on `wd5` share one budget).
- **Timeout**: 15 s per request.
- **Browser fallback** (CLI only): headless Chromium when plain HTML finds nothing.

## Notes and limits

- Workday's listing API reports at most 2000 jobs and wraps around past offset 2000. For larger sites the listing is split by facets (job category, location, …) and merged, so all jobs are pulled.
- Some companies (e.g. Walmart, HP) put a custom careers front-end in front of Workday and link to Workday only from individual job pages. These are reported as "not found".
- **Workday security check.** Workday sits behind Cloudflare, which shows a "security check" to clients that send many requests quickly (seen at ~1 request/s). The app therefore talks to Workday slowly by default: **1 request every 4 s per data centre** (Settings → *Requests/sec per Workday data centre*). Scans stay quick (one request per company); job pulls take ~2 min per 500 jobs (20 jobs per request) and run unattended. If a check still appears, the app stops contacting that data centre for 15 minutes, then continues where it left off at half speed (up to 3 times per run). It never tries to get around the check. *Settings → Test Workday connection* (or `python -m workday_scanner.cli diagnose`) shows whether your network is currently being challenged.
- Building the Windows installer needs Windows. The GitHub Actions workflow `.github/workflows/build-windows.yml` runs the tests, PyInstaller and Inno Setup on every push.
