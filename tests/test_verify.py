import httpx
import pytest
import respx

from workday_scanner.http import RateLimiter
from workday_scanner.patterns import WorkdaySite
from workday_scanner.verify import VerifyResult, choose_primary, verify_site

SITE = WorkdaySite("acme", "wd5", "myworkdayjobs", "External")
API = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/jobs"


async def _verify(site=SITE, retries=0):
    async with httpx.AsyncClient() as c:
        return await verify_site(c, RateLimiter(0), site, retries=retries)


@respx.mock
async def test_valid_site():
    route = respx.post(API).mock(return_value=httpx.Response(200, json={"total": 42, "jobPostings": []}))
    r = await _verify()
    assert r.ok and r.total == 42 and r.api_url == API
    import json
    assert json.loads(route.calls[0].request.content) == {"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""}


@respx.mock
async def test_200_without_total_is_invalid():
    respx.post(API).mock(return_value=httpx.Response(200, json={"error": "nope"}))
    r = await _verify()
    assert not r.ok and "total" in r.error


@respx.mock
async def test_404_and_non_json():
    respx.post(API).mock(return_value=httpx.Response(404, text="not found"))
    r = await _verify()
    assert not r.ok and "404" in r.error
    respx.post(API).mock(return_value=httpx.Response(200, text="<html>"))
    r = await _verify()
    assert not r.ok and "JSON" in r.error


@respx.mock
async def test_timeout_is_recorded():
    respx.post(API).mock(side_effect=httpx.ConnectTimeout("slow"))
    r = await _verify()
    assert not r.ok and r.error == "timeout"


@respx.mock
async def test_retries_on_500_then_succeeds(monkeypatch):
    import workday_scanner.http as h

    async def fast_sleep(_):
        return None
    monkeypatch.setattr(h.asyncio, "sleep", fast_sleep)
    respx.post(API).mock(side_effect=[httpx.Response(503), httpx.Response(200, json={"total": 3})])
    r = await _verify(retries=2)
    assert r.ok and r.total == 3


@respx.mock
async def test_myworkdaysite_falls_back_to_alt_host():
    site = WorkdaySite("beta", "wd3", "myworkdaysite", "Jobs")
    respx.post("https://beta.wd3.myworkdayjobs.com/wday/cxs/beta/Jobs/jobs").mock(return_value=httpx.Response(404))
    alt = "https://wd3.myworkdaysite.com/wday/cxs/beta/Jobs/jobs"
    respx.post(alt).mock(return_value=httpx.Response(200, json={"total": 0}))
    r = await _verify(site)
    assert r.ok and r.api_url == alt and r.total == 0


def test_choose_primary():
    mk = lambda ok, total: VerifyResult(site=SITE, ok=ok, total=total)
    assert choose_primary([mk(True, 5), mk(True, 50), mk(False, None)]) == 1
    assert choose_primary([mk(False, None), mk(True, 0)]) == 1
    assert choose_primary([mk(True, 7), mk(True, 7)]) == 0
    assert choose_primary([mk(False, None)]) is None
    assert choose_primary([]) is None


@respx.mock
async def test_bot_challenge_blocks_data_centre():
    from workday_scanner.http import HttpError, request
    respx.post(API).mock(return_value=httpx.Response(403, headers={"cf-mitigated": "challenge"}, text="Security Check"))
    other = respx.post("https://beta.wd5.myworkdayjobs.com/wday/cxs/beta/X/jobs").mock(
        return_value=httpx.Response(200, json={"total": 1}))
    lim = RateLimiter(0)
    async with httpx.AsyncClient() as c:
        r = await verify_site(c, lim, SITE, retries=3)
        assert not r.ok and "security check" in r.error
        # another tenant on the same data centre is not contacted any more
        with pytest.raises(HttpError):
            await request(c, lim, "POST", "https://beta.wd5.myworkdayjobs.com/wday/cxs/beta/X/jobs", json={})
    assert not other.called
    assert len(respx.calls) == 1  # no retries against a challenge


def test_workday_rate_is_separate_from_site_rate():
    lim = RateLimiter(2.0, 0.5)
    assert lim.interval == 0.5 and lim.workday_interval == 2.0
    from workday_scanner.http import limiter_key
    assert limiter_key(API) == "workday:wd5" == limiter_key("https://other.wd5.myworkdaysite.com/x")
    assert limiter_key("https://acme.com/careers") == "acme.com"
