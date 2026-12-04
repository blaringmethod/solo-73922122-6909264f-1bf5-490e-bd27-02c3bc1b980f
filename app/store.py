"""场次注册表：内存保存全部场次，并维护“当前单场”供快捷路由使用。

单场计时 API 的主用法是 ``/api/match/*``（操作最近开场的一场）；
``/api/sessions/*`` 提供带 session_id 的多场资源路由，便于演练与集成。

注意：状态保存在进程内存中，因此容器必须以单 worker 运行
（见 docker-compose.yml 的 CMD）。重启会清空场次；如需持久化/多副本，
应在此层替换为 Redis/数据库实现，引擎本身不依赖存储。
"""

from __future__ import annotations

import threading
from typing import Optional

from .clock import Clock, SystemClock
from .engine import DebateEngine, SessionNotFoundError


class SessionRegistry:
    def __init__(self, clock: Optional[Clock] = None) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, DebateEngine] = {}
        self._current_id: Optional[str] = None
        self._clock: Clock = clock or SystemClock()

    def create(
        self,
        quota_a_ms: int = 600_000,
        quota_b_ms: int = 600_000,
        name: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> DebateEngine:
        with self._lock:
            engine = DebateEngine(
                quota_a_ms=quota_a_ms,
                quota_b_ms=quota_b_ms,
                clock=self._clock,
                session_id=session_id,
                name=name,
            )
            self._sessions[engine.session_id] = engine
            self._current_id = engine.session_id
            return engine

    def get(self, session_id: str) -> DebateEngine:
        with self._lock:
            engine = self._sessions.get(session_id)
        if engine is None:
            raise SessionNotFoundError(f"场次 {session_id!r} 不存在，请先 POST /api/sessions 或 /api/match/start")
        return engine

    def current(self) -> DebateEngine:
        with self._lock:
            sid = self._current_id
            engine = self._sessions.get(sid) if sid else None
        if engine is None:
            raise SessionNotFoundError(
                "当前还没有场次，请先 POST /api/match/start 开场（或 POST /api/sessions）"
            )
        return engine

    def list(self) -> list[DebateEngine]:
        with self._lock:
            return list(self._sessions.values())
