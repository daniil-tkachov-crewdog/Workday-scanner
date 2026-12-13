"""Verify a Workday site through its public CXS jobs endpoint."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from .http import HttpError, RateLimiter, request
from .patterns import WorkdaySite

SEARCH_BODY = {"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""}
JSON_HEADERS = {"Accept": "application/json", "Content-Type": "application/json"}


@dataclass
class VerifyResult:
    site: WorkdaySite
    ok: bool = False
    total: int | None = None
    api_url: str = ""
    error: str = ""


async def verify_site(client: httpx.AsyncClient, limiter: RateLimiter, site: WorkdaySite,
                      retries: int = 2) -> VerifyResult:
    res = VerifyResult(site=site, api_url=site.api_url)
    errors = []
    for url in site.api_url_candidates():
        try:
            resp = await request(client, limiter, "POST", url, retries=retries,
                                 json=SEARCH_BODY, headers=JSON_HEADERS)
        except HttpError as e:
            errors.append(str(e))
            continue
        if resp.status_code != 200:
            errors.append(f"HTTP {resp.status_code}")
            continue
        try:
            data = resp.json()
        except ValueError:
            errors.append("response is not JSON")
            continue
        if isinstance(data, dict) and "total" in data:
            res.ok, res.api_url = True, url
            try:
                res.total = int(data["total"] or 0)
            except (TypeError, ValueError):
                res.total = 0
            return res
        errors.append("no 'total' in response")
    res.error = "; ".join(dict.fromkeys(errors))
    return res


def choose_primary(results: list[VerifyResult]) -> int | None:
    """Index of the verified site with the most jobs (first wins ties), or None."""
    best = None
    for i, r in enumerate(results):
        if r.ok and (best is None or (r.total or 0) > (results[best].total or 0)):
            best = i
    return best
