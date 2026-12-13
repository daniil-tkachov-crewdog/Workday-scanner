"""Headless command line, mainly for scripted runs and manual checks.

    python -m workday_scanner.cli scan samples/domains.txt [--recheck] [--no-browser]
    python -m workday_scanner.cli pull [--all | domain ...] [--refetch-details]
    python -m workday_scanner.cli export companies.csv [--jobs jobs.csv]
    python -m workday_scanner.cli diagnose
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from . import export
from .domains import load_file, parse_text
from .engine import Callbacks, Engine
from .settings import Settings, default_db_path
from .store import Store


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="workday_scanner.cli")
    ap.add_argument("--db", default=str(default_db_path()))
    ap.add_argument("-c", "--concurrency", type=int, default=5)
    ap.add_argument("--rate", type=float, default=2.0, help="requests/sec per company website")
    ap.add_argument("--workday-rate", type=float, default=0.25, help="requests/sec per Workday data centre")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("input", help="TXT/CSV file, or '-' for stdin")
    s.add_argument("--recheck", action="store_true")
    s.add_argument("--no-browser", action="store_true")
    p = sub.add_parser("pull")
    p.add_argument("domains", nargs="*")
    p.add_argument("--all", action="store_true")
    p.add_argument("--refetch-details", action="store_true")
    sub.add_parser("diagnose", help="test access to Workday's jobs API")
    e = sub.add_parser("export")
    e.add_argument("companies_csv")
    e.add_argument("--jobs")
    e.add_argument("--include-closed", action="store_true")
    a = ap.parse_args(argv)

    if a.cmd == "diagnose":
        from .diagnose import main as diag
        return diag()
    store = Store(a.db)
    settings = Settings(concurrency=a.concurrency, rate_per_host=a.rate, workday_rate=a.workday_rate)
    cb = Callbacks(log=lambda m: print(m, flush=True))
    if a.cmd == "scan":
        settings.browser_fallback = not a.no_browser
        domains = parse_text(sys.stdin.read()) if a.input == "-" else load_file(a.input)
        asyncio.run(Engine(store, settings, cb=cb).scan(domains, a.recheck))
        for r in store.scan_rows(domains):
            print(f"{r['domain']:<28} {r['found']:<4} {r['tenant']:<16} {r['wd']:<5} {r['site']:<28} "
                  f"{'' if r['total'] is None else r['total']:<6} {r['primary']:<4} {r['method']:<8} {r['error'][:60]}")
    elif a.cmd == "pull":
        domains = store.found_domains() if a.all else a.domains
        asyncio.run(Engine(store, settings, cb=cb).pull_jobs(domains, a.refetch_details))
    elif a.cmd == "export":
        n = export.export_companies(a.companies_csv, store.scan_rows())
        print(f"{n} company rows -> {a.companies_csv}")
        if a.jobs:
            n = export.export_jobs(a.jobs, store.job_rows(a.include_closed))
            print(f"{n} job rows -> {a.jobs}")
    store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
