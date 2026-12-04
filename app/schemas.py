"""FastAPI 请求/响应模型（OpenAPI /docs 据此生成）。"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

Side = Literal["A", "B"]


class MatchCreate(BaseModel):
    """开场请求：双方发言额度（毫秒）。默认各 10 分钟。"""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "name": "自由辩论决赛",
                "quota_a_ms": 600000,
                "quota_b_ms": 600000,
            }
        }
    )

    quota_a_ms: int = Field(
        default=600_000, ge=1, le=24 * 3600 * 1000, description="甲方（A/正方）发言额度，毫秒"
    )
    quota_b_ms: int = Field(
        default=600_000, ge=1, le=24 * 3600 * 1000, description="乙方（B/反方）发言额度，毫秒"
    )
    name: Optional[str] = Field(default=None, max_length=120, description="场次名称（可选）")


class MicRequest(BaseModel):
    """交麦请求。"""

    model_config = ConfigDict(json_schema_extra={"example": {"side": "A"}})

    side: Side = Field(..., description="接手话筒的一方：A=甲方/正方，B=乙方/反方")


class StopRequest(BaseModel):
    """停表请求（body 可省略或为空）。"""

    reason: Optional[str] = Field(default=None, max_length=200, description="停表原因（可选）")


class FaultReportRequest(BaseModel):
    """话筒故障补报：填写开场后的起止毫秒。"""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {"start_ms": 12000, "end_ms": 18500, "note": "话筒无声，换人时发现"}
        }
    )

    start_ms: int = Field(..., ge=0, description="故障开始时刻，相对开场的毫秒偏移")
    end_ms: int = Field(
        ...,
        ge=1,
        description="故障结束时刻，相对开场的毫秒偏移；必须 <= 服务器当前已进行时长",
    )
    note: Optional[str] = Field(default=None, max_length=500, description="备注（可选）")

    @model_validator(mode="after")
    def _validate_range(self) -> "FaultReportRequest":
        if self.end_ms <= self.start_ms:
            raise ValueError("end_ms 必须严格大于 start_ms")
        return self


class SegmentDTO(BaseModel):
    id: str
    side: Side
    start_ms: int
    end_ms: Optional[int] = None
    charged_ms: int
    close_reason: Optional[Literal["stop", "handoff", "zero"]] = None
    refunded_ms: int = 0


class RefundDTO(BaseModel):
    id: str
    report_id: str
    side: Side
    amount_ms: int
    segment_id: str
    overlap_start_ms: int
    overlap_end_ms: int


class FaultReportDTO(BaseModel):
    id: str
    start_ms: int
    end_ms: int
    reported_at_ms: int
    note: Optional[str] = None
    newly_covered_ms: int
    already_covered_ms: int


class EventDTO(BaseModel):
    seq: int
    at_ms: int
    type: str
    data: dict = Field(default_factory=dict)


class Snapshot(BaseModel):
    """某一时点的完整场次状态：双方余时、当前发言方与全部已生效记录。"""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "session_id": "sess_demo0001",
                "name": "自由辩论决赛",
                "as_of_ms": 4820,
                "elapsed_ms": 4820,
                "quota_a_ms": 600000,
                "quota_b_ms": 600000,
                "remaining_a_ms": 595180,
                "remaining_b_ms": 600000,
                "charged_a_ms": 4820,
                "charged_b_ms": 0,
                "refunded_a_ms": 0,
                "refunded_b_ms": 0,
                "current_side": "A",
                "clock_running": True,
                "zero_latched": {"A": False, "B": False},
                "segments": [],
                "fault_reports": [],
                "refunds": [],
                "events": [],
            }
        }
    )

    session_id: str
    name: Optional[str] = None
    as_of_ms: int
    elapsed_ms: int
    quota_a_ms: int
    quota_b_ms: int
    remaining_a_ms: int
    remaining_b_ms: int
    charged_a_ms: int
    charged_b_ms: int
    refunded_a_ms: int
    refunded_b_ms: int
    current_side: Optional[Side] = None
    clock_running: bool
    zero_latched: dict[str, bool]
    segments: list[SegmentDTO] = Field(default_factory=list)
    fault_reports: list[FaultReportDTO] = Field(default_factory=list)
    refunds: list[RefundDTO] = Field(default_factory=list)
    events: list[EventDTO] = Field(default_factory=list)


class FaultReportResult(BaseModel):
    """补报结果：本次报告、新增退还明细与处理后的完整快照。"""

    report: FaultReportDTO
    refunds: list[RefundDTO]
    snapshot: Snapshot


class SessionList(BaseModel):
    sessions: list[Snapshot]
