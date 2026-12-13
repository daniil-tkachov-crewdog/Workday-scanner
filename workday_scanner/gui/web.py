"""Built-in browser (Qt WebEngine = Chromium) that all scan and Workday traffic goes through.

The widget is a small, normal browser: tabs, back/forward/reload and an address bar. The engine runs on
a worker thread and talks to it through `BrowserClient`, whose calls are queued onto the GUI thread:

* `load_page(url)`: open a company page in a "Site" tab, wait until it settles, return the rendered
  DOM, the redirect chain and every URL the page requested.
* `request(method, url, json=...)`: a Workday API call, made with `fetch()` from a tab that has that
  Workday site open, so it carries the browser's own cookies and identity.

If Workday shows its security check, the tab with the check is brought to the front so the person can
complete it; requests to that site wait until the check is gone.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import itertools
import json as jsonlib
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import urlsplit

import httpx
from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtWebEngineCore import (
    QWebEngineLoadingInfo, QWebEnginePage, QWebEngineProfile, QWebEngineUrlRequestInterceptor,
)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton, QTabWidget, QVBoxLayout, QWidget

from ..detect import Page
from ..settings import app_data_dir

SETTLE_QUIET_S = 1.5      # page is "settled" after this long with no new requests...
SETTLE_MAX_S = 8.0        # ...or this long after it finished loading, whichever comes first
CHALLENGE_WAIT_S = 900.0  # how long to wait for the person to complete a Workday security check
FETCH_TIMEOUT_S = 60.0
_CHALLENGE = re.compile(r"Just a moment|challenge-platform|cf-chl|Verify you are human|Attention Required", re.I)
_WD_API = re.compile(r"^/wday/cxs/[^/]+/([^/]+)/")


class BrowserClosed(Exception):
    pass


# --------------------------------------------------------------------------------------------
# GUI-thread side
# --------------------------------------------------------------------------------------------
class _Recorder(QWebEngineUrlRequestInterceptor):
    """Records every request a page makes (runs on Chromium's IO thread; list.append is atomic)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.urls: list[str] = []
        self.main_frame: list[str] = []
        self.last = time.monotonic()

    def reset(self):
        self.urls, self.main_frame, self.last = [], [], time.monotonic()

    def interceptRequest(self, info):
        url = info.requestUrl().toString()
        self.urls.append(url)
        if info.resourceType() == info.ResourceType.ResourceTypeMainFrame:
            self.main_frame.append(url)
        self.last = time.monotonic()


class _Tab(QWebEngineView):
    def __init__(self, profile: QWebEngineProfile, title: str, parent=None):
        super().__init__(parent)
        self.setPage(QWebEnginePage(profile, self))
        self.recorder = _Recorder(self)
        self.page().setUrlRequestInterceptor(self.recorder)
        self.label = title
        self.busy = False
        self.load_error = ""
        self.page().loadingChanged.connect(self._on_loading)

    def _on_loading(self, info: QWebEngineLoadingInfo):
        if info.status() == QWebEngineLoadingInfo.LoadStatus.LoadFailedStatus:
            err = info.errorString() or "page failed to load"
            if "NAME_NOT_RESOLVED" in err or "NAME_RESOLUTION" in err:
                err = "DNS lookup failed"
            elif info.errorDomain() == QWebEngineLoadingInfo.ErrorDomain.HttpErrorDomain:
                err = f"HTTP {info.errorCode()}"
            self.load_error = err
        elif info.status() == QWebEngineLoadingInfo.LoadStatus.LoadStartedStatus:
            self.load_error = ""


@dataclass
class _WorkdayHost:
    origin: str
    tab: _Tab
    state: str = "loading"            # loading | ready | challenge
    pending: deque = field(default_factory=deque)
    challenge_since: float = 0.0


class BrowserWidget(QWidget):
    """A normal tabbed browser. Also serves the engine's requests (see BrowserClient)."""

    attention = Signal(str)   # a security check needs the person; carries a message
    _call = Signal(object)    # queued calls from the worker thread

    def __init__(self, parent=None, site_tabs: int = 3):
        super().__init__(parent)
        storage = app_data_dir() / "browser"
        self.profile = QWebEngineProfile("WorkdayScanner", self)
        self.profile.setPersistentStoragePath(str(storage))
        self.profile.setCachePath(str(storage / "cache"))
        self.profile.setPersistentCookiesPolicy(QWebEngineProfile.PersistentCookiesPolicy.ForcePersistentCookies)
        self.site_tabs = max(1, site_tabs)
        self._site_pool: list[_Tab] = []
        self._site_queue: deque = deque()
        self._hosts: dict[str, _WorkdayHost] = {}
        self._ids = itertools.count(1)
        self._closed = False
        self._timeout_s = 15.0

        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        bar = QHBoxLayout()
        self.back_btn = QPushButton("←")
        self.fwd_btn = QPushButton("→")
        self.reload_btn = QPushButton("⟳")
        for b in (self.back_btn, self.fwd_btn, self.reload_btn):
            b.setFixedWidth(34)
            bar.addWidget(b)
        self.address = QLineEdit(placeholderText="Type a URL and press Enter")
        bar.addWidget(self.address, 1)
        v.addLayout(bar)
        self.notice = QLabel("")
        self.notice.setWordWrap(True)
        self.notice.setStyleSheet("background:#fff3cd;color:#664d03;padding:6px;")
        self.notice.hide()
        v.addWidget(self.notice)
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        v.addWidget(self.tabs, 1)
        self.back_btn.clicked.connect(lambda: self._cur() and self._cur().back())
        self.fwd_btn.clicked.connect(lambda: self._cur() and self._cur().forward())
        self.reload_btn.clicked.connect(lambda: self._cur() and self._cur().reload())
        self.address.returnPressed.connect(self._go)
        self.tabs.currentChanged.connect(lambda _i: self._sync_address())
        self._call.connect(lambda fn: fn(), Qt.QueuedConnection)
        self._ticker = QTimer(self, interval=1000)
        self._ticker.timeout.connect(self._tick)
        self._ticker.start()
        self._new_tab("Start").setHtml(
            "<h3>Built-in browser</h3><p>Scans and job pulls open pages here. If Workday shows a "
            "security check, complete it in its tab and the app continues.</p>")

    # ---- plain browsing ----
    def _cur(self) -> _Tab | None:
        w = self.tabs.currentWidget()
        return w if isinstance(w, _Tab) else None

    def _go(self):
        text = self.address.text().strip()
        if text and self._cur():
            self._cur().setUrl(QUrl.fromUserInput(text))

    def _sync_address(self):
        t = self._cur()
        self.address.setText(t.url().toString() if t else "")

    def _new_tab(self, label: str) -> _Tab:
        tab = _Tab(self.profile, label, self)
        tab.urlChanged.connect(lambda _u, t=tab: t is self._cur() and self._sync_address())
        tab.titleChanged.connect(lambda title, t=tab: self._set_tab_text(t, title))
        self.tabs.addTab(tab, label)
        return tab

    def _set_tab_text(self, tab: _Tab, title: str):
        i = self.tabs.indexOf(tab)
        if i >= 0:
            self.tabs.setTabText(i, f"{tab.label}: {title[:24]}" if title else tab.label)

    def open_url(self, url: str):
        """Show a URL to the person in a "View" tab (never one the engine is using)."""
        tab = getattr(self, "_view_tab", None)
        if tab is None or self.tabs.indexOf(tab) < 0:
            tab = self._view_tab = self._new_tab("View")
        tab.setUrl(QUrl(url))
        self.tabs.setCurrentWidget(tab)

    def set_timeout(self, seconds: float):
        self._timeout_s = seconds

    # ---- company pages ----
    def load_page(self, url: str, fut: concurrent.futures.Future):
        self._site_queue.append((url, fut))
        self._pump_sites()

    def _pump_sites(self):
        while self._site_queue:
            tab = next((t for t in self._site_pool if not t.busy), None)
            if tab is None and len(self._site_pool) < self.site_tabs:
                tab = self._new_tab(f"Site {len(self._site_pool) + 1}")
                self._site_pool.append(tab)
            if tab is None:
                return
            url, fut = self._site_queue.popleft()
            if fut.done():
                continue
            self._load_into(tab, url, fut)

    def _load_into(self, tab: _Tab, url: str, fut: concurrent.futures.Future):
        tab.busy = True
        tab.recorder.reset()
        tab.load_error = ""
        start = time.monotonic()
        state = {"finished_at": None}

        def on_finished(_ok):
            state["finished_at"] = state["finished_at"] or time.monotonic()

        tab.loadFinished.connect(on_finished)
        tab.setUrl(QUrl(url))
        timer = QTimer(tab, interval=250)

        def check():
            now = time.monotonic()
            done_at = state["finished_at"]
            timed_out = now - start > self._timeout_s + SETTLE_MAX_S
            settled = done_at is not None and (now - tab.recorder.last > SETTLE_QUIET_S or now - done_at > SETTLE_MAX_S)
            if not (settled or timed_out or self._closed or fut.done()):
                return
            timer.stop()
            timer.deleteLater()
            try:
                tab.loadFinished.disconnect(on_finished)
            except (RuntimeError, TypeError):
                pass
            if done_at is None and not tab.recorder.urls:
                self._finish_site(tab, fut, Page(url=url, error=tab.load_error or "timeout"))
                return
            tab.page().runJavaScript("document.documentElement ? document.documentElement.outerHTML : ''", 0,
                                     lambda html: self._finish_site(tab, fut, self._page(tab, url, html)))

        timer.timeout.connect(check)
        timer.start()

    @staticmethod
    def _page(tab: _Tab, url: str, html) -> Page:
        final = tab.url().toString()
        page = Page(url=url, final_url=final, history=list(dict.fromkeys(tab.recorder.main_frame + tab.recorder.urls)),
                    text=html if isinstance(html, str) else "")
        m = re.match(r"HTTP (\d+)", tab.load_error)
        if tab.load_error and not m:
            page.error, page.text = tab.load_error, ""  # Chromium's own error page, not the site's
        else:
            page.status = int(m.group(1)) if m else 200
        return page

    def _finish_site(self, tab: _Tab, fut, page: Page):
        tab.busy = False
        if not fut.done():
            fut.set_result(page)
        self._pump_sites()

    # ---- Workday API ----
    def workday_fetch(self, method: str, url: str, body: str | None, fut: concurrent.futures.Future):
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        host = self._hosts.get(origin)
        if host is None:
            m = _WD_API.match(parts.path)
            start = origin + (f"/{m.group(1)}" if m else "/")
            tab = self._new_tab(parts.hostname.split(".")[0] if parts.hostname else "Workday")
            host = self._hosts[origin] = _WorkdayHost(origin, tab)
            tab.loadFinished.connect(lambda _ok, h=host: self._host_loaded(h))
            tab.setUrl(QUrl(start))
        host.pending.append((method, url, body, fut))
        if host.state == "ready":
            self._drain(host)

    def _host_loaded(self, host: _WorkdayHost):
        host.tab.page().runJavaScript("document.title + ' ' + (document.body ? document.body.innerHTML.slice(0, 5000) : '')",
                                      0, lambda text, h=host: self._host_checked(h, text or ""))

    def _host_checked(self, host: _WorkdayHost, text: str):
        if not host.tab.url().toString().startswith(host.origin):
            host.state = "loading"  # the person browsed away in this tab: go back so fetches stay same-origin
            host.tab.setUrl(QUrl(host.origin + "/"))
            return
        if _CHALLENGE.search(text):
            self._enter_challenge(host)
            return
        if host.state == "challenge":
            self._show_notice("")
        host.state = "ready"
        self._drain(host)

    def _enter_challenge(self, host: _WorkdayHost):
        if host.state != "challenge":
            host.state = "challenge"
            host.challenge_since = time.monotonic()
            self.tabs.setCurrentWidget(host.tab)
            msg = (f"Workday ({urlsplit(host.origin).hostname}) is showing a security check. Complete it in the "
                   f"Browser tab; the app continues automatically once it is gone.")
            self._show_notice(msg)
            self.attention.emit(msg)

    def _show_notice(self, msg: str):
        self.notice.setText(msg)
        self.notice.setVisible(bool(msg))

    def _drain(self, host: _WorkdayHost):
        while host.pending and host.state == "ready":
            method, url, body, fut = host.pending.popleft()
            if not fut.done():
                self._run_fetch(host, method, url, body, fut)

    def _run_fetch(self, host: _WorkdayHost, method: str, url: str, body: str | None, fut):
        rid = f"r{next(self._ids)}"
        opts = {"method": method, "credentials": "include",
                "headers": {"Accept": "application/json", **({"Content-Type": "application/json"} if body else {})}}
        if body is not None:
            opts["body"] = body
        js = ("(function(){window.__wds=window.__wds||{};window.__wds[%s]=null;"
              "fetch(%s,%s).then(function(r){return r.text().then(function(t){window.__wds[%s]="
              "{s:r.status,t:t,u:r.url,c:r.headers.get('cf-mitigated')||'',ct:r.headers.get('content-type')||''};});})"
              ".catch(function(e){window.__wds[%s]={e:String(e)};});})();"
              % (jsonlib.dumps(rid), jsonlib.dumps(url), jsonlib.dumps(opts), jsonlib.dumps(rid), jsonlib.dumps(rid)))
        page = host.tab.page()
        page.runJavaScript(js, 0)
        started = time.monotonic()
        timer = QTimer(host.tab, interval=200)
        poll = ("(function(){var r=window.__wds&&window.__wds[%s];if(!r)return '';delete window.__wds[%s];"
                "return JSON.stringify(r);})()" % (jsonlib.dumps(rid), jsonlib.dumps(rid)))

        def got(result):
            if fut.done():
                timer.stop()
                return
            if not result:
                if time.monotonic() - started > FETCH_TIMEOUT_S or self._closed:
                    timer.stop()
                    fut.set_exception(httpx.ReadTimeout("timeout"))
                return
            timer.stop()
            timer.deleteLater()
            data = jsonlib.loads(result)
            if "e" in data:
                # A navigation (e.g. the check reloading the page) aborts fetches: retry once ready again.
                if host.state != "ready" or "abort" in data["e"].lower():
                    host.pending.appendleft((method, url, body, fut))
                    return
                fut.set_exception(httpx.ConnectError(data["e"]))
                return
            if data.get("c", "").lower() == "challenge" and data["s"] in (403, 429, 503):
                # Reload the site page so the check shows in the tab, and retry once it is passed.
                host.pending.appendleft((method, url, body, fut))
                if host.state == "ready":
                    host.state = "loading"
                    host.tab.reload()
                return
            headers = {"content-type": data.get("ct") or "application/json"}
            if data.get("c"):
                headers["cf-mitigated"] = data["c"]
            fut.set_result(httpx.Response(data["s"], headers=headers, content=data.get("t", "").encode("utf-8"),
                                          request=httpx.Request(method, data.get("u") or url)))

        timer.timeout.connect(lambda: page.runJavaScript(poll, 0, got))
        timer.start()

    def _tick(self):
        """Watch tabs that show a security check; give up on one left unanswered too long."""
        for host in self._hosts.values():
            if host.state != "challenge":
                continue
            if time.monotonic() - host.challenge_since > CHALLENGE_WAIT_S:
                while host.pending:
                    method, url, _b, fut = host.pending.popleft()
                    if not fut.done():
                        fut.set_result(httpx.Response(403, headers={"cf-mitigated": "challenge"},
                                                      request=httpx.Request(method, url)))
                host.challenge_since = time.monotonic()
                continue
            self._host_loaded(host)

    def abort_all(self):
        """Fail everything outstanding (app is closing)."""
        self._closed = True
        err = BrowserClosed("browser closed")
        for _u, fut in self._site_queue:
            if not fut.done():
                fut.set_exception(err)
        for host in self._hosts.values():
            for *_x, fut in host.pending:
                if not fut.done():
                    fut.set_exception(err)

    def shutdown(self):
        """Delete pages before their profile (Qt WebEngine warns, and can crash, otherwise)."""
        self.abort_all()
        self._ticker.stop()
        while self.tabs.count():
            tab = self.tabs.widget(0)
            self.tabs.removeTab(0)
            if isinstance(tab, _Tab):
                page = tab.page()
                page.deleteLater()
            tab.deleteLater()
        self._site_pool.clear()
        self._hosts.clear()

    def reset_closed(self):
        self._closed = False


# --------------------------------------------------------------------------------------------
# Worker-thread side
# --------------------------------------------------------------------------------------------
class BrowserClient:
    """What the engine uses instead of an httpx client when the built-in browser is available.
    Safe to call from any thread with its own asyncio loop."""

    is_browser = True

    def __init__(self, widget: BrowserWidget):
        self._w = widget

    def _submit(self, fn: Callable[[concurrent.futures.Future], None]) -> asyncio.Future:
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._w._call.emit(lambda: fn(fut))
        return asyncio.wrap_future(fut)

    async def load_page(self, url: str) -> Page:
        try:
            return await self._submit(lambda f: self._w.load_page(url, f))
        except BrowserClosed as e:
            return Page(url=url, error=str(e))

    async def request(self, method: str, url: str, *, json=None, headers=None, **_kw) -> httpx.Response:
        body = jsonlib.dumps(json) if json is not None else None
        try:
            return await self._submit(lambda f: self._w.workday_fetch(method.upper(), url, body, f))
        except BrowserClosed as e:
            raise httpx.ConnectError(str(e)) from e

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False
