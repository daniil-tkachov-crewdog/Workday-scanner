"""SQLite persistence: scan results, Workday sites and jobs (with change tracking)."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from .jobs import Posting
from .verify import VerifyResult

SCHEMA = """
CREATE TABLE IF NOT EXISTS domains (
    domain TEXT PRIMARY KEY,
    status TEXT NOT NULL,            -- found | unverified | not_found | error
    method TEXT DEFAULT '',          -- html | browser
    source_url TEXT DEFAULT '',
    error TEXT DEFAULT '',
    checked_at TEXT
);
CREATE TABLE IF NOT EXISTS sites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    domain TEXT NOT NULL,
    tenant TEXT NOT NULL,
    wd TEXT NOT NULL,
    host TEXT NOT NULL,
    site TEXT NOT NULL,
    careers_url TEXT,
    api_url TEXT,
    total INTEGER,
    is_primary INTEGER DEFAULT 0,
    verified INTEGER DEFAULT 0,
    error TEXT DEFAULT '',
    last_pull_at TEXT,
    pull_error TEXT DEFAULT '',
    UNIQUE(domain, tenant, wd, site)
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_id INTEGER NOT NULL REFERENCES sites(id),
    external_path TEXT NOT NULL,
    title TEXT, location TEXT, country TEXT, posted_on TEXT, req_id TEXT,
    time_type TEXT, remote_type TEXT, start_date TEXT,
    description_text TEXT, description_html TEXT, url TEXT,
    first_seen TEXT, last_seen TEXT, closed_at TEXT,
    details_at TEXT, detail_error TEXT DEFAULT '',
    UNIQUE(site_id, external_path)
);
CREATE INDEX IF NOT EXISTS jobs_site ON jobs(site_id);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self):
        with self._lock:
            self.db.close()

    # ---------- scan results ----------
    def statuses(self) -> dict[str, str]:
        with self._lock:
            return {r["domain"]: r["status"] for r in self.db.execute("SELECT domain, status FROM domains")}

    def save_scan(self, domain: str, status: str, method: str = "", source_url: str = "", error: str = "",
                  results: list[VerifyResult] | None = None, primary: int | None = None) -> None:
        results = results or []
        with self._lock, self.db:
            self.db.execute(
                "INSERT INTO domains(domain,status,method,source_url,error,checked_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(domain) DO UPDATE SET status=excluded.status, method=excluded.method, "
                "source_url=excluded.source_url, error=excluded.error, checked_at=excluded.checked_at",
                (domain, status, method, source_url, error, now_iso()),
            )
            keep: list[int] = []
            for i, r in enumerate(results):
                s = r.site
                self.db.execute(
                    "INSERT INTO sites(domain,tenant,wd,host,site,careers_url,api_url,total,is_primary,verified,error) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(domain,tenant,wd,site) DO UPDATE SET "
                    "host=excluded.host, careers_url=excluded.careers_url, api_url=excluded.api_url, "
                    "total=excluded.total, is_primary=excluded.is_primary, verified=excluded.verified, "
                    "error=excluded.error",
                    (domain, s.tenant, s.wd, s.host, s.site, s.careers_url, r.api_url, r.total,
                     int(i == primary), int(r.ok), r.error),
                )
                row = self.db.execute("SELECT id FROM sites WHERE domain=? AND tenant=? AND wd=? AND site=?",
                                      (domain, s.tenant, s.wd, s.site)).fetchone()
                keep.append(row["id"])
            # Sites no longer seen: drop if they never had jobs, otherwise keep them flagged.
            marks = ",".join("?" * len(keep))
            q = "SELECT id FROM sites WHERE domain=?" + (f" AND id NOT IN ({marks})" if keep else "")
            stale = [r["id"] for r in self.db.execute(q, (domain, *keep))]
            for sid in stale:
                if self.db.execute("SELECT 1 FROM jobs WHERE site_id=? LIMIT 1", (sid,)).fetchone():
                    self.db.execute("UPDATE sites SET is_primary=0, verified=0, error='not found on last scan' "
                                    "WHERE id=?", (sid,))
                else:
                    self.db.execute("DELETE FROM sites WHERE id=?", (sid,))

    def scan_rows(self, domains: list[str] | None = None) -> list[dict]:
        """One row per site; domains without sites get one row. Optional filter/order by `domains`."""
        with self._lock:
            ds = {r["domain"]: dict(r) for r in self.db.execute("SELECT * FROM domains")}
            sites: dict[str, list[dict]] = {}
            for r in self.db.execute("SELECT * FROM sites ORDER BY is_primary DESC, total DESC"):
                sites.setdefault(r["domain"], []).append(dict(r))
        order = domains if domains is not None else sorted(ds)
        rows = []
        for d in order:
            info = ds.get(d)
            if info is None:
                continue
            found = {"found": "yes", "unverified": "yes (unverified)"}.get(info["status"], "no")
            base = {"domain": d, "found": found, "status": info["status"],
                    "method": info["method"] or "", "source_url": info["source_url"] or "",
                    "checked_at": info["checked_at"] or ""}
            site_rows = sites.get(d) or []
            if not site_rows:
                rows.append({**base, "site_id": None, "tenant": "", "wd": "", "site": "", "careers_url": "",
                             "api_url": "", "total": None, "primary": "", "error": info["error"] or ""})
            for s in site_rows:
                rows.append({**base, "site_id": s["id"], "tenant": s["tenant"], "wd": s["wd"], "site": s["site"],
                             "careers_url": s["careers_url"], "api_url": s["api_url"], "total": s["total"],
                             "primary": "yes" if s["is_primary"] else "",
                             "error": s["error"] or info["error"] or "",
                             "last_pull_at": s["last_pull_at"] or "", "pull_error": s["pull_error"] or ""})
        return rows

    def primary_site(self, domain: str) -> dict | None:
        with self._lock:
            r = self.db.execute("SELECT * FROM sites WHERE domain=? AND is_primary=1 AND verified=1",
                                (domain,)).fetchone()
            return dict(r) if r else None

    def found_domains(self) -> list[str]:
        with self._lock:
            return [r["domain"] for r in self.db.execute(
                "SELECT DISTINCT domain FROM sites WHERE is_primary=1 AND verified=1 ORDER BY domain")]

    # ---------- jobs ----------
    def upsert_listing(self, site_id: int, postings: list[Posting], complete: bool,
                       refetch_details: bool = False) -> list[str]:
        """Record a listing. Returns external paths that need details fetched.
        Jobs missing from a *complete* listing are marked closed."""
        ts = now_iso()
        with self._lock, self.db:
            for p in postings:
                self.db.execute(
                    "INSERT INTO jobs(site_id,external_path,title,location,posted_on,req_id,first_seen,last_seen) "
                    "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(site_id,external_path) DO UPDATE SET "
                    "title=excluded.title, posted_on=excluded.posted_on, "
                    "req_id=COALESCE(NULLIF(jobs.req_id,''), excluded.req_id), "
                    "location=CASE WHEN jobs.details_at IS NULL THEN excluded.location ELSE jobs.location END, "
                    "last_seen=excluded.last_seen, closed_at=NULL",
                    (site_id, p.external_path, p.title, p.location, p.posted_on, p.req_id, ts, ts),
                )
            if complete:
                paths = {p.external_path for p in postings}
                for r in self.db.execute("SELECT id, external_path FROM jobs WHERE site_id=? AND closed_at IS NULL",
                                         (site_id,)).fetchall():
                    if r["external_path"] not in paths:
                        self.db.execute("UPDATE jobs SET closed_at=? WHERE id=?", (ts, r["id"]))
            q = "SELECT external_path FROM jobs WHERE site_id=? AND closed_at IS NULL"
            if not refetch_details:
                q += " AND details_at IS NULL"
            return [r["external_path"] for r in self.db.execute(q, (site_id,))]

    def save_detail(self, site_id: int, external_path: str, detail: dict | None, error: str = "") -> None:
        with self._lock, self.db:
            if detail is None:
                self.db.execute("UPDATE jobs SET detail_error=? WHERE site_id=? AND external_path=?",
                                (error, site_id, external_path))
                return
            self.db.execute(
                "UPDATE jobs SET title=COALESCE(NULLIF(?,''),title), location=COALESCE(NULLIF(?,''),location), "
                "country=?, req_id=COALESCE(NULLIF(?,''),req_id), time_type=?, remote_type=?, start_date=?, "
                "description_text=?, description_html=?, url=?, details_at=?, detail_error='' "
                "WHERE site_id=? AND external_path=?",
                (detail["title"], detail["location"], detail["country"], detail["req_id"], detail["time_type"],
                 detail["remote_type"], detail["start_date"], detail["description_text"],
                 detail["description_html"], detail["url"], now_iso(), site_id, external_path),
            )

    def set_pull_result(self, site_id: int, error: str = "") -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE sites SET last_pull_at=?, pull_error=? WHERE id=?", (now_iso(), error, site_id))

    def job_rows(self, include_closed: bool = False, domains: list[str] | None = None) -> list[dict]:
        q = ("SELECT j.*, s.domain, s.tenant, s.site, s.careers_url FROM jobs j JOIN sites s ON s.id=j.site_id")
        cond, args = [], []
        if not include_closed:
            cond.append("j.closed_at IS NULL")
        if domains:
            cond.append(f"s.domain IN ({','.join('?' * len(domains))})")
            args += domains
        if cond:
            q += " WHERE " + " AND ".join(cond)
        q += " ORDER BY s.domain, j.title"
        with self._lock:
            rows = [dict(r) for r in self.db.execute(q, args)]
        for r in rows:
            r["status"] = "closed" if r["closed_at"] else "open"
            if not r.get("url"):
                r["url"] = (r["careers_url"] or "").rstrip("/") + r["external_path"]
        return rows

    def job_counts(self) -> dict[str, int]:
        with self._lock:
            return {r["domain"]: r["n"] for r in self.db.execute(
                "SELECT s.domain, COUNT(*) n FROM jobs j JOIN sites s ON s.id=j.site_id "
                "WHERE j.closed_at IS NULL GROUP BY s.domain")}
