"""可注入的毫秒时钟。

生产环境使用单调时钟（不受系统时间回拨影响）；
测试与确定性演练使用 :class:`FakeClock` 直接驱动时间线。
"""

from __future__ import annotations

import time
from typing import Protocol


class Clock(Protocol):
    """返回单调时间的毫秒值（任意纪元，引擎只使用差值）。"""

    def now_ms(self) -> int: ...


class SystemClock:
    """基于 :func:`time.monotonic_ns` 的整数毫秒时钟。"""

    __slots__ = ()

    def now_ms(self) -> int:
        return time.monotonic_ns() // 1_000_000


class FakeClock:
    """测试用虚拟时钟：手动设定/推进，返回整数毫秒。"""

    __slots__ = ("_t",)

    def __init__(self, value: int = 0) -> None:
        self._t = int(value)

    def now_ms(self) -> int:
        return self._t

    def set(self, value: int) -> None:
        self._t = int(value)

    def advance(self, delta_ms: int) -> int:
        self._t += int(delta_ms)
        return self._t
