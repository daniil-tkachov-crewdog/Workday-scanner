"""User-tunable settings shared by the GUI, CLI and engine."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

from . import __version__

# Identity used for Workday's public jobs API. Deliberately honest: we are a small desktop tool,
# not a browser, and claiming to be Chrome from a non-browser HTTP stack looks like a bot.
WORKDAY_USER_AGENT = f"WorkdayScanner/{__version__} (desktop job-site checker)"

# Used only for fetching company careers pages, as the spec asks for a normal desktop browser UA.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass
class Settings:
    concurrency: int = 5          # domains (or companies, when pulling jobs) processed at once
    rate_per_host: float = 2.0    # max requests per second to any single company website host
    workday_rate: float = 0.25    # max requests per second per Workday data centre (wd1, wd5, ...)
    pause_on_check_s: float = 900.0  # pause after a Workday security check before continuing
    max_pauses: int = 3           # pauses per data centre per run before giving up on it
    timeout: float = 15.0         # seconds per HTTP request
    browser_fallback: bool = True
    browser_concurrency: int = 2
    max_retries: int = 4          # retries on 429/5xx/network errors for Workday API calls


def app_data_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    d = base / "WorkdayScanner"
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_db_path() -> Path:
    return app_data_dir() / "workday_scanner.sqlite3"
