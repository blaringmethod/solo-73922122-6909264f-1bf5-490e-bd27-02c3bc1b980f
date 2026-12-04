"""引擎级确定性测试：用 FakeClock 精确驱动全部关键语义。

覆盖任务要求的两条核心实测路径：
* 跨多次交麦、跨双方的重叠故障回补（并集去重、分别退还）；
* 到零自动停表后回补，余时恢复但当前发言方不变，必须重新交麦才开表。
"""

from __future__ import annotations

import random

import pytest

from app.clock import FakeClock
from app.engine import (
    DebateEngine,
    FaultNotElapsedError,
    InvalidIntervalError,
    InvalidSideError,
    SideExhaustedError,
    merge_intervals,
    overlap_ms,
)


def make_engine(quota_a=10_000, quota_b=10_000, start=0, sid="test"):
    clock = FakeClock(start)
    return DebateEngine(quota_a, quota_b, clock=clock, session_id=sid), clock


# --------------------------------------------------------------------------- #
# 基础扣时 / 停表 / 换人
# --------------------------------------------------------------------------- #
def test_live_deduction_and_manual_stop():
    eng, clk = make_engine(10_000, 10_000)
    clk.set(100)
    snap = eng.hand_mic("A")
    assert snap["current_side"] == "A"
    assert snap["remaining_a_ms"] == 10_000

    clk.set(600)
    snap = eng.snapshot()
    assert snap["as_of_ms"] == 600
    assert snap["remaining_a_ms"] == 9_500
    assert snap["charged_a_ms"] == 500

    clk.set(700)
    snap = eng.stop()
    assert snap["remaining_a_ms"] == 9_400
    assert snap["current_side"] is None
    assert snap["clock_running"] is False

    seg = eng.segments[-1]
    assert (seg.side, seg.start_ms, seg.end_ms, seg.charged_ms, seg.close_reason) == (
        "A", 100, 700, 600, "stop"
    )

    # 停表幂等：不再扣时
    assert eng.stop()["remaining_a_ms"] == 9_400


def test_handoff_closes_segment_and_charges_each_side():
    eng, clk = make_engine(10_000, 10_000)
    clk.set(0)
    eng.hand_mic("A")
    clk.set(500)
    eng.hand_mic("B")  # A 段关闭，B 段开始
    clk.set(1_200)
    eng.stop()

    snap = eng.snapshot()
    assert snap["remaining_a_ms"] == 9_500
    assert snap["remaining_b_ms"] == 9_300
    assert [
        (g["side"], g["start_ms"], g["end_ms"], g["charged_ms"], g["close_reason"])
        for g in snap["segments"]
    ] == [
        ("A", 0, 500, 500, "handoff"),
        ("B", 500, 1_200, 700, "stop"),
    ]


def test_repeated_hand_to_same_side_is_idempotent():
    eng, clk = make_engine()
    clk.set(10)
    eng.hand_mic("A")
    clk.set(100)
    snap = eng.hand_mic("A")
    assert snap["current_side"] == "A"
    assert len(eng.segments) == 0  # 开放段未关闭
    assert snap["remaining_a_ms"] == 9_910


# --------------------------------------------------------------------------- #
# 到零自动停表 + 锁存
# --------------------------------------------------------------------------- #
def test_auto_zero_stops_clock_at_exact_zero_point():
    eng, clk = make_engine(quota_a=1_000, quota_b=10_000)
    eng.hand_mic("A")  # t=0 开 A 段

    clk.set(1_500)
    snap = eng.snapshot()
    assert snap["remaining_a_ms"] == 0
    assert snap["current_side"] is None
    assert snap["zero_latched"]["A"] is True

    zero_seg = next(g for g in snap["segments"] if g["close_reason"] == "zero")
    assert (zero_seg["start_ms"], zero_seg["charged_ms"], zero_seg["end_ms"]) == (0, 1_000, 1_000)

    # 零时点之后的查询不会继续扣时，也不会产生第二段
    clk.set(5_000)
    snap2 = eng.snapshot()
    assert snap2["remaining_a_ms"] == 0
    assert len(snap2["segments"]) == 1

    types = [e.type for e in eng.events]
    assert "auto_zero" in types


def test_hand_to_exhausted_side_before_refund_is_rejected():
    eng, clk = make_engine(quota_a=1_000, quota_b=10_000)
    eng.hand_mic("A")
    clk.set(1_500)
    eng.snapshot()  # 触发到零

    clk.set(2_000)
    with pytest.raises(SideExhaustedError) as exc:
        eng.hand_mic("A")
    assert exc.value.code == "SIDE_EXHAUSTED"

    # 交给另一方不受影响
    snap = eng.hand_mic("B")
    assert snap["current_side"] == "B"


