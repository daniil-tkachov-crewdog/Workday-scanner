"""Main window: Scan tab (find Workday sites) and Jobs tab (pull and browse jobs)."""

from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSettings, Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem,
    QTabWidget, QTextBrowser, QTableView, QVBoxLayout, QWidget,
)

from .. import __version__, export
from ..domains import load_file, parse_text
from ..engine import Engine
from ..settings import Settings, default_db_path
from ..store import Store
from .web import BrowserClient, BrowserWidget
from .worker import AsyncCall, EngineThread

SCAN_COLS = [("domain", "Domain"), ("found", "Found"), ("tenant", "Tenant"), ("wd", "wdN"), ("site", "Site"),
             ("primary", "Primary"), ("careers_url", "Careers URL"), ("api_url", "API URL"),
             ("total", "Jobs"), ("method", "Method"), ("error", "Error")]
JOB_COLS = [("domain", "Company"), ("title", "Title"), ("location", "Location"), ("posted_on", "Posted"),
            ("req_id", "Req ID"), ("time_type", "Time type"), ("remote_type", "Remote"), ("url", "URL"),
            ("first_seen", "First seen"), ("last_seen", "Last seen"), ("status", "Status")]


class JobsModel(QAbstractTableModel):
    """Read-only job table. Filtering (company + free text) and sorting are done in Python on the row
    list, so tens of thousands of jobs load and sort in a fraction of a second."""

    def __init__(self):
        super().__init__()
        self.all_rows: list[dict] = []
        self.rows: list[dict] = []   # visible rows, filtered and sorted
        self.company = ""
        self.text = ""
        self.sort_col, self.sort_order = -1, Qt.AscendingOrder

    def set_rows(self, rows: list[dict]):
        self.all_rows = rows
        self._rebuild()

    def set_filters(self, company: str, text: str):
        self.company, self.text = company, text.strip().lower()
        self._rebuild()

    def sort(self, column, order=Qt.AscendingOrder):
        self.sort_col, self.sort_order = column, order
        self._rebuild()

    def _rebuild(self):
        rows = self.all_rows
        if self.company:
            rows = [r for r in rows if r.get("domain") == self.company]
        if self.text:
            t = self.text
            rows = [r for r in rows if any(t in str(r.get(k) or "").lower() for k, _ in JOB_COLS)]
        if 0 <= self.sort_col < len(JOB_COLS):
            k = JOB_COLS[self.sort_col][0]
            rows = sorted(rows, key=lambda r: str(r.get(k) or "").lower(),
                          reverse=self.sort_order == Qt.DescendingOrder)
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(JOB_COLS)

    def data(self, index, role=Qt.DisplayRole):
        if role == Qt.DisplayRole:
            v = self.rows[index.row()].get(JOB_COLS[index.column()][0])
            return "" if v is None else str(v)
        return None

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return JOB_COLS[section][1]
        return None


class NumItem(QTableWidgetItem):
    def __lt__(self, other):
        try:
            return float(self.text() or -1) < float(other.text() or -1)
        except ValueError:
            return super().__lt__(other)


def load_settings() -> Settings:
    q = QSettings("WorkdayScanner", "WorkdayScanner")
    d = Settings()
    return Settings(
        concurrency=int(q.value("concurrency", d.concurrency)),
        rate_per_host=float(q.value("rate_per_host", d.rate_per_host)),
        workday_rate=float(q.value("workday_rate_v2", d.workday_rate)),
        timeout=float(q.value("timeout", d.timeout)),
        browser_fallback=str(q.value("browser_fallback", d.browser_fallback)).lower() in ("true", "1"),
    )


def save_settings(s: Settings) -> None:
    q = QSettings("WorkdayScanner", "WorkdayScanner")
    q.setValue("concurrency", s.concurrency)
    q.setValue("rate_per_host", s.rate_per_host)
    q.setValue("workday_rate_v2", s.workday_rate)
    q.setValue("timeout", s.timeout)
    q.setValue("browser_fallback", s.browser_fallback)


