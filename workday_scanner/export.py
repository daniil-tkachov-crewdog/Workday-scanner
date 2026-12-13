"""CSV exports (UTF-8 with BOM so Excel opens them correctly)."""

from __future__ import annotations

import csv
from pathlib import Path

COMPANY_COLUMNS = [
    ("domain", "domain"), ("found", "found"), ("tenant", "tenant"), ("wd", "wdN"), ("site", "site"),
    ("primary", "primary"), ("careers_url", "careers_url"), ("api_url", "api_url"), ("total", "job_count"),
    ("method", "method"), ("source_url", "found_on"), ("error", "error"), ("checked_at", "checked_at"),
]
JOB_COLUMNS = [
    ("domain", "domain"), ("tenant", "tenant"), ("site", "site"), ("title", "title"), ("location", "location"),
    ("country", "country"), ("posted_on", "posted_on"), ("start_date", "start_date"), ("req_id", "req_id"),
    ("time_type", "time_type"), ("remote_type", "remote_type"), ("url", "url"), ("status", "status"),
    ("first_seen", "first_seen"), ("last_seen", "last_seen"), ("closed_at", "closed_at"),
    ("description_text", "description"),
]


def write_csv(path: str | Path, rows: list[dict], columns: list[tuple[str, str]]) -> int:
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow([h for _, h in columns])
        for r in rows:
            w.writerow(["" if r.get(k) is None else r.get(k) for k, _ in columns])
    return len(rows)


def export_companies(path, rows):
    return write_csv(path, rows, COMPANY_COLUMNS)


def export_jobs(path, rows):
    return write_csv(path, rows, JOB_COLUMNS)
