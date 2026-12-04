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


# --------------------------------------------------------------------------- #
# 回看轨迹（Replay）
# --------------------------------------------------------------------------- #
class ReplayState(BaseModel):
    """录像位置某一刻的计时牌状态：双方余时与发言方（及到零锁存）。"""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "at_ms": 1000,
                "remaining_a_ms": 990000,
                "remaining_b_ms": 600000,
                "current_side": "B",
                "clock_running": True,
                "zero_latched": {"A": False, "B": False},
            }
        }
    )

    at_ms: int = Field(..., description="该状态对应的开场后毫秒偏移")
    remaining_a_ms: int = Field(..., ge=0, description="甲方 A 在该时刻的余时（已含截至该时刻生效的回补）")
    remaining_b_ms: int = Field(..., ge=0, description="乙方 B 在该时刻的余时")
    current_side: Optional[Side] = Field(
        default=None, description="该时刻发言方；null 表示停表/到零/回补后尚未重新交麦"
    )
    clock_running: bool = Field(..., description="是否正在扣时（current_side 非空）")
    zero_latched: dict[str, bool] = Field(
        default_factory=dict, description="到零锁存：true 的一方即使有回补余时也须重新交麦"
    )


class ReplayRefundItem(BaseModel):
    """轨迹点中的一笔回补明细（在原受理时点生效）。"""

    id: str
    report_id: str
    side: Side
    amount_ms: int
    segment_id: str
    overlap_start_ms: int
    overlap_end_ms: int


class ReplayChange(BaseModel):
    """同一毫秒内的一条计时变化明细；``order`` 为服务端处理顺序。"""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "order": 7,
                "kind": "refund",
                "at_ms": 1000,
                "event_seq": 8,
                "report_id": "fr_0002",
                "refunds": [
                    {
                        "id": "rf_0003",
                        "report_id": "fr_0002",
                        "side": "A",
                        "amount_ms": 500,
                        "segment_id": "seg_0001",
                        "overlap_start_ms": 500,
                        "overlap_end_ms": 1000,
                    }
                ],
            }
        }
    )

    order: int = Field(..., description="轨迹重建中的全局处理序号；同毫秒多条时按此顺序应用")
    kind: Literal["mic", "stop", "zero", "refund"] = Field(
        ..., description="变化原因：mic=交麦/换人，stop=停表，zero=实际到零，refund=故障回补"
    )
    at_ms: int = Field(..., description="变化生效的开场后毫秒；回补为原受理时点，到零为精确零时点")
    side: Optional[Side] = Field(default=None, description="mic/zero 涉及的一方")
    segment_id: Optional[str] = Field(default=None, description="关联发言段 ID")
    event_seq: Optional[int] = Field(default=None, description="对应实时事件流序号（服务端处理顺序）")
    report_id: Optional[str] = Field(default=None, description="refund 所属故障补报 ID")
    reason: Optional[str] = Field(default=None, description="停表原因（如有）")
    note: Optional[str] = Field(default=None, description="故障补报备注（如有）")
    refunds: list[ReplayRefundItem] = Field(default_factory=list, description="refund 时本次生效的退还明细")


class ReplayPoint(BaseModel):
    """窗口内一个变化时点；``state`` 是该毫秒全部操作按服务端顺序生效后的最后状态。"""

    at_ms: int
    changes: list[ReplayChange] = Field(default_factory=list)
    state: ReplayState


class ReplayInterval(BaseModel):
    """相邻状态点之间的扣时区间：转播端按录像经过时间扣 ``speaker`` 的余时；停表不扣。"""

    index: int
    start_ms: int
    end_ms: int
    speaker: Optional[Side] = Field(default=None, description="该区间发言方；null=停表/到零等待，不扣时")
    charged_ms: int = Field(..., ge=0, description="该区间应扣毫秒（有发言方时等于 end-start）")


class ReplayTrajectory(BaseModel):
    """回看轨迹：起点状态 + 窗口内变化点（含同毫秒最后状态）+ 逐段扣时计划 + 终点状态。"""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "session_id": "sess_demo0001",
                "start_ms": 0,
                "end_ms": 4000,
                "as_of_ms": 5200,
                "quota_a_ms": 120000,
                "quota_b_ms": 120000,
                "start_state": {
                    "at_ms": 0,
                    "remaining_a_ms": 120000,
                    "remaining_b_ms": 120000,
                    "current_side": None,
                    "clock_running": False,
                    "zero_latched": {"A": False, "B": False},
                },
                "end_state": {
                    "at_ms": 4000,
                    "remaining_a_ms": 119000,
                    "remaining_b_ms": 119500,
                    "current_side": None,
                    "clock_running": False,
                    "zero_latched": {"A": False, "B": False},
                },
                "points": [],
                "intervals": [],
                "point_count": 0,
                "interval_count": 1,
            }
        }
    )

    session_id: str
    start_ms: int
    end_ms: int
    as_of_ms: int = Field(..., description="构建轨迹时服务端的当前偏移（所依据记录的版本时点）")
    quota_a_ms: int
    quota_b_ms: int
    start_state: ReplayState = Field(..., description="起点（含起点当刻操作）的双方余时与发言方")
    end_state: ReplayState = Field(..., description="终点（含终点当刻操作/到零）的状态")
    points: list[ReplayPoint] = Field(
        default_factory=list, description="严格位于 (start_ms, end_ms) 内的交麦/停表/到零/回补时点"
    )
    intervals: list[ReplayInterval] = Field(
        default_factory=list, description="从起点到各状态点再到终点的逐段扣时计划"
    )
    point_count: int = 0
    interval_count: int = 0


class SessionList(BaseModel):
    sessions: list[Snapshot]
