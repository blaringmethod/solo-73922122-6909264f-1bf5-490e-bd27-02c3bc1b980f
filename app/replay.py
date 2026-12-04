"""回看轨迹（replay trajectory）纯重建器。

录像往回拖时，计时牌必须跟随到录像所在位置。本模块把引擎中**一份已生效记录**
（事件流、退还明细、额度）复制出来后，在锁外做确定性重建，因此：

* 不读时钟、不调用 ``advance``、不修改引擎任何状态——多路转播反复取短窗口，
  现场交麦/停表/补报都不必等轨迹算完；
* 同一份记录、同一个窗口永远得到同一条轨迹。

时间线语义（与 :mod:`app.engine` 的实时状态机一致）
--------------------------------------------------
1. 标记来自事件流，``Event.seq`` 就是服务端处理顺序：
   ``mic_handed`` = 交麦（含换人）、``clock_stopped`` = 停表、
   ``fault_reported`` = 回补在**原受理时点** ``at_ms``（= ``reported_at_ms``）
   才把退还金额加入余时——绝不按故障区间的起点提前生效。
2. 到零是扣时的必然结果：重建时把每个发言区间按 1ms 录像经过 / 1ms 余时推进，
   余额在精确零时点耗尽就插入 ``zero`` 点。即使现场当时没有任何查询或操作
   触发懒结算（没有 ``auto_zero`` 事件、段仍是开放段），实际零时点也会被标出。
3. 同一毫秒有多个操作时，按模拟顺序（= 服务端处理顺序）逐条应用；输出的每个
   轨迹点只给该毫秒全部操作生效后的**最后状态**，``changes`` 保留逐条明细。
4. 停表、到零自动停表、以及回补后尚未重新交麦的区间，发言方为 ``null``，不扣时。
5. 到零方即使被回补出正余时，在再次 ``mic`` 之前仍无发言方（锁存语义在重建中
   同样由 zero/mic 效果维护）。

窗口约定：半开区间 ``[start_ms, end_ms)``。``start_state`` 是起点时刻（含起点
当刻全部操作）的状态；``points`` 只列严格位于 ``(start_ms, end_ms)`` 内的变化；
``end_state`` 是终点当刻（含终点操作与恰好落在终点的到零）的状态；
``intervals`` 是相邻状态点之间的扣时计划，转播端可直接按录像经过时间积分。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

SIDE_A = "A"
SIDE_B = "B"
SIDES: tuple[str, str] = (SIDE_A, SIDE_B)

KIND_MIC = "mic"
KIND_STOP = "stop"
KIND_ZERO = "zero"
KIND_REFUND = "refund"


# --------------------------------------------------------------------------- #
# 只读记录副本（由引擎在锁内构造；全部为不可变标量/元组）
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ReplayEvent:
    seq: int
    at_ms: int
    type: str
    data: dict[str, Any]


@dataclass(frozen=True)
class ReplayRefund:
    id: str
    report_id: str
    side: str
    amount_ms: int
    segment_id: str
    overlap_start_ms: int
    overlap_end_ms: int


@dataclass(frozen=True)
class ReplayRecords:
    """构建一条轨迹所需的全部已生效记录（一次一致性复制）。"""

    session_id: str
    quota_a_ms: int
    quota_b_ms: int
    events: tuple[ReplayEvent, ...]
    refunds: tuple[ReplayRefund, ...]
    #: 复制记录时服务端时间线当前偏移（仅用于响应回显）
    server_now_ms: int


@dataclass(frozen=True)
class _Marker:
    at_ms: int
    seq: int
    kind: str
    side: Optional[str] = None
    segment_id: Optional[str] = None
    reason: Optional[str] = None
    report_id: Optional[str] = None
    note: Optional[str] = None
    refunds: tuple[ReplayRefund, ...] = ()


@dataclass(frozen=True)
class _Span:
    """一段实际扣时（毛扣）区间，``charged_ms == end_ms - start_ms``。"""

    start_ms: int
    end_ms: int
    side: str
    charged_ms: int


@dataclass(frozen=True)
class _Effect:
    """时间线上的一个计时效果（按服务端处理顺序追加）。"""

    order: int
    at_ms: int
    kind: str
    side: Optional[str] = None
    segment_id: Optional[str] = None
    event_seq: Optional[int] = None
    report_id: Optional[str] = None
    reason: Optional[str] = None
    note: Optional[str] = None
    refunds: tuple[dict[str, Any], ...] = ()


# --------------------------------------------------------------------------- #
# 纯重建
# --------------------------------------------------------------------------- #
def _refund_item(rf: ReplayRefund) -> dict[str, Any]:
    return {
        "id": rf.id,
        "report_id": rf.report_id,
        "side": rf.side,
        "amount_ms": rf.amount_ms,
        "segment_id": rf.segment_id,
        "overlap_start_ms": rf.overlap_start_ms,
        "overlap_end_ms": rf.overlap_end_ms,
    }


def _change_dict(e: _Effect) -> dict[str, Any]:
    change: dict[str, Any] = {
        "order": e.order,
        "kind": e.kind,
        "at_ms": e.at_ms,
        "refunds": [dict(item) for item in e.refunds],
    }
    if e.side is not None:
        change["side"] = e.side
    if e.segment_id is not None:
        change["segment_id"] = e.segment_id
    if e.event_seq is not None:
        change["event_seq"] = e.event_seq
    if e.report_id is not None:
        change["report_id"] = e.report_id
    if e.reason is not None:
        change["reason"] = e.reason
    if e.note is not None:
        change["note"] = e.note
    return change


def build_replay_trajectory(
    records: ReplayRecords,
    start_ms: int,
    end_ms: int,
) -> dict[str, Any]:
    """从记录副本重建窗口 ``[start_ms, end_ms)`` 的回看轨迹（纯函数）。"""

    start = int(start_ms)
    end = int(end_ms)

    refunds_by_report: dict[str, list[ReplayRefund]] = {}
    for rf in records.refunds:
        refunds_by_report.setdefault(rf.report_id, []).append(rf)

    # 1) 从事件流提取外部操作标记；seq 给出同一毫秒内的服务端处理顺序。
    markers: list[_Marker] = []
    for ev in records.events:
        if ev.type == "mic_handed":
            markers.append(
                _Marker(
                    at_ms=ev.at_ms,
                    seq=ev.seq,
                    kind=KIND_MIC,
                    side=ev.data.get("side"),
                    segment_id=ev.data.get("segment_id"),
                )
            )
        elif ev.type == "clock_stopped":
            markers.append(
                _Marker(
                    at_ms=ev.at_ms,
                    seq=ev.seq,
                    kind=KIND_STOP,
                    segment_id=ev.data.get("segment_id"),
                    reason=ev.data.get("reason"),
                )
            )
        elif ev.type == "fault_reported":
            report_id = ev.data.get("report_id")
            markers.append(
                _Marker(
                    at_ms=ev.at_ms,  # 受理时刻：回补只在此时点退时
                    seq=ev.seq,
                    kind=KIND_REFUND,
                    report_id=report_id,
                    note=ev.data.get("note"),
                    refunds=tuple(refunds_by_report.get(report_id, ())),
                )
            )
    markers.sort(key=lambda m: (m.at_ms, m.seq))

    # 2) 逐标记推进状态机；到零在推进中精确产生（不依赖现场是否查询过）。
    remaining: dict[str, int] = {
        SIDE_A: int(records.quota_a_ms),
        SIDE_B: int(records.quota_b_ms),
    }
    speaker: Optional[str] = None
    active_segment_id: Optional[str] = None
    cursor = 0

    spans: list[_Span] = []
    effects: list[_Effect] = []
    order_counter = 0

    def emit(kind: str, at_ms: int, **kwargs: Any) -> _Effect:
        nonlocal order_counter
        order_counter += 1
        effect = _Effect(order=order_counter, at_ms=int(at_ms), kind=kind, **kwargs)
        effects.append(effect)
        return effect

    def advance(target: int) -> None:
        """把发言状态推进到 ``target``；途中到零则插入 zero 效果并停表。"""

        nonlocal cursor, speaker, active_segment_id
        target = int(target)
        while speaker is not None and cursor < target:
            side = speaker
            balance = remaining[side]

            if balance <= 0:  # 防御：理论上成功交麦时余额必为正
                emit(KIND_ZERO, at_ms=cursor, side=side, segment_id=active_segment_id)
                speaker = None
                active_segment_id = None
                continue

            length = target - cursor
            if length < balance:
                # 窗口/标记终点前不会到零：按录像经过全额扣时
                remaining[side] -= length
                spans.append(_Span(cursor, target, side, length))
                cursor = target
                return

            # length >= balance：在零时点 cursor + balance 精确耗尽
            zero_at = cursor + balance
            remaining[side] = 0
            spans.append(_Span(cursor, zero_at, side, balance))
            emit(KIND_ZERO, at_ms=zero_at, side=side, segment_id=active_segment_id)
            speaker = None
            active_segment_id = None
            cursor = zero_at
        cursor = target

    for marker in markers:
        if marker.at_ms > end:
            break
        # 先把旧发言方结算到操作时刻（可能在同一毫秒先到零）
        advance(marker.at_ms)

        if marker.kind == KIND_REFUND:
            items: list[dict[str, Any]] = []
            for rf in marker.refunds:
                remaining[rf.side] += rf.amount_ms
                items.append(_refund_item(rf))
            emit(
                KIND_REFUND,
                at_ms=marker.at_ms,
                event_seq=marker.seq,
                report_id=marker.report_id,
                note=marker.note,
                refunds=tuple(items),
            )
        elif marker.kind == KIND_MIC:
            speaker = marker.side
            active_segment_id = marker.segment_id
            emit(
                KIND_MIC,
                at_ms=marker.at_ms,
                side=marker.side,
                segment_id=marker.segment_id,
                event_seq=marker.seq,
            )
        elif marker.kind == KIND_STOP:
            speaker = None
            active_segment_id = None
            emit(
                KIND_STOP,
                at_ms=marker.at_ms,
                segment_id=marker.segment_id,
                event_seq=marker.seq,
                reason=marker.reason,
            )

    # 窗口尾部：从最后一个标记推进到终点（可能在尾段到零）
    advance(end)

    # 3) 由扣时区间 + 效果账本求任意时刻的完整状态（余额恒等式的时序版）。
    def state_at(t_ms: int) -> dict[str, Any]:
        t_ms = int(t_ms)
        charged = {SIDE_A: 0, SIDE_B: 0}
        for span in spans:
            if span.end_ms <= t_ms:
                charged[span.side] += span.charged_ms
            elif span.start_ms < t_ms:
                charged[span.side] += t_ms - span.start_ms

        refunded = {SIDE_A: 0, SIDE_B: 0}
        current: Optional[str] = None
        latched: set[str] = set()
        for effect in effects:
            if effect.at_ms > t_ms:
                break
            if effect.kind == KIND_REFUND:
                for item in effect.refunds:
                    refunded[item["side"]] += item["amount_ms"]
            elif effect.kind == KIND_MIC:
                current = effect.side
                if effect.side is not None:
                    latched.discard(effect.side)
            elif effect.kind == KIND_STOP:
                current = None
            elif effect.kind == KIND_ZERO:
                current = None
                if effect.side is not None:
                    latched.add(effect.side)

        return {
            "at_ms": t_ms,
            "remaining_a_ms": int(records.quota_a_ms) - charged[SIDE_A] + refunded[SIDE_A],
            "remaining_b_ms": int(records.quota_b_ms) - charged[SIDE_B] + refunded[SIDE_B],
            "current_side": current,
            "clock_running": current is not None,
            "zero_latched": {
                SIDE_A: SIDE_A in latched,
                SIDE_B: SIDE_B in latched,
            },
        }

    # 4) 起点状态；严格位于 (start, end) 的变化按毫秒分组为轨迹点，
    #    同毫秒只输出“按处理顺序最后状态”，changes 保留全部明细。
    start_state = state_at(start)
    end_state = state_at(end)

    interior_times = sorted({e.at_ms for e in effects if start < e.at_ms < end})
    points: list[dict[str, Any]] = []
    for at_ms in interior_times:
        changes = [_change_dict(e) for e in effects if e.at_ms == at_ms]
        points.append(
            {
                "at_ms": at_ms,
                "changes": changes,
                "state": state_at(at_ms),
            }
        )

    # 5) 相邻状态点（含起点/终点）之间的扣时计划：有发言方按录像经过扣，
    #    停表（speaker=None）不扣。
    boundaries = [start, *interior_times, end]
    intervals: list[dict[str, Any]] = []
    for index, (b0, b1) in enumerate(zip(boundaries, boundaries[1:])):
        speaker_at_boundary = state_at(b0)["current_side"]
        length = b1 - b0
        intervals.append(
            {
                "index": index,
                "start_ms": b0,
                "end_ms": b1,
                "speaker": speaker_at_boundary,
                "charged_ms": length if speaker_at_boundary is not None else 0,
            }
        )

    return {
        "session_id": records.session_id,
        "start_ms": start,
        "end_ms": end,
        "as_of_ms": int(records.server_now_ms),
        "quota_a_ms": int(records.quota_a_ms),
        "quota_b_ms": int(records.quota_b_ms),
        "start_state": start_state,
        "end_state": end_state,
        "points": points,
        "intervals": intervals,
        "point_count": len(points),
        "interval_count": len(intervals),
    }
