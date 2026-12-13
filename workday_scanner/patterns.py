"""Workday URL detection and URL builders."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import unquote

# Spec regex (tenant, data centre, host type, site) with an optional locale segment.
# The trailing lookahead stops matches like "favicon.ico" or a partial site name.
WORKDAY_RE = re.compile(
    r"(?i:https?)://([A-Za-z0-9-]+)\.((?i:wd)\d+)\.((?i:myworkdayjobs|myworkdaysite))\.(?i:com)/"
    r"(?:[a-z]{2}-[A-Za-z]{2}/)?([A-Za-z0-9_-]+)(?![A-Za-z0-9_.-])"
)
# Alternate form: https://wd3.myworkdaysite.com/[en-US/]recruiting/{tenant}/{site}
WORKDAYSITE_RE = re.compile(
    r"(?i:https?)://((?i:wd)\d+)\.(?i:myworkdaysite\.com)/(?:[a-z]{2}-[A-Za-z]{2}/)?recruiting/"
    r"([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)(?![A-Za-z0-9_.-])"
)

_BLOCKED_SITES = {
    "wday", "cxs", "recruiting", "favicon", "robots", "static", "assets", "images", "img",
    "scripts", "js", "css", "fonts", "api", "login", "signin", "logout", "sitemap",
}
_LOCALE_RE = re.compile(r"^[a-z]{2}-[A-Za-z]{2}$")


@dataclass(frozen=True)
class WorkdaySite:
    tenant: str
    wd: str
    host: str  # "myworkdayjobs" or "myworkdaysite"
    site: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.tenant, self.wd, self.site.lower())

    @property
    def careers_url(self) -> str:
        return careers_url(self.tenant, self.wd, self.site)

    @property
    def api_url(self) -> str:
        return api_url(self.tenant, self.wd, self.site)

    def api_url_candidates(self) -> list[str]:
        urls = [self.api_url]
        if self.host == "myworkdaysite":
            urls.append(f"https://{self.wd}.myworkdaysite.com/wday/cxs/{self.tenant}/{self.site}/jobs")
        return urls


def careers_url(tenant: str, wd: str, site: str) -> str:
    return f"https://{tenant}.{wd}.myworkdayjobs.com/{site}"


def api_base(tenant: str, wd: str, site: str, host: str = "myworkdayjobs") -> str:
    if host == "myworkdaysite_alt":
        return f"https://{wd}.myworkdaysite.com/wday/cxs/{tenant}/{site}"
    return f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}"


def api_url(tenant: str, wd: str, site: str) -> str:
    return api_base(tenant, wd, site) + "/jobs"


def _valid_site(site: str) -> bool:
    return bool(site) and site.lower() not in _BLOCKED_SITES and not _LOCALE_RE.match(site)


def _variants(text: str) -> list[str]:
    """HTML often hides URLs as JSON-escaped (https:\\/\\/) or URL-encoded strings."""
    out = [text]
    if "\\/" in text:
        out.append(text.replace("\\/", "/"))
    if "%2F" in text or "%2f" in text or "%3A" in text:
        try:
            out.append(unquote(text))
        except Exception:  # pragma: no cover - unquote is lenient
            pass
    return out


def extract_sites(text: str) -> list[WorkdaySite]:
    """Return unique Workday sites found in text, in order of first appearance."""
    if not text or "myworkday" not in text.lower():
        return []
    found: dict[tuple, WorkdaySite] = {}
    for chunk in _variants(text):
        for m in WORKDAYSITE_RE.finditer(chunk):
            wd, tenant, site = m.group(1).lower(), m.group(2).lower(), m.group(3)
            if _valid_site(site):
                s = WorkdaySite(tenant, wd, "myworkdaysite", site)
                found.setdefault(s.key, s)
        for m in WORKDAY_RE.finditer(chunk):
            tenant, wd, host, site = m.group(1).lower(), m.group(2).lower(), m.group(3).lower(), m.group(4)
            if tenant.startswith("wd") and tenant[2:].isdigit():
                continue  # bare wdN.myworkdaysite.com host, handled above
            if _valid_site(site):
                s = WorkdaySite(tenant, wd, host, site)
                found.setdefault(s.key, s)
    return list(found.values())
