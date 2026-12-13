"""Plain-HTTP detection: careers candidates, homepage link-follow, regex on URLs and HTML."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable
from urllib.parse import urljoin, urlsplit

import httpx

from .htmlutil import extract_links
from .http import RateLimiter, describe_exception
from .patterns import WorkdaySite, extract_sites

MAX_BODY = 4_000_000
MAX_LINKS_PER_HOP = 6
_CAREER_WORDS = re.compile(r"career|jobs?\b|job[-_ ]?(search|openings|opportunities)|vacanc|join[-_ ]?(us|our)|work[-_ ]?with[-_ ]?us|stellen|karriere|carri|empleo|emploi", re.I)
_SKIP_EXT = re.compile(r"\.(pdf|jpe?g|png|gif|svg|webp|zip|docx?|xlsx?|mp4|mp3|css|js|ico)(\?|#|$)", re.I)
_SKIP_HOSTS = ("linkedin.com", "facebook.com", "twitter.com", "x.com", "instagram.com", "youtube.com",
               "glassdoor.", "indeed.com", "tiktok.com", "google.com", "apple.com/app")

Checkpoint = Callable[[], Awaitable[None]]


@dataclass
class Page:
    url: str
    final_url: str = ""
    history: list[str] = field(default_factory=list)
    status: int = 0
    text: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and 200 <= self.status < 400


@dataclass
class DetectResult:
    sites: list[WorkdaySite] = field(default_factory=list)
    source_url: str = ""
    error: str = ""
    reachable: list[str] = field(default_factory=list)  # final URLs that loaded, for the browser fallback
    any_ok: bool = False


def candidate_urls(domain: str) -> list[str]:
    return [
        f"https://{domain}/careers",
        f"https://{domain}/jobs",
        f"https://{domain}/careers/jobs",
        f"https://careers.{domain}",
        f"https://jobs.{domain}",
    ]


async def fetch_page(client: httpx.AsyncClient, limiter: RateLimiter, url: str) -> Page:
    if getattr(client, "is_browser", False):  # built-in browser: rendered DOM + every requested URL
        await limiter.wait(url)
        return await client.load_page(url)
    page = Page(url=url)
    try:
        await limiter.wait(url)
        async with client.stream("GET", url) as resp:
            page.status = resp.status_code
            page.final_url = str(resp.url)
            for r in resp.history:
                page.history.append(str(r.url))
                loc = r.headers.get("location")
                if loc:
                    page.history.append(urljoin(str(r.url), loc))
            ctype = resp.headers.get("content-type", "").lower()
            if not ctype or "html" in ctype or "text" in ctype or "json" in ctype or "javascript" in ctype:
                chunks, size = [], 0
                async for chunk in resp.aiter_bytes():
                    chunks.append(chunk)
                    size += len(chunk)
                    if size >= MAX_BODY:
                        break
                raw = b"".join(chunks)
                page.text = raw.decode(resp.encoding or "utf-8", errors="replace")
    except Exception as e:  # never let one bad page break the scan
        page.error = describe_exception(e)
    return page


def sites_in_page(page: Page) -> list[WorkdaySite]:
    blob = "\n".join([page.url, page.final_url, *page.history, page.text])
    return extract_sites(blob)


def _same_org(host: str, domain: str) -> bool:
    host = host.lower()
    base = domain.split(".")[0]
    return host == domain or host.endswith("." + domain) or (len(base) > 3 and base in host)


def career_links(html: str, base_url: str, domain: str, limit: int = MAX_LINKS_PER_HOP) -> list[str]:
    """Links whose text or href mentions careers/jobs, best first."""
    scored: dict[str, int] = {}
    for href, text in extract_links(html):
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        url = urljoin(base_url, href).split("#")[0]
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or _SKIP_EXT.search(parts.path):
            continue
        host = (parts.hostname or "").lower()
        if any(s in host + parts.path for s in _SKIP_HOSTS):
            continue
        score = 0
        if _CAREER_WORDS.search(text or ""):
            score += 2
        if _CAREER_WORDS.search(href):
            score += 2
        if not score:
            continue
        if _same_org(host, domain):
            score += 1
        if url.rstrip("/") == base_url.rstrip("/"):
            continue
        scored[url] = max(score, scored.get(url, 0))
    ranked = sorted(scored, key=lambda u: (-scored[u], len(u)))
    return ranked[:limit]


async def _noop() -> None:
    return None


async def detect_html(
    client: httpx.AsyncClient,
    limiter: RateLimiter,
    domain: str,
    checkpoint: Checkpoint = _noop,
    max_hops: int = 2,
) -> DetectResult:
    res = DetectResult()
    visited: set[str] = set()
    errors: list[str] = []
    ok_pages: list[Page] = []

    async def visit(url: str) -> Page | None:
        key = url.rstrip("/")
        if key in visited:
            return None
        visited.add(key)
        await checkpoint()
        page = await fetch_page(client, limiter, url)
        if page.final_url:
            visited.add(page.final_url.rstrip("/"))
        if page.error:
            errors.append(f"{url}: {page.error}")
        sites = sites_in_page(page)
        if sites and not res.sites:
            res.sites = sites
            res.source_url = page.final_url or url
        if page.ok:
            res.any_ok = True
            res.reachable.append(page.final_url or url)
            ok_pages.append(page)
        return page

    for url in candidate_urls(domain):
        await visit(url)
        if res.sites:
            return res

    home = await visit(f"https://{domain}/")
    if home is not None and not home.ok and home.error:
        home = await visit(f"http://{domain}/")
    if res.sites:
        return res

    # Follow career/job links from the homepage (and any careers page that loaded) up to max_hops.
    frontier = [p for p in ok_pages if p.text]
    if home is not None and home.ok and home in frontier:
        frontier.remove(home)
        frontier.insert(0, home)
    for _ in range(max_hops):
        links: list[str] = []
        for p in frontier:
            for link in career_links(p.text, p.final_url or p.url, domain):
                if link.rstrip("/") not in visited and link not in links:
                    links.append(link)
        next_frontier = []
        for link in links[:MAX_LINKS_PER_HOP]:
            page = await visit(link)
            if res.sites:
                return res
            if page is not None and page.ok and page.text:
                next_frontier.append(page)
        if not next_frontier:
            break
        frontier = next_frontier

    if not res.any_ok:
        res.error = errors[-1].split(": ", 1)[-1] if errors else "no page could be loaded"
    return res