class SettingsDialog(QDialog):
    def __init__(self, s: Settings, parent=None, web: BrowserClient | None = None):
        super().__init__(parent)
        self.web = web
        self.setWindowTitle("Settings")
        f = QFormLayout(self)
        self.conc = QSpinBox(minimum=1, maximum=50, value=s.concurrency)
        self.rate = QDoubleSpinBox(minimum=0.1, maximum=20, singleStep=0.5, value=s.rate_per_host, decimals=1)
        self.wd_rate = QDoubleSpinBox(minimum=0.05, maximum=2, singleStep=0.05, value=s.workday_rate, decimals=2)
        self.wd_rate.setToolTip("Default 0.25 = one request every 4 s. Higher is faster but Workday may "
                                "show its security check, which makes the app pause for 15 minutes.")
        self.timeout = QSpinBox(minimum=5, maximum=120, value=int(s.timeout))
        self.browser = QCheckBox("Use headless browser when plain HTML finds nothing")
        self.browser.setChecked(s.browser_fallback)
        f.addRow("Concurrent domains/companies", self.conc)
        f.addRow("Requests/sec per company website", self.rate)
        f.addRow("Requests/sec per Workday data centre", self.wd_rate)
        f.addRow("Request timeout (s)", self.timeout)
        if web is None:
            f.addRow(self.browser)
        else:
            self.browser.setVisible(False)  # everything already runs in the built-in browser
        self.test_btn = test = QPushButton("Test Workday connection")
        test.clicked.connect(self._test_connection)
        f.addRow(test)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        f.addRow(bb)

    def _test_connection(self):
        from ..diagnose import run_diagnose, summary
        settings, web = self.result_settings(), self.web
        call = AsyncCall(lambda: run_diagnose(settings, web), self)
        self.test_btn.setEnabled(False)
        self.test_btn.setText("Testing… (see the Browser tab)")

        def finish(text):
            self.test_btn.setEnabled(True)
            self.test_btn.setText("Test Workday connection")
            QMessageBox.information(self, "Workday connection", text)

        call.done.connect(lambda res: finish(summary(res)))
        call.failed.connect(lambda msg: finish(f"Test failed: {msg}"))
        self._call = call
        call.start()

    def result_settings(self) -> Settings:
        return Settings(concurrency=self.conc.value(), rate_per_host=self.rate.value(),
                        workday_rate=self.wd_rate.value(),
                        timeout=float(self.timeout.value()), browser_fallback=self.browser.isChecked())


