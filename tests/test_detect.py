import httpx
import respx

from workday_scanner.detect import career_links, detect_html
from workday_scanner.engine import Engine
from workday_scanner.http import RateLimiter
from workday_scanner.settings import Settings
from workday_scanner.store import Store

WD = "https://acme.wd5.myworkdayjobs.com/External"


async def _detect(domain="acme.com"):
    async with httpx.AsyncClient(follow_redirects=True) as c:
        return await detect_html(c, RateLimiter(0), domain)


def not_found_everywhere():
    respx.route(host__regex=r".*").mock(return_value=httpx.Response(404, text="nope"))


@respx.mock
async def test_found_in_careers_html():
    respx.get("https://acme.com/careers").mock(return_value=httpx.Response(200, html=f'<a href="{WD}">Open roles</a>'))
    not_found_everywhere()
    r = await _detect()
    assert [s.site for s in r.sites] == ["External"] and r.source_url == "https://acme.com/careers"


@respx.mock
async def test_found_via_redirect_chain():
    respx.get("https://acme.com/careers").mock(return_value=httpx.Response(302, headers={"Location": WD + "/"}))
    respx.get(WD + "/").mock(return_value=httpx.Response(200, html="<html>workday spa</html>"))
    not_found_everywhere()
    r = await _detect()
    assert r.sites and r.sites[0].tenant == "acme"


@respx.mock
async def test_found_via_homepage_two_hops():
    respx.get("https://acme.com/").mock(return_value=httpx.Response(200, html='<a href="/about/work-with-us">Work with us</a>'))
    respx.get("https://acme.com/about/work-with-us").mock(
        return_value=httpx.Response(200, html='<a href="https://acme.com/join/careers-search">Search careers</a>'))
    respx.get("https://acme.com/join/careers-search").mock(
        return_value=httpx.Response(200, html=f'<iframe src="{WD}"></iframe>'))
    not_found_everywhere()
    r = await _detect()
    assert r.sites and r.source_url == "https://acme.com/join/careers-search"


@respx.mock
async def test_nothing_found_and_dns_error():
    not_found_everywhere()
    r = await _detect()
    assert r.sites == [] and r.error  # all 404 -> no page loaded
    respx.reset()
    respx.route(host__regex=r".*").mock(side_effect=httpx.ConnectError("[Errno -2] Name or service not known"))
    r = await _detect("dead.com")
    assert r.sites == [] and r.error == "DNS lookup failed"


def test_career_links_ranking():
    html = """<a href="/about">About</a><a href="/careers">Careers</a><a href="https://linkedin.com/company/acme/jobs">LI</a>
              <a href="https://jobs.acme.com/search">Find jobs</a><a href="/brochure.pdf">careers pdf</a>"""
    links = career_links(html, "https://acme.com/", "acme.com")
    assert links[:2] == ["https://acme.com/careers", "https://jobs.acme.com/search"]
    assert all("linkedin" not in u and not u.endswith(".pdf") for u in links)


@respx.mock
async def test_engine_scan_end_to_end(tmp_path):
    respx.get("https://acme.com/careers").mock(return_value=httpx.Response(
        200, html=f'<a href="{WD}">a</a><a href="https://acme.wd5.myworkdayjobs.com/Internal">b</a>'))
    respx.post("https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/jobs").mock(
        return_value=httpx.Response(200, json={"total": 12}))
    respx.post("https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Internal/jobs").mock(
        return_value=httpx.Response(200, json={"total": 30}))
    not_found_everywhere()
    st = Store(tmp_path / "t.db")
    progress = []
    eng = Engine(st, Settings(browser_fallback=False, rate_per_host=0, workday_rate=0))
    eng.cb.progress = lambda d, n: progress.append((d, n))
    await eng.scan(["acme.com", "gone.com"])
    rows = st.scan_rows(["acme.com", "gone.com"])
    primary = [r for r in rows if r["primary"] == "yes"]
    assert primary[0]["site"] == "Internal" and primary[0]["total"] == 30 and primary[0]["method"] == "html"
    assert rows[-1]["domain"] == "gone.com" and rows[-1]["found"] == "no"
    assert progress[-1] == (2, 2)
    # re-run skips done domains
    progress.clear()
    await eng.scan(["acme.com"])
    assert progress == [(1, 1)]


@respx.mock
async def test_workday_calls_use_honest_identity_and_pages_use_browser_ua(tmp_path):
    from workday_scanner.settings import WORKDAY_USER_AGENT
    page = respx.get("https://acme.com/careers").mock(return_value=httpx.Response(200, html=f'<a href="{WD}">x</a>'))
    api = respx.post("https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/jobs").mock(
        return_value=httpx.Response(200, json={"total": 1}))
    not_found_everywhere()
    st = Store(tmp_path / "t.db")
    await Engine(st, Settings(browser_fallback=False, rate_per_host=0, workday_rate=0)).scan(["acme.com"])
    wd_req = api.calls[0].request
    assert wd_req.headers["user-agent"] == WORKDAY_USER_AGENT
    assert "chrome" not in wd_req.headers["user-agent"].lower()
    assert wd_req.headers["accept"] == "application/json"
    assert "Chrome/" in page.calls[0].request.headers["user-agent"]


@respx.mock
async def test_security_check_marks_unverified_and_retryable(tmp_path):
    respx.get("https://acme.com/careers").mock(return_value=httpx.Response(200, html=f'<a href="{WD}">x</a>'))
    respx.post("https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/jobs").mock(
        return_value=httpx.Response(403, headers={"cf-mitigated": "challenge"}))
    not_found_everywhere()
    st = Store(tmp_path / "t.db")
    eng = Engine(st, Settings(browser_fallback=False, rate_per_host=0, workday_rate=0, max_pauses=0))
    await eng.scan(["acme.com"])
    (row,) = st.scan_rows(["acme.com"])
    assert row["found"] == "yes (unverified)" and row["tenant"] == "acme" and row["site"] == "External"
    assert row["careers_url"] == WD and "security check" in row["error"]
    assert eng.failed_domains() == ["acme.com"]
