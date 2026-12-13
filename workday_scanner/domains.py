"""Normalise user input (bare domains, URLs, CSV/TXT files) into a clean domain list."""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path
from urllib.parse import urlsplit

_DOMAIN_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_HEADER_HINTS = ("domain", "website", "url", "site", "homepage")


def normalise_domain(raw: str) -> str | None:
    """Turn 'https://www.Acme.com/careers?x=1' or 'acme.com' into 'acme.com'. Returns None if invalid."""
    s = (raw or "").strip().strip("\"'").strip()
    if not s:
        return None
    if "://" not in s:
        s = "http://" + s.lstrip("/")
    try:
        host = urlsplit(s).hostname or ""
    except ValueError:
        return None
    host = host.strip(".").lower()
    if host.startswith("www."):
        host = host[4:]
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    return host if _DOMAIN_RE.match(host) else None


def dedupe(items):
    seen: set[str] = set()
    out = []
    for d in items:
        if d and d not in seen:
            seen.add(d)
            out.append(d)
    return out


def parse_text(text: str) -> list[str]:
    """Parse pasted text: one domain/URL per line (commas, semicolons, tabs also split).
    Lines starting with '#' are comments."""
    lines = [ln for ln in (text or "").splitlines() if not ln.lstrip().startswith("#")]
    tokens = re.split(r"[,;\t ]+", " ".join(lines))
    return dedupe(normalise_domain(t) for t in tokens)


def parse_csv(text: str) -> list[str]:
    """Parse CSV content. Uses a domain/website/url column if the header names one, else the first
    column that contains valid domains."""
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = [r for r in csv.reader(io.StringIO(text), dialect) if any(c.strip() for c in r)]
    if not rows:
        return []
    col = None
    header = [c.strip().lower() for c in rows[0]]
    for hint in _HEADER_HINTS:
        for i, name in enumerate(header):
            if hint in name:
                col = i
                break
        if col is not None:
            break
    if col is not None:
        rows = rows[1:]
    else:
        width = max(len(r) for r in rows)
        scores = [sum(1 for r in rows if i < len(r) and normalise_domain(r[i])) for i in range(width)]
        col = max(range(width), key=lambda i: scores[i])
    return dedupe(normalise_domain(r[col]) for r in rows if col < len(r))


def load_file(path: str | Path) -> list[str]:
    p = Path(path)
    raw = p.read_bytes()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if p.suffix.lower() in (".csv", ".tsv"):
        return parse_csv(text)
    return parse_text(text)
