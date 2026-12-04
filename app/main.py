"""FastAPI 应用：自由辩论单场计时 API。

启动（容器内）::

    uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1

本地开发::

    pip install -r requirements.txt
    uvicorn app.main:app --reload

交互式文档：http://localhost:8000/docs （Swagger UI）
演示控制台：http://localhost:8000/console
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from fastapi import Body, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware

from .clock import Clock, SystemClock
from .engine import TimerError
from .schemas import (
    FaultReportRequest,
    FaultReportResult,
    MatchCreate,
    MicRequest,
    SessionList,
    Snapshot,
    StopRequest,
)
from .store import SessionRegistry

STATIC_DIR = Path(__file__).resolve().parent / "static"

API_TAGS = [
    {"name": "单场快捷", "description": "围绕“当前这一场”的快捷接口，/docs 演示推荐从这里开始。"},
    {"name": "场次管理", "description": "带 session_id 的场次资源接口，支持多场并存。"},
    {"name": "系统", "description": "健康检查与入口。"},
]


def create_app(clock: Optional[Clock] = None) -> FastAPI:
    """构造应用；测试可注入 :class:`~app.clock.FakeClock` 做确定性驱动。"""

    registry = SessionRegistry(clock=clock or SystemClock())
    app = FastAPI(
        title="自由辩论单场计时 API",
        summary="双方发言额度、交麦/停表、到零自动停表、话筒故障跨段重叠回补",
        version="1.0.0",
        description=(
            "所有时间均为**开场后的整数毫秒偏移**。\n\n"
            "核心语义：\n"
            "1. `POST /api/match/start` 开场并设置双方额度；\n"
            "2. `POST /api/match/mic` 交麦给 A/B，发言方按实际经过扣时；\n"
            "3. 余时扣到 0 自动停表并锁存该方；\n"
            "4. `POST /api/match/faults` 补报故障 `[start_ms, end_ms)`，"
            "只受理已过去时段；故障可跨多次交麦，按各段实扣重叠分别退还双方，"
            "重叠补报通过区间并集只退一次；\n"
            "5. 回补只改余时；到零方拿回时间后必须再次交麦才开表；\n"
            "6. `GET /api/match` 每次返回同一时点、同一份已生效记录的一致快照，"
            "转播端可轮询。"
        ),
        openapi_tags=API_TAGS,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(TimerError)
    async def _timer_error_handler(_request: Request, exc: TimerError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": {"code": exc.code, "message": str(exc)}},
        )

    # ------------------------------------------------------------------ #
    # 系统 / 入口
    # ------------------------------------------------------------------ #
    @app.get("/healthz", tags=["系统"], summary="健康检查（Compose healthcheck 使用）")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "debate-timer", "docs": "/docs"}

    @app.get("/api", tags=["系统"], summary="接口索引")
    def api_index() -> dict[str, object]:
        return {
            "service": "debate-timer",
            "docs": "/docs",
            "console": "/console",
            "canonical": {
                "start": "POST /api/match/start",
                "state": "GET /api/match",
                "mic": "POST /api/match/mic",
                "stop": "POST /api/match/stop",
                "faults": "POST /api/match/faults",
            },
            "session_scoped": {
                "create": "POST /api/sessions",
                "list": "GET /api/sessions",
                "state": "GET /api/sessions/{session_id}",
                "mic": "POST /api/sessions/{session_id}/mic",
                "stop": "POST /api/sessions/{session_id}/stop",
                "faults": "POST /api/sessions/{session_id}/fault-reports",
            },
        }

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse(url="/docs")

    @app.get("/console", include_in_schema=False)
    def console_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "console.html")

    # ------------------------------------------------------------------ #
    # 单场快捷路由（/api/match/*）
    # ------------------------------------------------------------------ #
    @app.post(
        "/api/match/start",
        response_model=Snapshot,
        status_code=201,
        tags=["单场快捷"],
        summary="开场：设置双方发言额度（毫秒）",
    )
    def match_start(body: MatchCreate) -> dict:
        engine = registry.create(
            quota_a_ms=body.quota_a_ms,
            quota_b_ms=body.quota_b_ms,
            name=body.name,
        )
        return engine.snapshot()

    @app.get(
        "/api/match",
        response_model=Snapshot,
        tags=["单场快捷"],
        summary="查询当前场次状态（转播端轮询）",
    )
    def match_state() -> dict:
        return registry.current().snapshot()

    @app.post(
        "/api/match/mic",
        response_model=Snapshot,
        tags=["单场快捷"],
        summary="交麦给 A 或 B（到零回补后须重新交麦才开表）",
    )
    def match_mic(body: MicRequest) -> dict:
        return registry.current().hand_mic(body.side)

    @app.post(
        "/api/match/stop",
        response_model=Snapshot,
        tags=["单场快捷"],
        summary="停表（关闭当前发言段并结算扣时）",
    )
    def match_stop(
        body: StopRequest = Body(default_factory=StopRequest),
    ) -> dict:
        return registry.current().stop(body.reason)

    @app.post(
        "/api/match/faults",
        response_model=FaultReportResult,
        status_code=201,
        tags=["单场快捷"],
        summary="补报话筒故障 [start_ms, end_ms) 并按并集去重退还",
    )
    def match_faults(body: FaultReportRequest) -> dict:
        return registry.current().report_fault(body.start_ms, body.end_ms, body.note)

    # 直觉式别名，便于脚本/转播端集成
    @app.post("/api/start", response_model=Snapshot, status_code=201, include_in_schema=False)
    def alias_start(body: MatchCreate) -> dict:
        return match_start(body)

    @app.get("/api/state", response_model=Snapshot, include_in_schema=False)
    def alias_state() -> dict:
        return match_state()

    @app.post("/api/mic", response_model=Snapshot, include_in_schema=False)
    def alias_mic(body: MicRequest) -> dict:
        return match_mic(body)

    @app.post("/api/stop", response_model=Snapshot, include_in_schema=False)
    def alias_stop(body: StopRequest = Body(default_factory=StopRequest)) -> dict:
        return match_stop(body)

    @app.post("/api/fault", response_model=FaultReportResult, status_code=201, include_in_schema=False)
    def alias_fault(body: FaultReportRequest) -> dict:
        return match_faults(body)

    # ------------------------------------------------------------------ #
    # 场次资源路由（/api/sessions/*）
    # ------------------------------------------------------------------ #
    @app.post(
        "/api/sessions",
        response_model=Snapshot,
        status_code=201,
        tags=["场次管理"],
        summary="创建一场计时（开场）",
    )
    def create_session(body: MatchCreate) -> dict:
        engine = registry.create(
            quota_a_ms=body.quota_a_ms,
            quota_b_ms=body.quota_b_ms,
            name=body.name,
        )
        return engine.snapshot()

    @app.get(
        "/api/sessions",
        response_model=SessionList,
        tags=["场次管理"],
        summary="列出全部场次",
    )
    def list_sessions() -> dict:
        return {"sessions": [engine.snapshot() for engine in registry.list()]}

    @app.get(
        "/api/sessions/{session_id}",
        response_model=Snapshot,
        tags=["场次管理"],
        summary="查询指定场次状态",
    )
    def get_session(session_id: str) -> dict:
        return registry.get(session_id).snapshot()

    @app.post(
        "/api/sessions/{session_id}/mic",
        response_model=Snapshot,
        tags=["场次管理"],
        summary="指定场次交麦",
    )
    def session_mic(session_id: str, body: MicRequest) -> dict:
        return registry.get(session_id).hand_mic(body.side)

    @app.post(
        "/api/sessions/{session_id}/stop",
        response_model=Snapshot,
        tags=["场次管理"],
        summary="指定场次停表",
    )
    def session_stop(
        session_id: str,
        body: StopRequest = Body(default_factory=StopRequest),
    ) -> dict:
        return registry.get(session_id).stop(body.reason)

    @app.post(
        "/api/sessions/{session_id}/fault-reports",
        response_model=FaultReportResult,
        status_code=201,
        tags=["场次管理"],
        summary="指定场次补报故障并回补",
    )
    def session_faults(session_id: str, body: FaultReportRequest) -> dict:
        return registry.get(session_id).report_fault(body.start_ms, body.end_ms, body.note)

    return app


# 容器/本地直接 `uvicorn app.main:app` 或 `python -m app.main`
app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, workers=1)
