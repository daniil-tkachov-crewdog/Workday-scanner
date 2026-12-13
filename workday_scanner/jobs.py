"""Pull job listings and job details from a Workday CXS site."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Awaitable, Callable

import httpx

from .htmlutil import html_to_text
from .http import HttpError, RateLimiter, request
from .verify import JSON_HEADERS

PAGE_SIZE = 20


@dataclass
class Posting:
    external_path: str
    title: str = ""
    location: str = ""
    posted_on: str = ""
    req_id: str = ""


@dataclass
class ListResult:
    postings: list[Posting]
    total: int
    complete: bool
    error: str = ""


def api_base_from_url(api_url: str) -> str:
    return api_url[: -len("/jobs")] if api_url.endswith("/jobs") else api_url.rstrip("/")


def parse_posting(item: dict) -> Posting | None:
    path = item.get("externalPath") or ""
    if not path:
        return None
    bullets = item.get("bulletFields") or []
    return Posting(
        external_path=path,
        title=item.get("title") or "",
        location=item.get("locationsText") or "",
        posted_on=item.get("postedOn") or "",
        req_id=str(bullets[0]) if bullets else "",
    )


async def _noop() -> None:
    return None


WORKDAY_CAP = 2000  # Workday reports at most 2000 and wraps around past offset 2000


def flatten_facets(facets: list) -> list[tuple[str, list[dict]]]:
    """[(facetParameter, [{id, count, descriptor}, ...])], unnesting grouped facets such as locationMainGroup."""
    out = []
    for f in facets or []:
        vals = f.get("values") or []
        if vals and isinstance(vals[0], dict) and "facetParameter" in vals[0]:
            out.extend(flatten_facets(vals))
        elif f.get("facetParameter") and vals:
            out.append((f["facetParameter"], [v for v in vals if v.get("id")]))
    return out


def _facet_sum(values: list[dict]) -> int:
    return sum(v.get("count", 0) for v in values)


def choose_split_facet(facets, applied: dict, total: int = 0) -> tuple[str, list[dict]] | None:
    """Facet to partition an over-cap result by. Facets whose counts add up to less than the total miss
    jobs; facets that add up to much more count a job once per value (e.g. every city it is in), so
    splitting by them fetches the same jobs many times. Prefer the full-coverage facet with the
    smallest sum, then the smallest largest bucket."""
    options = [(p, v) for p, v in flatten_facets(facets) if p not in applied and len(v) > 1]
    if not options:
        return None
    full = [o for o in options if _facet_sum(o[1]) >= total]
    if full:
        return min(full, key=lambda o: (_facet_sum(o[1]), max(x.get("count", 0) for x in o[1])))
    return max(options, key=lambda o: (_facet_sum(o[1]), -max(x.get("count", 0) for x in o[1])))


def estimate_total(facets, reported: int) -> int:
    """Workday reports at most 2000. The smallest facet sum that is still >= the reported total is the
    best estimate: larger sums double-count jobs listed under several values of a facet."""
    sums = [_facet_sum(vals) for _, vals in flatten_facets(facets)]
    full = [x for x in sums if x >= reported]
    return min(full) if full and reported >= WORKDAY_CAP else reported


class _ListError(Exception):
    pass


async def list_postings(
    client: httpx.AsyncClient,
    limiter: RateLimiter,
    api_url: str,
    retries: int = 4,
    checkpoint: Callable[[], Awaitable[None]] = _noop,
    on_page: Callable[[int, int], None] | None = None,
) -> ListResult:
    """Page through POST {api}/jobs. Workday reports the real total only on the first page and caps
    results at 2000, so larger sites are split by facets (job category, location, ...) and merged."""
    postings: dict[str, Posting] = {}
    state = {"total": 0, "complete": True}

    async def fetch(applied: dict, offset: int) -> dict:
        await checkpoint()
        body = {"appliedFacets": applied, "limit": PAGE_SIZE, "offset": offset, "searchText": ""}
        try:
            resp = await request(client, limiter, "POST", api_url, retries=retries, json=body, headers=JSON_HEADERS)
        except HttpError as e:
            raise _ListError(str(e)) from e
        if resp.status_code != 200:
            raise _ListError(f"HTTP {resp.status_code} at offset {offset}")
        try:
            return resp.json()
        except ValueError as e:
            raise _ListError(f"non-JSON response at offset {offset}") from e

    def add(items):
        for item in items or []:
            p = parse_posting(item)
            if p:
                postings.setdefault(p.external_path, p)
        if on_page:
            on_page(len(postings), state["total"])

    async def collect(applied: dict, depth: int, first: dict | None = None):
        first = first or await fetch(applied, 0)
        total = int(first.get("total") or 0)
        if total >= WORKDAY_CAP:
            split = choose_split_facet(first.get("facets"), applied, total) if depth < 3 else None
            if split:
                param, values = split
                for v in values:
                    if v.get("count", 1) > 0:
                        await collect({**applied, param: [v["id"]]}, depth + 1)
                return
            state["complete"] = False  # cannot split further: take the first 2000
        add(first.get("jobPostings"))
        offset = PAGE_SIZE
        limit = min(total, WORKDAY_CAP)
        while offset < limit:
            data = await fetch(applied, offset)
            items = data.get("jobPostings") or []
            add(items)
            if not items:
                break
            offset += PAGE_SIZE

    try:
        first = await fetch({}, 0)
        state["total"] = estimate_total(first.get("facets"), int(first.get("total") or 0))
        await collect({}, 0, first)
    except _ListError as e:
        return ListResult(list(postings.values()), state["total"], False, str(e))
    total = state["total"]
    # Allow a little drift (jobs posted/closed while paging) before calling the listing incomplete.
    complete = state["complete"] and len(postings) >= total * 0.95
    err = "" if complete else f"only {len(postings)} of ~{total} jobs could be listed"
    return ListResult(list(postings.values()), max(total, len(postings)), complete, err)


def parse_detail(data: dict, careers_url: str, external_path: str) -> dict:
    info = (data or {}).get("jobPostingInfo") or {}
    locations = [info.get("location") or ""] + list(info.get("additionalLocations") or [])
    locations = [l for l in dict.fromkeys(locations) if l]
    country = info.get("country") or {}
    desc_html = info.get("jobDescription") or ""
    return {
        "title": info.get("title") or "",
        "location": " | ".join(locations),
        "country": country.get("descriptor", "") if isinstance(country, dict) else str(country),
        "req_id": info.get("jobReqId") or "",
        "time_type": info.get("timeType") or "",
        "remote_type": info.get("remoteType") or "",
        "start_date": info.get("startDate") or "",
        "posted_on": info.get("postedOn") or "",
        "description_html": desc_html,
        "description_text": html_to_text(desc_html),
        "url": info.get("externalUrl") or (careers_url.rstrip("/") + external_path),
    }


async def fetch_detail(client: httpx.AsyncClient, limiter: RateLimiter, api_url: str, careers_url: str,
                       external_path: str, retries: int = 4) -> dict:
    url = api_base_from_url(api_url) + external_path
    resp = await request(client, limiter, "GET", url, retries=retries, headers={"Accept": "application/json"})
    if resp.status_code != 200:
        raise HttpError(f"HTTP {resp.status_code}")
    try:
        return parse_detail(resp.json(), careers_url, external_path)
    except ValueError as e:
        raise HttpError("detail response is not JSON") from e


async def fetch_details(client, limiter, api_url, careers_url, paths: list[str], retries: int,
                        checkpoint=_noop, on_done: Callable[[str, dict | None, str], None] | None = None,
                        parallel: int = 3) -> None:
    """Fetch many details. The per-host rate limiter keeps this polite; on_done(path, detail|None, error)."""
    sem = asyncio.Semaphore(parallel)

    async def one(path: str):
        async with sem:
            await checkpoint()
            try:
                d = await fetch_detail(client, limiter, api_url, careers_url, path, retries)
                err = ""
            except HttpError as e:
                d, err = None, str(e)
            if on_done:
                on_done(path, d, err)

    await asyncio.gather(*(one(p) for p in paths))