class MainWindow(QMainWindow):
    def __init__(self, db_path=None):
        super().__init__()
        self.setWindowTitle(f"Workday Scanner {__version__}")
        self.resize(1300, 820)
        self.store = Store(db_path or default_db_path())
        self.settings = load_settings()
        self.thread: EngineThread | None = None
        self.scan_domains: list[str] | None = None  # rows shown in the scan table (None = all history)
        self._refresh_timer = QTimer(self, interval=700, singleShot=True)
        self._refresh_timer.timeout.connect(self._refresh_current)

        tabs = QTabWidget()
        tabs.addTab(self._build_scan_tab(), "1. Scan domains")
        tabs.addTab(self._build_jobs_tab(), "2. Jobs")
        self.browser = BrowserWidget(self)
        self.browser.set_timeout(self.settings.timeout)
        self.web = BrowserClient(self.browser)
        self.browser.attention.connect(self._browser_attention)
        tabs.addTab(self.browser, "3. Browser")
        self.tabs = tabs
        self.setCentralWidget(tabs)
        settings_btn = QPushButton("Settings…")
        settings_btn.clicked.connect(self._open_settings)
        tabs.setCornerWidget(settings_btn)
        self.statusBar().showMessage(f"Database: {self.store.path}")
        self.refresh_scan_table()
        self.refresh_companies()
        self.refresh_jobs()

    # ---------------- Scan tab ----------------
    def _build_scan_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        top = QHBoxLayout()
        self.input = QPlainTextEdit()
        self.input.setPlaceholderText("Paste domains or URLs, one per line (acme.com, https://www.acme.com/careers …)")
        self.input.setMaximumHeight(130)
        top.addWidget(self.input, 1)
        side = QVBoxLayout()
        b = QPushButton("Import CSV/TXT…")
        b.clicked.connect(self._import_file)
        side.addWidget(b)
        b = QPushButton("Clear")
        b.clicked.connect(self.input.clear)
        side.addWidget(b)
        self.input_count = QLabel("0 domains")
        side.addWidget(self.input_count)
        side.addStretch()
        top.addLayout(side)
        self.input.textChanged.connect(lambda: self.input_count.setText(f"{len(parse_text(self.input.toPlainText()))} domains"))
        v.addLayout(top)

        row = QHBoxLayout()
        row.addWidget(QLabel("Concurrency"))
        self.conc_spin = QSpinBox(minimum=1, maximum=50, value=self.settings.concurrency)
        row.addWidget(self.conc_spin)
        self.recheck = QCheckBox("Re-check already scanned domains")
        row.addWidget(self.recheck)
        self.start_btn = QPushButton("Start scan")
        self.start_btn.clicked.connect(self.start_scan)
        self.pause_btn = QPushButton("Pause")
        self.pause_btn.clicked.connect(self.toggle_pause)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.clicked.connect(self.stop)
        self.retry_btn = QPushButton("Retry failed")
        self.retry_btn.clicked.connect(self.retry_failed)
        self.export_scan_btn = QPushButton("Export CSV…")
        self.export_scan_btn.clicked.connect(self.export_scan)
        self.show_all = QCheckBox("Show all history")
        self.show_all.toggled.connect(lambda on: (setattr(self, "scan_domains", None) if on else None,
                                                  self.refresh_scan_table()))
        for x in (self.start_btn, self.pause_btn, self.stop_btn, self.retry_btn):
            row.addWidget(x)
        row.addStretch()
        row.addWidget(self.show_all)
        row.addWidget(self.export_scan_btn)
        v.addLayout(row)

        prow = QHBoxLayout()
        self.scan_progress = QProgressBar()
        self.scan_label = QLabel("Idle")
        prow.addWidget(self.scan_progress, 1)
        prow.addWidget(self.scan_label)
        v.addLayout(prow)

        split = QSplitter(Qt.Vertical)
        self.scan_table = QTableWidget(0, len(SCAN_COLS))
        self.scan_table.setHorizontalHeaderLabels([h for _, h in SCAN_COLS])
        self.scan_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.scan_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.scan_table.setSortingEnabled(True)
        self.scan_table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.scan_table.horizontalHeader().setStretchLastSection(True)
        self.scan_table.cellDoubleClicked.connect(self._open_scan_url)
        self.scan_table.setToolTip("Double-click a row to open its careers URL")
        split.addWidget(self.scan_table)
        self.scan_log = QPlainTextEdit(readOnly=True)
        self.scan_log.setMaximumBlockCount(5000)
        split.addWidget(self.scan_log)
        split.setSizes([520, 140])
        v.addWidget(split, 1)
        self._set_running(False)
        return w

    def _import_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import domains", "", "Domain lists (*.csv *.txt *.tsv);;All files (*)")
        if not path:
            return
        try:
            domains = load_file(path)
        except Exception as e:
            QMessageBox.warning(self, "Import failed", str(e))
            return
        existing = self.input.toPlainText().strip()
        self.input.setPlainText((existing + "\n" if existing else "") + "\n".join(domains))
        self._log(f"Imported {len(domains)} domains from {path}")

    def start_scan(self, domains: list[str] | None = None, recheck: bool | None = None):
        if domains is None or isinstance(domains, bool):
            domains = parse_text(self.input.toPlainText())
        if not domains:
            QMessageBox.information(self, "No domains", "Paste or import at least one valid domain.")
            return
        recheck = self.recheck.isChecked() if recheck is None else recheck
        self.settings.concurrency = self.conc_spin.value()
        self.scan_domains = domains
        self.show_all.setChecked(False)
        self.refresh_scan_table()
        self._log(f"Scanning {len(domains)} domains (concurrency {self.settings.concurrency})…")
        self._run(lambda e: e.scan(domains, recheck), self.scan_progress, self.scan_label)

    def retry_failed(self):
        failed = Engine(self.store).failed_domains()
        if self.scan_domains:
            failed = [d for d in self.scan_domains if d in set(failed)]
        if not failed:
            QMessageBox.information(self, "Retry failed", "No failed domains.")
            return
        self.start_scan(failed, recheck=True)

    def refresh_scan_table(self):
        rows = self.store.scan_rows(self.scan_domains)
        if self.scan_domains:
            have = {r["domain"] for r in rows}
            rows += [{"domain": d, "found": "…", "error": ""} for d in self.scan_domains if d not in have]
        t = self.scan_table
        t.setSortingEnabled(False)
        t.setRowCount(len(rows))
        for i, r in enumerate(rows):
            for j, (k, _) in enumerate(SCAN_COLS):
                val = r.get(k)
                item = NumItem("" if val is None else str(val)) if k == "total" else QTableWidgetItem("" if val is None else str(val))
                if k == "found" and val == "yes":
                    item.setForeground(Qt.darkGreen)
                elif k == "found" and val == "yes (unverified)":
                    item.setForeground(Qt.darkYellow)
                if k == "error" and val:
                    item.setToolTip(str(val))
                t.setItem(i, j, item)
        t.setSortingEnabled(True)
        if rows and t.columnWidth(0) < 120:
            t.resizeColumnsToContents()
            for c in (6, 7):
                t.setColumnWidth(c, min(t.columnWidth(c), 320))

    def _open_scan_url(self, row, _col):
        url = self.scan_table.item(row, 6).text() if self.scan_table.item(row, 6) else ""
        if url:
            self._open_in_browser(url)

    def export_scan(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export companies", f"workday_companies_{datetime.now():%Y%m%d}.csv", "CSV (*.csv)")
        if path:
            n = export.export_companies(path, self.store.scan_rows(self.scan_domains))
            self._log(f"Exported {n} rows to {path}")

    # ---------------- Jobs tab ----------------
    def _build_jobs_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        row = QHBoxLayout()
        self.pull_checked_btn = QPushButton("Pull jobs for ticked companies")
        self.pull_checked_btn.clicked.connect(lambda: self.start_pull(self._checked_companies()))
        self.pull_all_btn = QPushButton("Pull jobs for all found")
        self.pull_all_btn.clicked.connect(lambda: self.start_pull(self.store.found_domains()))
        self.stop_pull_btn = QPushButton("Stop")
        self.stop_pull_btn.clicked.connect(self.stop)
        self.export_jobs_btn = QPushButton("Export CSV…")
        self.export_jobs_btn.clicked.connect(self.export_jobs)
        for x in (self.pull_checked_btn, self.pull_all_btn, self.stop_pull_btn):
            row.addWidget(x)
        row.addStretch()
        row.addWidget(self.export_jobs_btn)
        v.addLayout(row)
        prow = QHBoxLayout()
        self.pull_progress = QProgressBar()
        self.pull_label = QLabel("Idle")
        prow.addWidget(self.pull_progress, 1)
        prow.addWidget(self.pull_label)
        v.addLayout(prow)

        split = QSplitter(Qt.Horizontal)
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.addWidget(QLabel("Companies with Workday (tick to pull, click to filter)"))
        self.company_list = QListWidget()
        self.company_list.currentItemChanged.connect(lambda *_: self._apply_job_filter())
        lv.addWidget(self.company_list, 1)
        hb = QHBoxLayout()
        for label, state in (("Tick all", Qt.Checked), ("Untick all", Qt.Unchecked)):
            b = QPushButton(label)
            b.clicked.connect(lambda _=False, s=state: self._tick_all(s))
            hb.addWidget(b)
        b = QPushButton("Show all")
        b.clicked.connect(lambda: (self.company_list.setCurrentItem(None), self._apply_job_filter()))
        hb.addWidget(b)
        lv.addLayout(hb)
        split.addWidget(left)

        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        frow = QHBoxLayout()
        self.job_search = QLineEdit(placeholderText="Search title, location, req ID…")
        self.job_search.textChanged.connect(self._apply_job_filter)
        self.show_closed = QCheckBox("Show closed jobs")
        self.show_closed.toggled.connect(self.refresh_jobs)
        self.job_count = QLabel("")
        frow.addWidget(self.job_search, 1)
        frow.addWidget(self.show_closed)
        frow.addWidget(self.job_count)
        rv.addLayout(frow)
        vsplit = QSplitter(Qt.Vertical)
        self.job_model = JobsModel()
        self.job_view = QTableView()
        self.job_view.setModel(self.job_model)
        self.job_view.setSortingEnabled(True)
        self.job_view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.job_view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.job_view.horizontalHeader().setStretchLastSection(True)
        self.job_view.doubleClicked.connect(self._open_job)
        self.job_view.selectionModel().currentRowChanged.connect(self._show_job)
        self.job_view.setToolTip("Double-click to open the job posting")
        vsplit.addWidget(self.job_view)
        self.job_desc = QTextBrowser(openExternalLinks=True)
        vsplit.addWidget(self.job_desc)
        vsplit.setSizes([480, 200])
        rv.addWidget(vsplit, 1)
        split.addWidget(right)
        split.setSizes([260, 1040])
        v.addWidget(split, 1)
        self.pull_log = QPlainTextEdit(readOnly=True)
        self.pull_log.setMaximumBlockCount(5000)
        self.pull_log.setMaximumHeight(110)
        v.addWidget(self.pull_log)
        return w

    def refresh_companies(self):
        checked = set(self._checked_companies())
        current = self.company_list.currentItem().data(Qt.UserRole) if self.company_list.currentItem() else None
        counts = self.store.job_counts()
        self.company_list.blockSignals(True)
        self.company_list.clear()
        for d in self.store.found_domains():
            site = self.store.primary_site(d) or {}
            it = QListWidgetItem(f"{d}  ({counts.get(d, 0)} pulled / {site.get('total') or 0} listed)")
            it.setData(Qt.UserRole, d)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if d in checked else Qt.Unchecked)
            self.company_list.addItem(it)
            if d == current:
                self.company_list.setCurrentItem(it)
        self.company_list.blockSignals(False)

    def _checked_companies(self) -> list[str]:
        out = []
        for i in range(self.company_list.count()):
            it = self.company_list.item(i)
            if it.checkState() == Qt.Checked:
                out.append(it.data(Qt.UserRole))
        return out

    def _tick_all(self, state):
        for i in range(self.company_list.count()):
            self.company_list.item(i).setCheckState(state)

    def refresh_jobs(self):
        rows = self.store.job_rows(self.show_closed.isChecked())
        self._job_rows = rows
        self.job_model.set_rows(rows)
        if rows and self.job_view.columnWidth(1) < 150:
            self.job_view.resizeColumnsToContents()
            for c in range(len(JOB_COLS)):
                self.job_view.setColumnWidth(c, min(self.job_view.columnWidth(c), 300))
        self._apply_job_filter()

    def _apply_job_filter(self):
        cur = self.company_list.currentItem()
        self.job_model.set_filters(cur.data(Qt.UserRole) if cur else "", self.job_search.text())
        self.job_count.setText(f"{self.job_model.rowCount()} jobs")

    def _row_for(self, proxy_index):
        if not proxy_index.isValid():
            return None
        i = proxy_index.row()
        return self.job_model.rows[i] if 0 <= i < len(self.job_model.rows) else None

    def _open_job(self, index):
        r = self._row_for(index)
        if r and r.get("url"):
            self._open_in_browser(r["url"])

    def _show_job(self, current, _prev):
        r = self._row_for(current)
        if not r:
            self.job_desc.clear()
            return
        meta = " · ".join(x for x in (r.get("location"), r.get("time_type"), r.get("remote_type"),
                                      r.get("start_date"), r.get("req_id")) if x)
        body = r.get("description_html") or "<i>Double-click the job to open the full posting.</i>"
        self.job_desc.setHtml(f"<h3>{r.get('title','')}</h3><p><b>{r.get('domain','')}</b> · {meta}</p>"
                              f"<p><a href='{r.get('url','')}'>{r.get('url','')}</a></p>{body}")

    def start_pull(self, domains: list[str]):
        if not domains:
            QMessageBox.information(self, "Pull jobs", "No companies selected. Tick companies on the left, or scan first.")
            return
        self._log(f"Pulling jobs for {len(domains)} companies…", pull=True)
        self._run(lambda e: e.pull_jobs(domains), self.pull_progress, self.pull_label, pull=True)

    def export_jobs(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export jobs", f"workday_jobs_{datetime.now():%Y%m%d}.csv", "CSV (*.csv)")
        if path:
            cur = self.company_list.currentItem()
            domains = [cur.data(Qt.UserRole)] if cur else None
            n = export.export_jobs(path, self.store.job_rows(self.show_closed.isChecked(), domains))
            self._log(f"Exported {n} jobs to {path}", pull=True)

    # ---------------- shared ----------------
    def _run(self, job, bar: QProgressBar, label: QLabel, pull: bool = False):
        if self.thread and self.thread.isRunning():
            return
        settings = self.settings

        def make_engine(cb, control):
            return Engine(self.store, settings, control, cb, web=self.web)

        t = EngineThread(make_engine, job, self)
        t.progress.connect(lambda d, n: (bar.setMaximum(max(n, 1)), bar.setValue(d), label.setText(f"{d} / {n}")))
        t.log.connect(lambda m: self._log(m, pull))
        t.domain_done.connect(lambda _d: self._refresh_timer.start())
        t.failed.connect(lambda tb: (self._log("Internal error:\n" + tb, pull),
                                     QMessageBox.critical(self, "Error", tb.splitlines()[-1])))
        t.finished.connect(self._on_finished)
        self.thread = t
        self.browser.reset_closed()
        self.browser.set_timeout(settings.timeout)
        self._running_pull = pull
        bar.setValue(0)
        label.setText("Starting…")
        self._set_running(True)
        t.start()

    def _on_finished(self):
        stopped = self.thread.control.stopped if self.thread else False
        self._set_running(False)
        label = self.pull_label if self._running_pull else self.scan_label
        label.setText("Stopped" if stopped else "Done")
        self._refresh_current()

    def _refresh_current(self):
        self.refresh_scan_table()
        self.refresh_companies()
        if getattr(self, "_running_pull", False) or not (self.thread and self.thread.isRunning()):
            self.refresh_jobs()

    def toggle_pause(self):
        if not self.thread:
            return
        c = self.thread.control
        if c.paused:
            c.resume()
            self.pause_btn.setText("Pause")
            self._log("Resumed.")
        else:
            c.pause()
            self.pause_btn.setText("Resume")
            self._log("Paused (requests in flight will finish).")

    def stop(self):
        if self.thread and self.thread.isRunning():
            self.thread.control.stop()
            self._log("Stopping…", getattr(self, "_running_pull", False))

    def _set_running(self, running: bool):
        for b in (self.start_btn, self.retry_btn):
            b.setEnabled(not running)
        for b in getattr(self, "pull_checked_btn", None), getattr(self, "pull_all_btn", None):
            if b:
                b.setEnabled(not running)
        self.pause_btn.setEnabled(running and not getattr(self, "_running_pull", False))
        self.stop_btn.setEnabled(running)
        if hasattr(self, "stop_pull_btn"):
            self.stop_pull_btn.setEnabled(running)
        if not running:
            self.pause_btn.setText("Pause")

    def _log(self, msg: str, pull: bool = False):
        box = self.pull_log if pull else self.scan_log
        box.appendPlainText(f"{datetime.now():%H:%M:%S}  {msg}")

    def _open_in_browser(self, url: str):
        self.browser.open_url(url)
        self.tabs.setCurrentWidget(self.browser)

    def _browser_attention(self, msg: str):
        self.tabs.setCurrentWidget(self.browser)
        self._log(msg, getattr(self, "_running_pull", False))
        self.raise_()
        self.activateWindow()

    def _open_settings(self):
        dlg = SettingsDialog(self.settings, self, self.web)
        if dlg.exec():
            self.settings = dlg.result_settings()
            self.conc_spin.setValue(self.settings.concurrency)
            save_settings(self.settings)

    def closeEvent(self, e):
        if self.thread and self.thread.isRunning():
            self.thread.control.stop()
            self.browser.abort_all()
            self.thread.wait(5000)
        self.settings.concurrency = self.conc_spin.value()
        save_settings(self.settings)
        self.browser.shutdown()
        self.store.close()
        super().closeEvent(e)
