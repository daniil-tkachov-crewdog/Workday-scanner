from workday_scanner.domains import load_file, normalise_domain, parse_csv, parse_text


def test_normalise_variants():
    assert normalise_domain("acme.com") == "acme.com"
    assert normalise_domain("  https://www.Acme.com/careers?x=1 ") == "acme.com"
    assert normalise_domain("http://jobs.acme.co.uk:8080/path") == "jobs.acme.co.uk"
    assert normalise_domain("www.acme.com.") == "acme.com"
    assert normalise_domain("//acme.io/") == "acme.io"
    assert normalise_domain('"acme.com"') == "acme.com"


def test_normalise_rejects_junk():
    for bad in ("", "   ", "not a domain", "localhost", "http://", "acme", "1234", "a..b.com"):
        assert normalise_domain(bad) is None, bad


def test_parse_text_dedupes_and_skips_comments():
    text = "# comment acme.com\nacme.com\nhttps://www.acme.com/jobs\nbeta.io, gamma.org\n\nbad entry\n"
    assert parse_text(text) == ["acme.com", "beta.io", "gamma.org"]


def test_parse_csv_with_header():
    csv_text = "Company,Website,Country\nAcme,https://acme.com,US\nBeta,www.beta.io,UK\n"
    assert parse_csv(csv_text) == ["acme.com", "beta.io"]


def test_parse_csv_without_header_picks_domain_column():
    csv_text = "Acme;acme.com;1\nBeta;beta.io;2\n"
    assert parse_csv(csv_text) == ["acme.com", "beta.io"]


def test_load_file(tmp_path):
    p = tmp_path / "list.txt"
    p.write_text("acme.com\nbeta.io\n", encoding="utf-8")
    assert load_file(p) == ["acme.com", "beta.io"]
    c = tmp_path / "list.csv"
    c.write_bytes("﻿domain\nacme.com\n".encode("utf-8"))
    assert load_file(c) == ["acme.com"]
