"""Headless Chromium fallback (Playwright) for sites that only reveal Workday via JavaScript."""

from __future__ import annotations

import asyncio
import os

from .detect import career_links
from .patterns import WorkdaySite, extract_sites
from .settings import USER_AGENT, Settings


NETWORK_IDLE_MS = 8000
MAX_URLS = 4


class BrowserUnavailable(Exception):
    pass


class BrowserFallback:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._pw = None
        self._browser = None
        self._lock = asyncio.Lock()
        self._sem = asyncio.Semaphore(max(1, settings.browser_concurrency))
        self._failed: str | None = None

    async def _ensure(self):
        async with self._lock:
            if self._browser is not None:
                return self._browser
            if self._failed:
                raise BrowserUnavailable(self._failed)
            try:
                from playwright.async_api import async_playwright

                self._pw = await async_playwright().start()
                kwargs = {"headless": True}
                exe = os.environ.get("WDS_CHROMIUM_PATH")
                if exe:
                    kwargs["executable_path"] = exe
                self._browser = await self._pw.chromium.launch(**kwargs)
            except Exception as e:
                self._failed = f"browser unavailable: {str(e).splitlines()[0][:200]}"
                raise BrowserUnavailable(self._failed) from e
            return self._browser

    async def detect(self, urls: list[str], domain: str) -> tuple[list[WorkdaySite], str]:
        """Load each URL, wait for network idle, regex the rendered DOM + all request URLs.
        Returns (sites, source_url)."""
        browser = await self._ensure()
        timeout_ms = int(self.settings.timeout * 1000)
        urls = list(dict.fromkeys(urls))[:MAX_URLS]
        async with self._sem:
            ctx = await browser.new_context(user_agent=USER_AGENT, ignore_https_errors=True,
                                            viewport={"width": 1366, "height": 900})
            seen_requests: list[str] = []
            ctx.on("request", lambda r: seen_requests.append(r.url))
            try:
                visited: set[str] = set()
                queue = list(dict.fromkeys(urls))
                followed = 0
                while queue:
                    url = queue.pop(0)
                    if url.rstrip("/") in visited:
                        continue
                    visited.add(url.rstrip("/"))
                    html, final_url = await self._load(ctx, url, timeout_ms)
                    blob = "\n".join([url, final_url, html, *seen_requests])
                    sites = extract_sites(blob)
                    if sites:
                        return sites, final_url or url
                    if followed < 2 and html:  # one extra hop from the rendered DOM, max 2 links
                        for link in career_links(html, final_url or url, domain, limit=2):
                            if link.rstrip("/") not in visited and followed < 2:
                                queue.append(link)
                                followed += 1
                return [], ""
            finally:
                await ctx.close()

    @staticmethod
    async def _load(ctx, url: str, timeout_ms: int) -> tuple[str, str]:
        page = await ctx.new_page()
        try:
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            except Exception:
                pass  # partial load is still useful
            try:  # give JS-rendered careers widgets a moment, but don't wait forever on chatty pages
                await page.wait_for_load_state("networkidle", timeout=NETWORK_IDLE_MS)
            except Exception:
                pass
            parts = []
            for frame in page.frames:
                try:
                    parts.append(frame.url)
                    parts.append(await frame.content())
                except Exception:
                    continue
            return "\n".join(parts), page.url
        except Exception:
            return "", ""
        finally:
            await page.close()

    async def close(self):
        try:
            if self._browser is not None:
                await self._browser.close()
            if self._pw is not None:
                await self._pw.stop()
        except Exception:
            pass
        self._browser = self._pw = None
