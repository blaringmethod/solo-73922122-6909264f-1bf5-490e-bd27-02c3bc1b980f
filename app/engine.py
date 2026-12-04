"""单场自由辩论计时核心引擎。

时间线约定
----------
所有时间都是“开场后的毫秒偏移”（整数）。引擎内部持有一个可注入时钟，
场次创建时记录 ``origin_ms``，任意时刻的时间点为 ``clock.now_ms() - origin_ms``。

记账模型
--------
* 一次连续交麦 = 一个 :class:`Segment`（发言段）。段内按实际经过逐段结算扣时，
  余额 ``remaining_ms[side]`` 随结算递减；余额扣到 0 时在精确的零时点自动收段、
  停表，并把该方加入 ``zero_latched``（零时锁存）。
* 补报故障给出故障区间 ``[start_ms, end_ms)``。引擎把所有“已受理故障区间”
  合并成并集；新报告只对“并集尚未覆盖的新部分”计算退还，因此重叠补报只退一次。
* 退还金额 = 故障新区间与各发言段“实扣时间区间”
  ``[segment.start_ms, segment.start_ms + segment.charged_ms)`` 的重叠长度，
  按段所属方分别加回余额。退还只改余额与记录，绝不改变当前发言方/开表状态。
* 已到零的一方即使被回补出正余额，``zero_latched`` 仍保留，必须由计时员
  再次显式交麦给该方（:meth:`DebateEngine.hand_mic`）才会清除锁存并开新段。

线程安全：所有公开方法在同一把可重入锁下完成“读时钟—结算—改状态—出快照”，
FastAPI 单 worker 下并发查询/操作得到线性一致的快照。
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from .clock import Clock, SystemClock
from .replay import ReplayRecords, ReplayEvent, ReplayRefund, build_replay_trajectory

SIDE_A = "A"
SIDE_B = "B"
SIDES: tuple[str, str] = (SIDE_A, SIDE_B)


# --------------------------------------------------------------------------- #
# 领域异常（由 Web 层映射为 HTTP 状态码）
# --------------------------------------------------------------------------- #
class TimerError(Exception):
    """计时业务错误基类。"""

    status_code: int = 400
    code: str = "timer_error"


class InvalidIntervalError(TimerError):
    status_code = 422
    code = "INVALID_INTERVAL"


class InvalidSideError(TimerError):
    status_code = 422
    code = "INVALID_SIDE"


class FaultNotElapsedError(TimerError):
    status_code = 409
    code = "FAULT_INTERVAL_NOT_ELAPSED"


class SideExhaustedError(TimerError):
    status_code = 409
    code = "SIDE_EXHAUSTED"


class SessionNotFoundError(TimerError):
    status_code = 404
    code = "SESSION_NOT_FOUND"


class ReplayWindowNotElapsedError(TimerError):
    status_code = 409
    code = "REPLAY_WINDOW_NOT_ELAPSED"


# --------------------------------------------------------------------------- #
# 账本记录
# --------------------------------------------------------------------------- #
@dataclass
class Segment:
    """一段连续发言（一次交麦到停表/换人/到零）。"""

    id: str
    side: str
    #: 段开始的时间线偏移（交麦时刻）
    start_ms: int
    #: 结算游标：该偏移之前的经过时间均已扣入 ``charged_ms``
    settled_up_to_ms: int
    #: 该段累计实扣毫秒（毛扣，未扣减故障退还；退还在 Refund 中另记）
    charged_ms: int = 0
    #: 段结束偏移（正常关闭=操作时刻；到零=零时点）；开放段为 None
    end_ms: Optional[int] = None
    #: stop / handoff / zero
    close_reason: Optional[str] = None


@dataclass
class FaultReport:
    """一次补报的话筒故障区间。"""

    id: str
    start_ms: int
    end_ms: int
    reported_at_ms: int
    note: Optional[str] = None
    #: 本次报告中属于“并集新增覆盖”的毫秒数
    newly_covered_ms: int = 0
    #: 本次报告中与历史故障并集重叠、因此不再退还的毫秒数
    already_covered_ms: int = 0


@dataclass
class Refund:
    """一笔退还：某故障新增区间与某发言段实扣区间的重叠。"""

    id: str
    report_id: str
    side: str
    amount_ms: int
    segment_id: str
    overlap_start_ms: int
    overlap_end_ms: int


@dataclass
class Event:
    seq: int
    at_ms: int
    type: str
    data: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# 区间纯函数
# --------------------------------------------------------------------------- #
def merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """合并相交/相邻的半开区间 ``[s, e)``，返回有序不相交列表。"""

    normalized = sorted((int(s), int(e)) for s, e in intervals if int(e) > int(s))
    merged: list[list[int]] = []
    for start, end in normalized:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        elif end > merged[-1][1]:
            merged[-1][1] = end
    return [(s, e) for s, e in merged]


def subtract_union(
    start_ms: int,
    end_ms: int,
    union: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    """从 ``[start_ms, end_ms)`` 中减去已覆盖并集，返回剩余新片段。"""

    pieces: list[tuple[int, int]] = [(int(start_ms), int(end_ms))]
    for us, ue in union:
        next_pieces: list[tuple[int, int]] = []
        for ps, pe in pieces:
            if ue <= ps or us >= pe:  # 不相交
                next_pieces.append((ps, pe))
                continue
            if us > ps:
                next_pieces.append((ps, min(us, pe)))
            if ue < pe:
                next_pieces.append((max(ue, ps), pe))
        pieces = [(s, e) for s, e in next_pieces if e > s]
    return pieces


def overlap_ms(a_start: int, a_end: int, b_start: int, b_end: int) -> int:
    """两个半开区间的重叠长度。"""

    return max(0, min(a_end, b_end) - max(a_start, b_start))


# --------------------------------------------------------------------------- #
# 场次引擎
# --------------------------------------------------------------------------- #
class DebateEngine:
    """单场辩论计时状态机（线程安全）。"""

    def __init__(
        self,
        quota_a_ms: int,
        quota_b_ms: int,
        clock: Optional[Clock] = None,
        session_id: Optional[str] = None,
        name: Optional[str] = None,
    ) -> None:
        if int(quota_a_ms) <= 0 or int(quota_b_ms) <= 0:
            raise ValueError("双方额度必须为正整数毫秒")

        self.session_id: str = session_id or f"sess_{uuid.uuid4().hex[:12]}"
        self.name: Optional[str] = name
        self.clock: Clock = clock or SystemClock()

        self._lock = threading.RLock()
        self.origin_ms: int = self.clock.now_ms()

        self.quota_ms: dict[str, int] = {
            SIDE_A: int(quota_a_ms),
            SIDE_B: int(quota_b_ms),
        }
        #: 双方当前余时（权威余额）
        self.remaining_ms: dict[str, int] = dict(self.quota_ms)

        self.current_side: Optional[str] = None
        self.open_segment: Optional[Segment] = None
        #: 到零锁存：这些方即使因回补出现正余时，也必须重新交麦才开表
        self.zero_latched: set[str] = set()

        self.segments: list[Segment] = []
        self.fault_reports: list[FaultReport] = []
        self.refunds: list[Refund] = []
        self.events: list[Event] = []
        #: 全部已受理故障区间的合并并集
        self.fault_union: list[tuple[int, int]] = []

        self._event_seq = 0
        self._id_seq = 0

        self._emit("session_opened", at_ms=0, quota_a_ms=self.quota_ms[SIDE_A],
                   quota_b_ms=self.quota_ms[SIDE_B], name=name)

    # ------------------------------------------------------------------ #
    # 基础工具
    # ------------------------------------------------------------------ #
    def _new_id(self, prefix: str) -> str:
        self._id_seq += 1
        return f"{prefix}_{self._id_seq:04d}"

    def _emit(self, type_: str, at_ms: int, **data: Any) -> Event:
        self._event_seq += 1
        event = Event(seq=self._event_seq, at_ms=int(at_ms), type=type_, data=data)
        self.events.append(event)
        return event

    def now_offset_ms(self) -> int:
        """当前时间线偏移（开场后毫秒）。"""

        return self.clock.now_ms() - self.origin_ms

    @staticmethod
    def _normalize_side(side: str) -> str:
        if side not in SIDES:
            raise InvalidSideError(f"发言方只能是 {SIDE_A!r} 或 {SIDE_B!r}，收到 {side!r}")
        return side

    def _all_segments(self) -> list[Segment]:
        """已关闭段 + 当前开放段（按时间顺序）。"""

        if self.open_segment is None:
            return list(self.segments)
        return [*self.segments, self.open_segment]

    # ------------------------------------------------------------------ #
    # 时间推进 / 懒结算
    # ------------------------------------------------------------------ #
    def advance(self, now_ms: Optional[int] = None) -> None:
        """把开放段结算到 ``now_ms``；若余时在途中归零则自动停表。

        可在任意锁内调用（RLock 可重入）。
        """

        if now_ms is None:
            now_ms = self.now_offset_ms()
        now_ms = int(now_ms)

        seg = self.open_segment
        if seg is None:
            return
        # 单调时钟下不会回退；虚拟时钟误设时做防御性钳制
        if now_ms < seg.settled_up_to_ms:
            now_ms = seg.settled_up_to_ms

        delta = now_ms - seg.settled_up_to_ms
        if delta <= 0:
            return

        side = seg.side
        balance = self.remaining_ms[side]

        if delta >= balance:
            # 本段在零时点耗尽额度：只扣到 0，并在精确零时点自动收段停表
            charge = balance
            self.remaining_ms[side] = 0
            seg.charged_ms += charge
            seg.settled_up_to_ms += charge
            zero_at = seg.settled_up_to_ms

            seg.end_ms = zero_at
            seg.close_reason = "zero"
            self.segments.append(seg)
            self.open_segment = None
            self.current_side = None
            self.zero_latched.add(side)

            self._emit(
                "auto_zero",
                at_ms=zero_at,
                side=side,
                segment_id=seg.id,
                charged_ms=seg.charged_ms,
                quota_ms=self.quota_ms[side],
            )
        else:
            self.remaining_ms[side] = balance - delta
            seg.charged_ms += delta
            seg.settled_up_to_ms = now_ms

    # ------------------------------------------------------------------ #
    # 计时员操作：交麦 / 停表
    # ------------------------------------------------------------------ #
    def hand_mic(self, side: str) -> dict[str, Any]:
        """把话筒交给 ``side``（A/B）。

        * 先结算当前开放段（可能触发到零自动停表）；
        * 关闭原发言段并扣时；
        * 目标方余时为 0（典型：刚到零且未回补）时拒绝（409）；
        * 显式交麦会清除该方的零时锁存——到零后拿到回补时间的一方
          必须经过本操作才会重新开表。
        """

        side = self._normalize_side(side)
        with self._lock:
            now = self.now_offset_ms()
            self.advance(now)

            # 重复交给当前持有方：幂等，只推进结算
            if self.current_side == side and self.open_segment is not None:
                return self._build_snapshot(now)

            # 关闭原发言段（advance 未将其按到零关闭时才需要）
            if self.open_segment is not None:
                old = self.open_segment
                old.end_ms = now
                old.close_reason = "handoff"
                self.segments.append(old)
                self.open_segment = None
                self.current_side = None
                self._emit(
                    "segment_closed",
                    at_ms=now,
                    segment_id=old.id,
                    side=old.side,
                    reason="handoff",
                    charged_ms=old.charged_ms,
                )

            if self.remaining_ms[side] <= 0:
                self._emit("mic_rejected_exhausted", at_ms=now, side=side)
                raise SideExhaustedError(
                    f"{side} 方余时已为 0：若已补报故障并回补，请确认回补已生效；"
                    "到零后须重新交麦才能开表"
                )

            self.zero_latched.discard(side)
            seg = Segment(
                id=self._new_id("seg"),
                side=side,
                start_ms=now,
                settled_up_to_ms=now,
            )
            self.open_segment = seg
            self.current_side = side
            self._emit(
                "mic_handed",
                at_ms=now,
                side=side,
                segment_id=seg.id,
                remaining_ms=self.remaining_ms[side],
            )
            return self._build_snapshot(now)

    def stop(self, reason: Optional[str] = None) -> dict[str, Any]:
        """停表：结算并关闭当前发言段。无开放段时为幂等空操作。"""

        with self._lock:
            now = self.now_offset_ms()
            self.advance(now)
            if self.open_segment is not None:
                seg = self.open_segment
                seg.end_ms = now
                seg.close_reason = "stop"
                self.segments.append(seg)
                self.open_segment = None
                self.current_side = None
                self._emit(
                    "clock_stopped",
                    at_ms=now,
                    segment_id=seg.id,
                    side=seg.side,
                    charged_ms=seg.charged_ms,
                    reason=reason,
                )
            else:
                self._emit("stop_without_active_segment", at_ms=now, reason=reason)
            return self._build_snapshot(now)

    # ------------------------------------------------------------------ #
    # 话筒故障补报与退还
    # ------------------------------------------------------------------ #
    def report_fault(
        self,
        start_ms: int,
        end_ms: int,
        note: Optional[str] = None,
    ) -> dict[str, Any]:
        """补报一次话筒故障，返回 ``{report, refunds, snapshot}``。

        受理规则：
        * ``0 <= start_ms < end_ms``；
        * ``end_ms`` 不得晚于当前开场后时长（只受理已过去的有效时段）；
        * 与历史报告重叠的部分不重复退还。
        """

        start_ms = int(start_ms)
        end_ms = int(end_ms)
        if start_ms < 0 or end_ms <= start_ms:
            raise InvalidIntervalError(
                f"故障区间非法：需要 0 <= start_ms < end_ms，收到 [{start_ms}, {end_ms})"
            )

        with self._lock:
            now = self.now_offset_ms()
            # 先把开放段结算到报告时刻，确保按“实扣区间”计算
            self.advance(now)

            if end_ms > now:
                raise FaultNotElapsedError(
                    f"故障结束 {end_ms}ms 晚于当前已进行时长 {now}ms；"
                    "只能补报已经过去的时段"
                )

            report = FaultReport(
                id=self._new_id("fr"),
                start_ms=start_ms,
                end_ms=end_ms,
                reported_at_ms=now,
                note=note,
            )

            new_pieces = subtract_union(start_ms, end_ms, self.fault_union)
            refunds: list[Refund] = []
            refund_by_side: dict[str, int] = {SIDE_A: 0, SIDE_B: 0}

            for piece_start, piece_end in new_pieces:
                for seg in self._all_segments():
                    charged_end = seg.start_ms + seg.charged_ms
                    ov_start = max(piece_start, seg.start_ms)
                    ov_end = min(piece_end, charged_end)
                    if ov_end <= ov_start:
                        continue
                    amount = ov_end - ov_start
                    refund = Refund(
                        id=self._new_id("rf"),
                        report_id=report.id,
                        side=seg.side,
                        amount_ms=amount,
                        segment_id=seg.id,
                        overlap_start_ms=ov_start,
                        overlap_end_ms=ov_end,
                    )
                    self.refunds.append(refund)
                    refunds.append(refund)
                    self.remaining_ms[seg.side] += amount
                    refund_by_side[seg.side] += amount

            report.newly_covered_ms = sum(e - s for s, e in new_pieces)
            report.already_covered_ms = (end_ms - start_ms) - report.newly_covered_ms
            self.fault_reports.append(report)
            self.fault_union = merge_intervals(self.fault_union + [(start_ms, end_ms)])

            self._emit(
                "fault_reported",
                at_ms=now,
                report_id=report.id,
                start_ms=start_ms,
                end_ms=end_ms,
                newly_covered_ms=report.newly_covered_ms,
                already_covered_ms=report.already_covered_ms,
                refund_a_ms=refund_by_side[SIDE_A],
                refund_b_ms=refund_by_side[SIDE_B],
                note=note,
            )

            return {
                "report": self._report_dict(report),
                "refunds": [self._refund_dict(r) for r in refunds],
                "snapshot": self._build_snapshot(now),
            }

    # ------------------------------------------------------------------ #
    # 回看轨迹（只读重建，不推进/不改写现场账）
    # ------------------------------------------------------------------ #
    def replay_window(self, start_ms: int, end_ms: int) -> dict[str, Any]:
        """重建窗口 ``[start_ms, end_ms)`` 的回看轨迹。

        在锁内只做一次记录一致性复制，随后在锁外调用纯函数
        :func:`app.replay.build_replay_trajectory`；本方法**不**调用
        :meth:`advance`、不修改余额/段/事件，因此多路转播反复取短窗口时，
        现场交麦/停表/补报不会被轨迹计算阻塞或改动。
        """

        start_ms = int(start_ms)
        end_ms = int(end_ms)
        if start_ms < 0 or end_ms <= start_ms:
            raise InvalidIntervalError(
                f"回看窗口非法：需要 0 <= start_ms < end_ms，"
                f"收到 [{start_ms}, {end_ms})"
            )

        with self._lock:
            now = self.now_offset_ms()
            records = ReplayRecords(
                session_id=self.session_id,
                quota_a_ms=self.quota_ms[SIDE_A],
                quota_b_ms=self.quota_ms[SIDE_B],
                events=tuple(
                    ReplayEvent(seq=e.seq, at_ms=e.at_ms, type=e.type, data=dict(e.data))
                    for e in self.events
                ),
                refunds=tuple(
                    ReplayRefund(
                        id=r.id,
                        report_id=r.report_id,
                        side=r.side,
                        amount_ms=r.amount_ms,
                        segment_id=r.segment_id,
                        overlap_start_ms=r.overlap_start_ms,
                        overlap_end_ms=r.overlap_end_ms,
                    )
                    for r in self.refunds
                ),
                server_now_ms=now,
            )

        if end_ms > now:
            raise ReplayWindowNotElapsedError(
                f"回看终点 {end_ms}ms 晚于服务端当前已进行时长 {now}ms；"
                "只能回看已经过去（已录制）的窗口"
            )

        return build_replay_trajectory(records, start_ms, end_ms)

    # ------------------------------------------------------------------ #
    # 快照
    # ------------------------------------------------------------------ #
    def snapshot(self) -> dict[str, Any]:
        """返回一次线性一致的状态快照（会顺带懒结算到当前时点）。"""

        with self._lock:
            now = self.now_offset_ms()
            self.advance(now)
            return self._build_snapshot(now)

    def _build_snapshot(self, now_ms: int) -> dict[str, Any]:
        charged_total = {SIDE_A: 0, SIDE_B: 0}
        refunded_total = {SIDE_A: 0, SIDE_B: 0}
        refund_by_segment: dict[str, int] = {}

        for seg in self._all_segments():
            charged_total[seg.side] += seg.charged_ms
        for rf in self.refunds:
            refunded_total[rf.side] += rf.amount_ms
            refund_by_segment[rf.segment_id] = (
                refund_by_segment.get(rf.segment_id, 0) + rf.amount_ms
            )

        return {
            "session_id": self.session_id,
            "name": self.name,
            "as_of_ms": int(now_ms),
            "elapsed_ms": int(now_ms),
            "quota_a_ms": self.quota_ms[SIDE_A],
            "quota_b_ms": self.quota_ms[SIDE_B],
            "remaining_a_ms": self.remaining_ms[SIDE_A],
            "remaining_b_ms": self.remaining_ms[SIDE_B],
            "charged_a_ms": charged_total[SIDE_A],
            "charged_b_ms": charged_total[SIDE_B],
            "refunded_a_ms": refunded_total[SIDE_A],
            "refunded_b_ms": refunded_total[SIDE_B],
            "current_side": self.current_side,
            "clock_running": self.current_side is not None,
            "zero_latched": {
                SIDE_A: SIDE_A in self.zero_latched,
                SIDE_B: SIDE_B in self.zero_latched,
            },
            "segments": [
                {
                    "id": seg.id,
                    "side": seg.side,
                    "start_ms": seg.start_ms,
                    "end_ms": seg.end_ms,
                    "charged_ms": seg.charged_ms,
                    "close_reason": seg.close_reason,
                    "refunded_ms": refund_by_segment.get(seg.id, 0),
                }
                for seg in self._all_segments()
            ],
            "fault_reports": [self._report_dict(r) for r in self.fault_reports],
            "refunds": [self._refund_dict(r) for r in self.refunds],
            "events": [
                {"seq": e.seq, "at_ms": e.at_ms, "type": e.type, "data": e.data}
                for e in self.events
            ],
        }

    @staticmethod
    def _report_dict(r: FaultReport) -> dict[str, Any]:
        return {
            "id": r.id,
            "start_ms": r.start_ms,
            "end_ms": r.end_ms,
            "reported_at_ms": r.reported_at_ms,
            "note": r.note,
            "newly_covered_ms": r.newly_covered_ms,
            "already_covered_ms": r.already_covered_ms,
        }

    @staticmethod
    def _refund_dict(r: Refund) -> dict[str, Any]:
        return {
            "id": r.id,
            "report_id": r.report_id,
            "side": r.side,
            "amount_ms": r.amount_ms,
            "segment_id": r.segment_id,
            "overlap_start_ms": r.overlap_start_ms,
            "overlap_end_ms": r.overlap_end_ms,
        }