# --------------------------------------------------------------------------- #
# 核心场景一：跨双方、跨多次交麦的重叠回补
# --------------------------------------------------------------------------- #
def test_cross_both_sides_fault_refunds_each_actual_segment_overlap():
    eng, clk = make_engine(quota_a=100_000, quota_b=100_000, sid="cross")

    eng.hand_mic("A")            # A 段 [0, ...)
    clk.set(1_000)
    eng.hand_mic("B")            # A 实扣 [0,1000)；B 段 [1000, ...)
    clk.set(2_000)
    eng.stop()                   # B 实扣 [1000,2000)

    result = eng.report_fault(500, 1_500, note="话筒故障跨换人")

    refunds = result["refunds"]
    assert len(refunds) == 2
    by_side = {r["side"]: 0 for r in refunds}
    for r in refunds:
        by_side[r["side"]] += r["amount_ms"]
    assert by_side == {"A": 500, "B": 500}

    a_refund = next(r for r in refunds if r["side"] == "A")
    b_refund = next(r for r in refunds if r["side"] == "B")
    assert (a_refund["overlap_start_ms"], a_refund["overlap_end_ms"]) == (500, 1_000)
    assert (b_refund["overlap_start_ms"], b_refund["overlap_end_ms"]) == (1_000, 1_500)
    assert a_refund["segment_id"] == eng.segments[0].id
    assert b_refund["segment_id"] == eng.segments[1].id

    snap = result["snapshot"]
    assert snap["remaining_a_ms"] == 99_500
    assert snap["remaining_b_ms"] == 99_500
    assert result["report"]["newly_covered_ms"] == 1_000
    assert result["report"]["already_covered_ms"] == 0


def test_overlapping_reports_refund_union_only_once():
    eng, clk = make_engine(quota_a=100_000, quota_b=100_000)
    eng.hand_mic("A")
    clk.set(1_000)
    eng.hand_mic("B")
    clk.set(2_000)
    eng.stop()

    eng.report_fault(500, 1_500)          # 并集 [500,1500)
    second = eng.report_fault(1_200, 1_800)  # 新片段只有 [1500,1800)

    assert len(second["refunds"]) == 1
    rf = second["refunds"][0]
    assert rf["side"] == "B"
    assert rf["amount_ms"] == 300
    assert second["report"]["newly_covered_ms"] == 300
    assert second["report"]["already_covered_ms"] == 300

    # 完全重复的补报：零退还
    duplicate = eng.report_fault(500, 1_500)
    assert duplicate["refunds"] == []
    assert duplicate["report"]["newly_covered_ms"] == 0
    assert duplicate["report"]["already_covered_ms"] == 1_000

    snap = eng.snapshot()
    assert snap["refunded_a_ms"] == 500
    assert snap["refunded_b_ms"] == 800  # 500 + 300
    assert snap["remaining_a_ms"] == 99_500
    assert snap["remaining_b_ms"] == 99_800  # 100000 - 毛扣1000 + 退800


def test_fault_in_stopped_gap_refunds_nothing():
    eng, clk = make_engine()
    eng.hand_mic("A")
    clk.set(500)
    eng.stop()                 # A 实扣 [0,500)，之后停表

    clk.set(2_000)
    result = eng.report_fault(600, 1_500)  # 落在停表间隙
    assert result["refunds"] == []
    assert result["snapshot"]["remaining_a_ms"] == 9_500
    assert len(eng.fault_reports) == 1  # 报告仍如实受理


def test_adjacent_fault_intervals_merge_without_double_count():
    eng, clk = make_engine(quota_a=10_000, quota_b=10_000)
    eng.hand_mic("A")
    clk.set(2_000)
    eng.stop()  # A [0,2000)
    eng.report_fault(0, 1_000)
    second = eng.report_fault(1_000, 2_000)  # 端点相接
    assert sum(r["amount_ms"] for r in second["refunds"]) == 1_000
    assert eng.snapshot()["refunded_a_ms"] == 2_000


# --------------------------------------------------------------------------- #
# 核心场景二：到零后回补，须重新交麦才开表
# --------------------------------------------------------------------------- #
def test_post_zero_refund_only_changes_balance_until_rehand():
    eng, clk = make_engine(quota_a=1_000, quota_b=10_000, sid="zero-back")

    eng.hand_mic("A")
    clk.set(1_500)
    zero_snap = eng.snapshot()
    assert zero_snap["remaining_a_ms"] == 0
    assert zero_snap["current_side"] is None

    # 回补整段实扣 [0,1000)
    result = eng.report_fault(0, 1_000)
    a_refunds = [r for r in result["refunds"] if r["side"] == "A"]
    assert len(a_refunds) == 1 and a_refunds[0]["amount_ms"] == 1_000

    after = result["snapshot"]
    assert after["remaining_a_ms"] == 1_000       # 余时恢复
    assert after["current_side"] is None          # 回补不改发言方
    assert after["zero_latched"]["A"] is True    # 锁存仍在

    # 转播端继续查询：没有开表，余时随时点推进保持不变
    clk.set(1_700)
    poll1 = eng.snapshot()
    clk.set(1_800)
    poll2 = eng.snapshot()
    assert poll1["current_side"] is None
    assert poll2["current_side"] is None
    assert poll1["remaining_a_ms"] == 1_000
    assert poll2["remaining_a_ms"] == 1_000
    assert poll2["as_of_ms"] == 1_800

    # 重新交麦给 A 才开表
    clk.set(1_900)
    reopened = eng.hand_mic("A")
    assert reopened["current_side"] == "A"
    assert reopened["zero_latched"]["A"] is False

    clk.set(2_200)
    running = eng.snapshot()
    assert running["current_side"] == "A"
    assert running["remaining_a_ms"] == 700  # 回补后余额1000，再扣300
    # 恒等式：余时 = 额度 − 毛扣 + 退还
    assert running["remaining_a_ms"] == (
        1_000 - running["charged_a_ms"] + running["refunded_a_ms"]
    )


