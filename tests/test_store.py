from workday_scanner.jobs import Posting
from workday_scanner.patterns import WorkdaySite
from workday_scanner.store import Store
from workday_scanner.verify import VerifyResult

S1 = WorkdaySite("acme", "wd5", "myworkdayjobs", "External")
S2 = WorkdaySite("acme", "wd5", "myworkdayjobs", "Internal")


def make_store(tmp_path):
    st = Store(tmp_path / "t.db")
    res = [VerifyResult(S1, True, 10, S1.api_url), VerifyResult(S2, True, 2, S2.api_url)]
    st.save_scan("acme.com", "found", "html", "https://acme.com/careers", "", res, 0)
    st.save_scan("nope.com", "not_found")
    st.save_scan("bad.com", "error", error="DNS lookup failed")
    return st


def test_scan_rows_and_status(tmp_path):
    st = make_store(tmp_path)
    assert st.statuses() == {"acme.com": "found", "nope.com": "not_found", "bad.com": "error"}
    rows = st.scan_rows(["acme.com", "nope.com", "bad.com"])
    assert [r["domain"] for r in rows] == ["acme.com", "acme.com", "nope.com", "bad.com"]
    assert rows[0]["primary"] == "yes" and rows[0]["site"] == "External" and rows[0]["total"] == 10
    assert rows[1]["primary"] == ""
    assert rows[3]["error"] == "DNS lookup failed" and rows[3]["found"] == "no"
    assert st.primary_site("acme.com")["site"] == "External"
    assert st.found_domains() == ["acme.com"]


def test_rescan_replaces_sites(tmp_path):
    st = make_store(tmp_path)
    st.save_scan("acme.com", "found", "html", "", "", [VerifyResult(S2, True, 2, S2.api_url)], 0)
    rows = st.scan_rows(["acme.com"])
    assert [r["site"] for r in rows] == ["Internal"]


def test_change_tracking(tmp_path):
    st = make_store(tmp_path)
    sid = st.primary_site("acme.com")["id"]
    need = st.upsert_listing(sid, [Posting("/job/a", "A"), Posting("/job/b", "B")], complete=True)
    assert sorted(need) == ["/job/a", "/job/b"]
    st.save_detail(sid, "/job/a", {"title": "A", "location": "London", "country": "UK", "req_id": "R1",
                                   "time_type": "Full time", "remote_type": "", "start_date": "2026-01-01",
                                   "description_text": "desc", "description_html": "<p>desc</p>", "url": "u"})
    # second pull: b disappeared, c is new; only b (no details yet) and c need details... b is closed though
    need = st.upsert_listing(sid, [Posting("/job/a", "A"), Posting("/job/c", "C")], complete=True)
    assert need == ["/job/c"]
    open_jobs = {r["external_path"]: r for r in st.job_rows()}
    assert set(open_jobs) == {"/job/a", "/job/c"}
    assert open_jobs["/job/a"]["location"] == "London" and open_jobs["/job/a"]["description_text"] == "desc"
    all_jobs = {r["external_path"]: r for r in st.job_rows(include_closed=True)}
    assert all_jobs["/job/b"]["status"] == "closed"
    # incomplete listing must not close anything
    st.upsert_listing(sid, [Posting("/job/a", "A")], complete=False)
    assert {r["external_path"] for r in st.job_rows()} == {"/job/a", "/job/c"}
    # job reappears -> reopened
    st.upsert_listing(sid, [Posting("/job/a"), Posting("/job/b"), Posting("/job/c")], complete=True)
    assert {r["external_path"] for r in st.job_rows()} == {"/job/a", "/job/b", "/job/c"}
    # refetch flag returns every open job
    assert len(st.upsert_listing(sid, [Posting("/job/a"), Posting("/job/b"), Posting("/job/c")], True, True)) == 3
    assert st.job_counts() == {"acme.com": 3}


def test_rescan_keeps_site_with_jobs(tmp_path):
    st = make_store(tmp_path)
    sid = st.primary_site("acme.com")["id"]
    st.upsert_listing(sid, [Posting("/job/a")], complete=True)
    st.save_scan("acme.com", "not_found")
    rows = st.scan_rows(["acme.com"])
    assert rows[0]["site"] == "External" and rows[0]["primary"] == ""
    assert len(st.job_rows()) == 1
