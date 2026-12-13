"""Orchestration of scans and job pulls: concurrency, pause/stop, progress callbacks."""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timedelta
from dataclasses import dataclass, field
from typing import Callable

from .browser import BrowserFallback, BrowserUnavailable
from .detect import candidate_urls, detect_html
from .http import BOT_CHALLENGE, RateLimiter, make_client, workday_client
from .jobs import fetch_details, list_postings
from .settings import Settings
from .store import Store
from .verify import choose_primary, verify_site

DONE_STATUSES = ("found", "not_found")
RETRY_STATUSES = ("error", "unverified")


class Stopped(Exception):
    pass


class Control:
    """Thread-safe pause/stop flags shared between the GUI thread and the async worker."""

    def __init__(self):
        self._paused = threading.Event()
        self._stopped = threading.Event()

    def pause(self):
        self._paused.set()

    def resume(self):
        self._paused.clear()

    def stop(self):
        self._stopped.set()
        self._paused.clear()

    @property
    def paused(self) -> bool:
        return self._paused.is_set()

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()

    async def checkpoint(self) -> None:
        while self._paused.is_set() and not self._stopped.is_set():
            await asyncio.sleep(0.2)
        if self._stopped.is_set():
            raise Stopped()


def _noop(*_a, **_k):
    return None


@dataclass
class Callbacks:
    progress: Callable[[int, int], None] = _noop      # (done, total)
    domain_done: Callable[[str], None] = _noop        # a domain's scan/pull result was saved
    log: Callable[[str], None] = _noop


