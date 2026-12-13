"""HTTP client factory, per-host rate limiting and retry with backoff."""

from __future__ import annotations

import asyncio
import random
import re
import time
from typing import Callable
from urllib.parse import urlsplit

import httpx

from .settings import USER_AGENT, WORKDAY_USER_AGENT, Settings

BROWSER_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


WORKDAY_HEADERS = {
    "User-Agent": WORKDAY_USER_AGENT,
    "Accept": "application/json",
    "Accept-Language": "en-US",
}


def workday_client(settings: Settings) -> httpx.AsyncClient:
    """Client for Workday's CXS API: honest identity, JSON only, no browser pretence."""
    return httpx.AsyncClient(
        headers=WORKDAY_HEADERS,
        follow_redirects=True,
        timeout=httpx.Timeout(settings.timeout),
        limits=httpx.Limits(max_connections=10, max_keepalive_connections=10),
    )


def make_client(settings: Settings) -> httpx.AsyncClient:
    """Client for company careers pages."""
    return httpx.AsyncClient(
        headers=BROWSER_HEADERS,
        follow_redirects=True,
        timeout=httpx.Timeout(settings.timeout),
        max_redirects=10,
        limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
    )


class HttpError(Exception):
    pass


BOT_CHALLENGE = ("Workday security check kept appearing after pausing; stopped contacting it for this run. "
                 "Use Retry failed / Pull again later.")


def is_bot_challenge(resp: httpx.Response) -> bool:
    return resp.status_code in (403, 429, 503) and resp.headers.get("cf-mitigated", "").lower() == "challenge"


_WD_HOST = re.compile(r"(?:^|\.)(wd\d+)\.(?:myworkdayjobs|myworkdaysite)\.com$")


def limiter_key(url: str) -> str:
    """Workday throttles per data centre (all tenants on wd5 share one budget), so Workday hosts
    are keyed by wdN; every other host is keyed by its hostname."""
    host = (urlsplit(url).hostname or "").lower()
    m = _WD_HOST.search(host)
    return f"workday:{m.group(1)}" if m else host


class RateLimiter:
    """Spaces requests to the same key (host, or Workday data centre) at least 1/rate seconds apart.

    If Workday shows its security check, that data centre is paused for `pause_s` seconds, then
    resumes at half the previous speed. After `max_pauses` pauses it is left alone for the run."""

    def __init__(self, rate_per_host: float, workday_rate: float | None = None, *,
                 pause_s: float = 900.0, max_pauses: int = 3,
                 on_pause: Callable[[str, float], None] | None = None,
                 should_stop: Callable[[], bool] | None = None):
        self.interval = 1.0 / rate_per_host if rate_per_host > 0 else 0.0
        wr = rate_per_host if workday_rate is None else workday_rate
        self.workday_interval = 1.0 / wr if wr > 0 else 0.0
        self.pause_s = pause_s
        self.max_pauses = max_pauses
        self.on_pause = on_pause or (lambda key, seconds: None)
        self.should_stop = should_stop or (lambda: False)
        self._next: dict[str, float] = {}
        self._pause_until: dict[str, float] = {}
        self._pauses: dict[str, int] = {}
        self._slowdown: dict[str, float] = {}
        self._blocked: dict[str, str] = {}
        self._lock = asyncio.Lock()

    def block(self, url: str, reason: str) -> None:
        """Stop all further requests to this key for the rest of the run."""
        self._blocked[limiter_key(url)] = reason

    def blocked_reason(self, url: str) -> str | None:
        return self._blocked.get(limiter_key(url))

    async def wait(self, url: str) -> None:
        key = limiter_key(url)
        if key in self._blocked:
            raise HttpError(self._blocked[key])
        if key.startswith("workday:"):
            # small jitter so requests don't arrive on a perfectly regular beat
            step = self.workday_interval * (1 + random.random() * 0.3) if self.workday_interval else 0.0
            step *= self._slowdown.get(key, 1.0)
        else:
            step = self.interval
        async with self._lock:
            now = time.monotonic()
            slot = max(now, self._next.get(key, 0.0), self._pause_until.get(key, 0.0))
            self._next[key] = slot + step
        # Sleep in short steps so Stop works and a pause that starts meanwhile is respected.
        while True:
            if self.should_stop():
                raise HttpError("stopped")
            if key in self._blocked:
                raise HttpError(self._blocked[key])
            target = max(slot, self._pause_until.get(key, 0.0))
            now = time.monotonic()
            if now >= target:
                return
            await asyncio.sleep(min(1.0, target - now))

    def challenged(self, url: str) -> bool:
        """Record a security check. True = pause and retry later; False = give up on this key."""
        key = limiter_key(url)
        now = time.monotonic()
        if now < self._pause_until.get(key, 0.0):
            return True  # already pausing (other requests in flight hit it too)
        n = self._pauses.get(key, 0) + 1
        if n > self.max_pauses:
            self.block(url, BOT_CHALLENGE)
            return False
        self._pauses[key] = n
        self._pause_until[key] = now + self.pause_s
        self._slowdown[key] = self._slowdown.get(key, 1.0) * 2
        self.on_pause(key, self.pause_s)
        return True

    def penalize(self, url: str, seconds: float) -> None:
        key = limiter_key(url)
        until = time.monotonic() + seconds
        self._next[key] = max(self._next.get(key, 0.0), until)


async def request(
    client: httpx.AsyncClient,
    limiter: RateLimiter,
    method: str,
    url: str,
    *,
    retries: int = 0,
    **kwargs,
) -> httpx.Response:
    """Rate-limited request. Retries 429/5xx and transport errors with exponential backoff."""
    attempt = 0
    while True:
        await limiter.wait(url)
        try:
            resp = await client.request(method, url, **kwargs)
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as e:
            if attempt >= retries:
                raise HttpError(describe_exception(e)) from e
        else:
            if is_bot_challenge(resp):
                # Back off from this data centre: pause (no requests at all), then retry more slowly.
                if limiter.challenged(url):
                    continue
                raise HttpError(BOT_CHALLENGE)
            if resp.status_code != 429 and resp.status_code < 500 or attempt >= retries:
                return resp
            if resp.status_code == 429:
                # Throttled: cool the whole key down (every request to this data centre waits).
                retry_after = resp.headers.get("Retry-After", "")
                cool = int(retry_after) if retry_after.isdigit() else min(300, 20 * 2 ** attempt)
                limiter.penalize(url, cool)
                attempt += 1
                continue  # limiter.wait() sleeps out the cool-down
        attempt += 1
        await asyncio.sleep(min(30.0, (2 ** attempt) * 0.5 + random.random() * 0.5))


def describe_exception(e: BaseException) -> str:
    if isinstance(e, httpx.TimeoutException):
        return "timeout"
    if isinstance(e, httpx.ConnectError):
        msg = str(e).lower()
        if "name" in msg and ("resolve" in msg or "known" in msg) or "getaddrinfo" in msg:
            return "DNS lookup failed"
        if "ssl" in msg or "certificate" in msg:
            return "TLS/SSL error"
        return "connection failed"
    if isinstance(e, httpx.TooManyRedirects):
        return "too many redirects"
    text = str(e).strip() or type(e).__name__
    return text[:200]
