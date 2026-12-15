"""可注入时钟：审批、豁免过期、投递退避、租约回收都依赖它，测试里必须能"时间旅行"。"""

from __future__ import annotations

import threading
import time


class Clock:
    """墙钟（秒，float）。生产实现直接用 time.time()。"""

    def now(self) -> float:  # pragma: no cover - 一行
        return time.time()


class ManualClock(Clock):
    """测试/演练用时钟：不自动走，必须显式 advance()。"""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self._t = float(start)
        self._lock = threading.Lock()

    def now(self) -> float:
        with self._lock:
            return self._t

    def advance(self, seconds: float) -> float:
        with self._lock:
            self._t += float(seconds)
            return self._t

    def set(self, ts: float) -> None:
        with self._lock:
            self._t = float(ts)
