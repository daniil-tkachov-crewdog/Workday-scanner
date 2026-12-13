from workday_scanner.patterns import WorkdaySite, careers_url, extract_sites


def test_basic_url():
    (s,) = extract_sites('<a href="https://acme.wd5.myworkdayjobs.com/External">Jobs</a>')
    assert s == WorkdaySite("acme", "wd5", "myworkdayjobs", "External")
    assert s.careers_url == "https://acme.wd5.myworkdayjobs.com/External"
    assert s.api_url == "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/jobs"


def test_locale_segment_and_deeper_path():
    (s,) = extract_sites("https://acme.wd1.myworkdayjobs.com/en-US/Acme_Careers/job/London/Engineer_R123")
    assert (s.tenant, s.wd, s.site) == ("acme", "wd1", "Acme_Careers")


def test_uppercase_host_is_normalised_site_case_kept():
    (s,) = extract_sites("https://ACME.WD12.myworkdayjobs.com/ExtSite")
    assert (s.tenant, s.wd, s.site) == ("acme", "wd12", "ExtSite")


def test_myworkdaysite_host_and_recruiting_form():
    sites = extract_sites(
        "https://acme.wd3.myworkdaysite.com/Careers "
        "https://wd3.myworkdaysite.com/en-US/recruiting/beta/BetaJobs/job/x"
    )
    keys = {(s.tenant, s.wd, s.host, s.site) for s in sites}
    assert ("acme", "wd3", "myworkdaysite", "Careers") in keys
    assert ("beta", "wd3", "myworkdaysite", "BetaJobs") in keys
    beta = next(s for s in sites if s.tenant == "beta")
    assert beta.careers_url == "https://beta.wd3.myworkdayjobs.com/BetaJobs"
    assert "https://wd3.myworkdaysite.com/wday/cxs/beta/BetaJobs/jobs" in beta.api_url_candidates()


def test_json_escaped_and_url_encoded():
    assert extract_sites('{"url":"https:\\/\\/acme.wd5.myworkdayjobs.com\\/External"}')[0].site == "External"
    enc = "redirect?u=https%3A%2F%2Facme.wd5.myworkdayjobs.com%2FInternal%2Fjob%2F1"
    assert extract_sites(enc)[0].site == "Internal"


def test_multiple_sites_deduped_in_order():
    html = """
    <iframe src="https://acme.wd5.myworkdayjobs.com/External"></iframe>
    <a href="https://acme.wd5.myworkdayjobs.com/en-US/external/job/1">x</a>
    <script>var u="https://acme.wd5.myworkdayjobs.com/Internal";</script>
    """
    sites = extract_sites(html)
    assert [s.site for s in sites] == ["External", "Internal"]


def test_junk_is_ignored():
    text = """
    https://acme.wd5.myworkdayjobs.com/favicon.ico
    https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/jobs
    https://acme.wd5.myworkdayjobs.com/en-US
    https://acme.myworkdayjobs.com/External
    https://acme.wd5.myworkday.com/External
    https://example.com/careers
    """
    sites = extract_sites(text)
    # Only the API URL contains a real site, and its first path segment is "wday" (blocked).
    assert sites == []


def test_no_workday_returns_empty():
    assert extract_sites("") == []
    assert extract_sites("<html>greenhouse.io lever.co</html>") == []


def test_careers_url_builder():
    assert careers_url("t", "wd2", "S") == "https://t.wd2.myworkdayjobs.com/S"
