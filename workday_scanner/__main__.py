"""Entry point: `python -m workday_scanner` launches the GUI."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _setup_bundled_browser() -> None:
    """In the packaged app Chromium ships next to the executable in ms-playwright/."""
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).parent
        for cand in (base / "ms-playwright", Path(getattr(sys, "_MEIPASS", base)) / "ms-playwright"):
            if cand.is_dir():
                os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(cand))
                break


def main() -> int:
    _setup_bundled_browser()
    from PySide6 import QtWebEngineWidgets  # noqa: F401  (must be imported before QApplication exists)
    from PySide6.QtWidgets import QApplication

    from .gui.main_window import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("Workday Scanner")
    app.setOrganizationName("WorkdayScanner")
    db = os.environ.get("WDS_DB")
    win = MainWindow(db)
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