@dataclass
class Engine:
    store: Store
    settings: Settings = field(default_factory=Settings)
    control: Control = field(default_factory=Control)
    cb: Callbacks = field(default_factory=Callbacks)
    web: object | None = None  # built-in browser client (GUI); when set, all traffic goes through it

    def _site_client(self):
        return self.web if self.web is not None else make_client(self.settings)

    def _wd_client(self):
        return self.web if self.web is not None else workday_client(self.settings)

    def _limiter(self) -> RateLimiter:
        def on_pause(key: str, seconds: float):
            until = (datetime.now() + timedelta(seconds=seconds)).strftime("%H:%M")
            self.cb.log(f"Workday ({key.split(':')[-1]}) asked to slow down. Pausing requests to it until "
                        f"{until}, then continuing at half speed. You can leave the app running.")
        return RateLimiter(self.settings.rate_per_host, self.settings.workday_rate,
                           pause_s=self.settings.pause_on_check_s, max_pauses=self.settings.max_pauses,
                           on_pause=on_pause, should_stop=lambda: self.control.stopped)

    # ---------------- scanning ----------------
    async def scan(self, domains: list[str], recheck: bool = False) -> None:
        statuses = self.store.statuses()
        todo = [d for d in domains if recheck or statuses.get(d) not in DONE_STATUSES]
        skipped = len(domains) - len(todo)
        if skipped:
            self.cb.log(f"Skipping {skipped} already-checked domain(s) (tick Re-check to scan them again).")
        done = skipped
        total = len(domains)
        self.cb.progress(done, total)
        if not todo:
            return
        limiter = self._limiter()
        browser = BrowserFallback(self.settings) if self.settings.browser_fallback and self.web is None else None
        sem = asyncio.Semaphore(max(1, self.settings.concurrency))
        async with self._site_client() as client, self._wd_client() as wd_client:
            self._wd = wd_client

            async def worker(domain: str):
                nonlocal done
                async with sem:
                    if self.control.stopped:
                        return
                    try:
                        await self.control.checkpoint()
                        await self._scan_one(client, limiter, browser, domain)
                    except Stopped:
                        return
                    except Exception as e:  # last-resort guard: never crash on one domain
                        self.store.save_scan(domain, "error", error=f"unexpected: {type(e).__name__}: {e}"[:300])
                    done += 1
                    self.cb.progress(done, total)
                    self.cb.domain_done(domain)

            try:
                await asyncio.gather(*(worker(d) for d in todo))
            finally:
                if browser:
                    await browser.close()
        if self.control.stopped:
            self.cb.log("Stopped.")

    async def _scan_one(self, client, limiter, browser, domain: str) -> None:
        self.cb.log(f"{domain}: checking careers pages" + (" in the browser…" if self.web is not None else "…"))
        res = await detect_html(client, limiter, domain, self.control.checkpoint)
        sites, source, error = res.sites, res.source_url, res.error
        method = "browser" if self.web is not None else "html"
        if not sites and browser is not None and error != "DNS lookup failed":
            await self.control.checkpoint()
            urls = list(dict.fromkeys(res.reachable)) if res.reachable \
                else candidate_urls(domain)[:3] + [f"https://{domain}/"]
            self.cb.log(f"{domain}: nothing in plain HTML, trying headless browser…")
            try:
                sites, source = await browser.detect(urls, domain)
                method = "browser"
            except BrowserUnavailable as e:
                error = (error + "; " if error else "") + str(e)
            except Exception as e:
                error = (error + "; " if error else "") + f"browser error: {str(e)[:150]}"
        if not sites:
            status = "error" if error and not res.any_ok else "not_found"
            self.store.save_scan(domain, status, method if sites else "", error=error)
            self.cb.log(f"{domain}: no Workday site found" + (f" ({error})" if error else ""))
            return
        await self.control.checkpoint()
        results = []
        for s in sites:  # one at a time: keeps Workday traffic low and regular
            results.append(await verify_site(self._wd, limiter, s, retries=2))
        primary = choose_primary(results)
        if primary is None:
            if any(r.error == BOT_CHALLENGE for r in results):
                self.store.save_scan(domain, "unverified", method, source, BOT_CHALLENGE, results, None)
                self.cb.log(f"{domain}: Workday link found, but Workday's security check blocked verification")
                return
            errs = "; ".join(f"{r.site.tenant}/{r.site.site}: {r.error}" for r in results)
            self.store.save_scan(domain, "error", method, source,
                                 f"Workday link found but API verification failed ({errs})"[:500], results, None)
            self.cb.log(f"{domain}: Workday link found but verification failed")
            return
        self.store.save_scan(domain, "found", method, source, "", results, primary)
        p = results[primary]
        self.cb.log(f"{domain}: Workday {p.site.tenant}.{p.site.wd} / {p.site.site} — {p.total} jobs ({method})")

    def failed_domains(self) -> list[str]:
        return [d for d, s in self.store.statuses().items() if s in RETRY_STATUSES]

    # ---------------- job pulling ----------------
    async def pull_jobs(self, domains: list[str], refetch_details: bool = False) -> None:
        targets = []
        for d in domains:
            site = self.store.primary_site(d)
            if site:
                targets.append((d, site))
        missing = len(domains) - len(targets)
        if missing:
            self.cb.log(f"{missing} domain(s) have no verified Workday site; skipped.")
        if not targets:
            self.cb.progress(1, 1)
            return
        work: dict[str, list[int]] = {d: [0, 1] for d, _ in targets}  # domain -> [done, total] units

        def report():
            self.cb.progress(sum(v[0] for v in work.values()), sum(v[1] for v in work.values()))

        report()
        limiter = self._limiter()
        sem = asyncio.Semaphore(max(1, self.settings.concurrency))
        async with self._wd_client() as client:

            async def worker(domain: str, site: dict):
                async with sem:
                    try:
                        await self._pull_one(client, limiter, domain, site, work[domain], report, refetch_details)
                    except Stopped:
                        return
                    except Exception as e:
                        self.store.set_pull_result(site["id"], f"unexpected: {type(e).__name__}: {e}"[:300])
                        self.cb.log(f"{domain}: pull failed: {e}")
                    work[domain][0] = work[domain][1]
                    report()
                    self.cb.domain_done(domain)

            await asyncio.gather(*(worker(d, s) for d, s in targets))
        if self.control.stopped:
            self.cb.log("Stopped.")

    async def _pull_one(self, client, limiter, domain, site, w, report, refetch_details):
        retries = self.settings.max_retries
        self.cb.log(f"{domain}: listing jobs on {site['tenant']}/{site['site']}…")

        def on_page(n, total):
            w[1] = max(total, n) // 20 + 1 + max(total, n)
            w[0] = n // 20
            report()

        listing = await list_postings(client, limiter, site["api_url"], retries, self.control.checkpoint, on_page)
        paths = self.store.upsert_listing(site["id"], listing.postings, listing.complete, refetch_details)
        pages = len(listing.postings) // 20 + 1
        w[0], w[1] = pages, pages + len(paths)
        report()
        if listing.error:
            self.cb.log(f"{domain}: listing incomplete ({listing.error}); closed jobs not updated.")
        self.cb.log(f"{domain}: {len(listing.postings)} open jobs, fetching details for {len(paths)}…")
        errors = 0
        first_err = ""

        def on_done(path, detail, err):
            nonlocal errors, first_err
            self.store.save_detail(site["id"], path, detail, err)
            if detail is None:
                errors += 1
                first_err = first_err or err
            w[0] += 1
            report()

        await fetch_details(client, limiter, site["api_url"], site["careers_url"], paths, retries,
                            self.control.checkpoint, on_done)
        msg = listing.error or (f"{errors} detail request(s) failed, will retry on next pull: {first_err}"
                                if errors else "")
        self.store.set_pull_result(site["id"], msg)
        self.cb.log(f"{domain}: done ({len(listing.postings)} jobs" + (f", {msg}" if msg else "") + ")")