def test_refund_against_still_open_segment_keeps_accounting_consistent():
    """故障区间与开放段当前实扣区间重叠时，退还不重复扣减后续时间。"""

    eng, clk = make_engine(quota_a=100_000, quota_b=100_000)
    eng.hand_mic("A")  # t=0
    clk.set(1_000)
    result = eng.report_fault(0, 1_000)  # 开放段已实扣 [0,1000)
    assert result["refunds"][0]["amount_ms"] == 1_000
    assert result["snapshot"]["remaining_a_ms"] == 100_000  # -1000 +1000

    clk.set(2_000)
    snap = eng.snapshot()
    assert snap["charged_a_ms"] == 2_000
    assert snap["remaining_a_ms"] == 99_000  # 仅继续扣 [1000,2000)
    eng.stop()
    final = eng.snapshot()
    assert final["remaining_a_ms"] == 99_000
    assert final["refunded_a_ms"] == 1_000


# --------------------------------------------------------------------------- #
# 受理规则与异常
# --------------------------------------------------------------------------- #
def test_future_fault_interval_rejected():
    eng, clk = make_engine()
    clk.set(1_000)
    with pytest.raises(FaultNotElapsedError) as exc:
        eng.report_fault(500, 2_000)
    assert exc.value.code == "FAULT_INTERVAL_NOT_ELAPSED"
    assert eng.fault_reports == []


@pytest.mark.parametrize("start,end", [(-1, 100), (100, 100), (200, 100)])
def test_malformed_fault_interval_rejected(start, end):
    eng, _ = make_engine()
    with pytest.raises(InvalidIntervalError):
        eng.report_fault(start, end)


def test_invalid_side_rejected():
    eng, _ = make_engine()
    with pytest.raises(InvalidSideError):
        eng.hand_mic("C")


# --------------------------------------------------------------------------- #
# 随机化不变量 + 独立重算并集退还
# --------------------------------------------------------------------------- #
def _independent_refund_total(eng: DebateEngine) -> dict[str, int]:
    union = merge_intervals([(r.start_ms, r.end_ms) for r in eng.fault_reports])
    totals = {"A": 0, "B": 0}
    for seg in eng._all_segments():
        charged_end = seg.start_ms + seg.charged_ms
        for us, ue in union:
            totals[seg.side] += overlap_ms(us, ue, seg.start_ms, charged_end)
    return totals


def test_randomized_actions_preserve_invariants():
    clk = FakeClock(0)
    eng = DebateEngine(10_000, 10_000, clock=clk, session_id="fuzz")
    rng = random.Random(20261202)
    clk.set(0)
    eng.hand_mic("A")

    t = 0
    for _ in range(300):
        t += rng.randint(1, 250)
        clk.set(t)
        action = rng.choice(["tick", "handA", "handB", "stop", "fault"])

        if action == "tick":
            eng.snapshot()
        elif action == "handA":
            try:
                eng.hand_mic("A")
            except SideExhaustedError:
                pass
        elif action == "handB":
            try:
                eng.hand_mic("B")
            except SideExhaustedError:
                pass
        elif action == "stop":
            eng.stop()
        else:
            if t >= 2:
                start = rng.randint(0, t - 2)
                end = rng.randint(start + 1, t)
                try:
                    eng.report_fault(start, end, note="fuzz")
                except FaultNotElapsedError:
                    pass

        snap = eng.snapshot()
        charged = {"A": 0, "B": 0}
        for seg in eng._all_segments():
            charged[seg.side] += seg.charged_ms
        refunded = {"A": 0, "B": 0}
        for rf in eng.refunds:
            refunded[rf.side] += rf.amount_ms

        for side in ("A", "B"):
            expected_remaining = eng.quota_ms[side] - charged[side] + refunded[side]
            assert eng.remaining_ms[side] == expected_remaining
            assert snap[f"remaining_{side.lower()}_ms"] == expected_remaining
            assert eng.remaining_ms[side] >= 0

        # 退还总额必须等于“全部报告并集 ∩ 各段实扣区间”的独立重算
        assert refunded == _independent_refund_total(eng)
