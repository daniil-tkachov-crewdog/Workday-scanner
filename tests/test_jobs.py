import json

import httpx
import respx

from workday_scanner.http import RateLimiter
from workday_scanner.jobs import (WORKDAY_CAP, choose_split_facet, estimate_total, fetch_detail, flatten_facets,
                                  list_postings, parse_detail)

API = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/jobs"
CAREERS = "https://acme.wd5.myworkdayjobs.com/External"


def posting(i, prefix="J"):
    return {"title": f"Job {prefix}{i}", "externalPath": f"/job/X/{prefix}{i}", "locationsText": "London",
            "postedOn": "Posted Today", "bulletFields": [f"R{prefix}{i}"]}


def paged_handler(n_jobs, prefix="J", report_total=None):
    jobs = [posting(i, prefix) for i in range(n_jobs)]

    def handler(request):
        body = json.loads(request.content)
        off, lim = body["offset"], body["limit"]
        total = report_total if report_total is not None else n_jobs
        return httpx.Response(200, json={"total": total if off == 0 else 0, "jobPostings": jobs[off:off + lim]})
    return handler


async def _list(**kw):
    async with httpx.AsyncClient() as c:
        return await list_postings(c, RateLimiter(0), API, retries=0, **kw)


@respx.mock
async def test_pagination_collects_all():
    respx.post(API).mock(side_effect=paged_handler(45))
    pages = []
    r = await _list(on_page=lambda n, t: pages.append((n, t)))
    assert r.complete and r.total == 45 and len(r.postings) == 45
    p = r.postings[0]
    assert (p.title, p.location, p.req_id, p.external_path) == ("Job J0", "London", "RJ0", "/job/X/J0")
    assert pages[-1] == (45, 45)


@respx.mock
async def test_duplicate_pages_mark_incomplete():
    page = {"total": 40, "jobPostings": [posting(i) for i in range(20)]}
    respx.post(API).mock(side_effect=[httpx.Response(200, json=page), httpx.Response(200, json=page)])
    r = await _list()
    assert not r.complete and "20 of" in r.error


@respx.mock
async def test_empty_site():
    respx.post(API).mock(return_value=httpx.Response(200, json={"total": 0, "jobPostings": []}))
    r = await _list()
    assert r.complete and r.postings == []


@respx.mock
async def test_error_mid_listing_is_incomplete():
    respx.post(API).mock(side_effect=[httpx.Response(200, json={"total": 40, "jobPostings": [posting(i) for i in range(20)]}),
                                      httpx.Response(500)])
    r = await _list()
    assert not r.complete and "500" in r.error and len(r.postings) == 20


FACETS = [
    {"facetParameter": "timeType", "values": [{"id": "ft", "count": 2100}, {"id": "pt", "count": 5}]},
    {"facetParameter": "jobFamilyGroup", "values": [{"id": "eng", "count": 1500}, {"id": "ops", "count": 605}]},
    {"facetParameter": "locationMainGroup", "values": [
        {"facetParameter": "locationHierarchy1", "values": [{"id": "us", "count": 1000}, {"id": "uk", "count": 1105}]}]},
]


def test_facet_helpers():
    flat = dict(flatten_facets(FACETS))
    assert set(flat) == {"timeType", "jobFamilyGroup", "locationHierarchy1"}
    assert estimate_total(FACETS, 2000) == 2105
    assert estimate_total(FACETS, 288) == 288  # under the cap Workday's own total is exact
    # full coverage everywhere; jobFamilyGroup has the smaller largest bucket (1500 < 2100, ties broken)
    param, _ = choose_split_facet(FACETS, {}, 2000)
    assert param in ("jobFamilyGroup", "locationHierarchy1")


def test_multi_valued_facet_does_not_inflate_total():
    facets = FACETS + [{"facetParameter": "locations", "values": [{"id": f"c{i}", "count": 5000} for i in range(15)]}]
    assert estimate_total(facets, 2000) == 2105
    param, _ = choose_split_facet(facets, {}, 2105)
    assert param != "locations"
    assert choose_split_facet(FACETS, {"jobFamilyGroup": ["eng"], "locationHierarchy1": ["x"], "timeType": ["y"]}) is None


@respx.mock
async def test_over_cap_is_split_by_facet():
    eng = [posting(i, "E") for i in range(1500)]
    ops = [posting(i, "O") for i in range(605)]
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        f = body["appliedFacets"]
        off, lim = body["offset"], body["limit"]
        if not f:
            return httpx.Response(200, json={"total": WORKDAY_CAP, "facets": FACETS, "jobPostings": eng[:20]})
        pool = eng if list(f.values())[0] in (["eng"], ["uk"]) else ops
        return httpx.Response(200, json={"total": len(pool) if off == 0 else 0, "jobPostings": pool[off:off + lim]})

    respx.post(API).mock(side_effect=handler)
    r = await _list()
    assert r.complete, r.error
    assert len(r.postings) == 2105 and r.total == 2105
    assert any(b["appliedFacets"] for b in bodies)


DETAIL = {"jobPostingInfo": {
    "title": "Engineer", "jobDescription": "<p>Build <b>things</b></p><ul><li>Python</li></ul>",
    "location": "London", "additionalLocations": ["Remote, UK"], "timeType": "Full time",
    "remoteType": "Hybrid", "startDate": "2026-12-01", "postedOn": "Posted Today", "jobReqId": "R1",
    "country": {"descriptor": "United Kingdom"}, "externalUrl": "https://acme.wd5.myworkdayjobs.com/External/job/London/Engineer_R1",
}}


def test_parse_detail():
    d = parse_detail(DETAIL, CAREERS, "/job/London/Engineer_R1")
    assert d["title"] == "Engineer" and d["req_id"] == "R1"
    assert d["location"] == "London | Remote, UK" and d["country"] == "United Kingdom"
    assert d["time_type"] == "Full time" and d["remote_type"] == "Hybrid" and d["start_date"] == "2026-12-01"
    assert "Build things" in d["description_text"] and "• Python" in d["description_text"]
    assert d["url"].endswith("Engineer_R1")
    d2 = parse_detail({"jobPostingInfo": {"title": "X"}}, CAREERS, "/job/a/X_1")
    assert d2["url"] == CAREERS + "/job/a/X_1" and d2["location"] == ""


@respx.mock
async def test_fetch_detail_url():
    route = respx.get("https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/job/London/Engineer_R1").mock(
        return_value=httpx.Response(200, json=DETAIL))
    async with httpx.AsyncClient() as c:
        d = await fetch_detail(c, RateLimiter(0), API, CAREERS, "/job/London/Engineer_R1", retries=0)
    assert route.called and d["title"] == "Engineer"
