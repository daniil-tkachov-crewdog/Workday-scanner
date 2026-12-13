"""Tiny stdlib HTML helpers: link extraction and HTML-to-text."""

from __future__ import annotations

import html as _html
import re
from html.parser import HTMLParser


class _LinkParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            a = dict(attrs)
            self._href = a.get("href") or ""
            self._text = [a.get("aria-label") or "", a.get("title") or ""]

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.links.append((self._href.strip(), " ".join(" ".join(self._text).split())))
            self._href = None


def extract_links(html: str) -> list[tuple[str, str]]:
    """Return (href, visible text) for every <a> in the document."""
    p = _LinkParser()
    try:
        p.feed(html or "")
        p.close()
    except Exception:
        pass
    return p.links


_BLOCK_TAGS = re.compile(r"(?i)<\s*(br|/p|/div|/li|/h[1-6]|/tr|/ul|/ol)\b[^>]*>")
_LI = re.compile(r"(?i)<\s*li\b[^>]*>")
_TAGS = re.compile(r"(?s)<[^>]+>")
_SCRIPT = re.compile(r"(?is)<(script|style)\b.*?</\1>")


def html_to_text(html: str | None) -> str:
    if not html:
        return ""
    s = _SCRIPT.sub("", html)
    s = _LI.sub("\n• ", s)
    s = _BLOCK_TAGS.sub("\n", s)
    s = _TAGS.sub("", s)
    s = _html.unescape(s).replace("\xa0", " ")
    lines = [" ".join(line.split()) for line in s.splitlines()]
    out, blank = [], False
    for line in lines:
        if line:
            out.append(line)
            blank = False
        elif not blank and out:
            out.append("")
            blank = True
    return "\n".join(out).strip()
