"""Run engine coroutines on a background thread with their own asyncio loop."""

from __future__ import annotations

import asyncio
import traceback
from typing import Awaitable, Callable

from PySide6.QtCore import QThread, Signal

from ..engine import Callbacks, Control, Engine


class EngineThread(QThread):
    progress = Signal(int, int)
    log = Signal(str)
    domain_done = Signal(str)
    failed = Signal(str)

    def __init__(self, make_engine: Callable[[Callbacks, Control], Engine],
                 job: Callable[[Engine], Awaitable[None]], parent=None):
        super().__init__(parent)
        self.control = Control()
        cb = Callbacks(progress=self.progress.emit, log=self.log.emit, domain_done=self.domain_done.emit)
        self.engine = make_engine(cb, self.control)
        self._job = job

    def run(self):
        try:
            asyncio.run(self._job(self.engine))
        except Exception:
            self.failed.emit(traceback.format_exc(limit=5))


class AsyncCall(QThread):
    """Run one coroutine factory on a background thread; emits done(result) or failed(message)."""
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, make_coro: Callable[[], Awaitable[object]], parent=None):
        super().__init__(parent)
        self._make = make_coro

    def run(self):
        try:
            self.done.emit(asyncio.run(self._make()))
        except Exception as e:
            self.failed.emit(str(e) or type(e).__name__)
