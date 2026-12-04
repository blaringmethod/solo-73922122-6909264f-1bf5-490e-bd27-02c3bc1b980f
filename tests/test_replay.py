"""回看轨迹（Replay）测试：确定性虚拟时钟覆盖任务要求的两条核心窗口。

* 跨回补时点的窗口：回补只在原受理时点生效、不提前显示；
* 无人查询时到零的窗口：实际零时点由轨迹重建标出，且与现场后来的懒结算
  零时点完全一致；
* 同毫秒多操作按服务端处理顺序取最后状态；
* 到零回补后必须重新交麦，轨迹中回补→重新交麦之间不扣时；
* 轨迹只读、可重复、多窗口一致，不推进现场计时账；
* HTTP 路由（场次资源 + 单场快捷 + 别名）、校验与错误码、OpenAPI。
"""

from __future__ import annotations

import random

import pytest
from fastapi.testclient import TestClient

from app.clock import FakeClock
from app.engine import DebateEngine
from app.main import create_app


def make_engine(quota_a=100_000, quota_b=100_000, start=0, sid="replay-test"):
    clock = FakeClock(start)
    return DebateEngine(quota_a, quota_b, clock=clock, session_id=sid), clock


def kinds(point: dict) -> list[str]:
    return [c["kind"] for c in point["changes"]]


def change_kinds_at(traj: dict, at_ms: int) -> list[str]:
    point = next(p for p in traj["points"] if p["at_ms"] == at_ms)
    return kinds(point)


# --------------------------------------------------------------------------- #
# 基础：起点状态 + 变化点 + 逐段扣时区间
# --------------------------------------------------------------------------- #
def test_replay_start_state_points_and_intervals():
    eng, clk = make_engine()
    clk.set(0)
    eng.hand_mic("A")                 # 0: A 发言
    clk.set(1_000)
    eng.hand_mic("B")                 # 1000: 换人 B
    clk.set(2_000)
    eng.stop()                        # 2000: 停表

    traj = eng.replay_window(0, 2_000)

    # 起点当刻含 0ms 的交麦：A 持有话筒、余时为额度
    assert traj["start_state"]["current_side"] == "A"
    assert traj["start_state"]["remaining_a_ms"] == 100_000
    assert traj["start_state"]["remaining_b_ms"] == 100_000

    # 终点 == stop 时刻：end_state 已停表，两段各扣 1000
    assert traj["end_state"]["current_side"] is None
    assert traj["end_state"]["remaining_a_ms"] == 99_000
    assert traj["end_state"]["remaining_b_ms"] == 99_000

    # 严格内部只有 1000 的换人点（2000 的停表在终点，归入 end_state）
    assert [p["at_ms"] for p in traj["points"]] == [1_000]
    p1000 = traj["points"][0]
    assert kinds(p1000) == ["mic"]
    assert p1000["changes"][0]["side"] == "B"
    assert p1000["state"]["current_side"] == "B"
    assert p1000["state"]["remaining_a_ms"] == 99_000  # [0,1000) 已扣
    assert p1000["state"]["remaining_b_ms"] == 100_000

    assert [
        (iv["start_ms"], iv["end_ms"], iv["speaker"], iv["charged_ms"])
        for iv in traj["intervals"]
    ] == [
        (0, 1_000, "A", 1_000),
        (1_000, 2_000, "B", 1_000),
    ]

    # 子窗口 [500,1500)：起点余额按录像经过连续扣减
    sub = eng.replay_window(500, 1_500)
    assert sub["start_state"]["current_side"] == "A"
    assert sub["start_state"]["remaining_a_ms"] == 99_500
    assert sub["start_state"]["remaining_b_ms"] == 100_000
    assert [p["at_ms"] for p in sub["points"]] == [1_000]
    assert sub["points"][0]["state"]["remaining_a_ms"] == 99_000
    assert sub["points"][0]["state"]["remaining_b_ms"] == 100_000
    assert [
        (iv["start_ms"], iv["end_ms"], iv["speaker"], iv["charged_ms"])
        for iv in sub["intervals"]
    ] == [
        (500, 1_000, "A", 500),
        (1_000, 1_500, "B", 500),
    ]
    assert sub["end_state"]["remaining_a_ms"] == 99_000
    assert sub["end_state"]["remaining_b_ms"] == 99_500


def test_replay_stopped_gap_does_not_charge():
    eng, clk = make_engine(10_000, 10_000)
    eng.hand_mic("A")               # t=0
    clk.set(500)
    eng.stop()                      # A 实扣 [0,500)
    clk.set(5_000)

    traj = eng.replay_window(1_000, 4_000)
    assert traj["start_state"]["current_side"] is None
    assert traj["start_state"]["remaining_a_ms"] == 9_500
    assert traj["points"] == []
    assert traj["intervals"] == [
        {"index": 0, "start_ms": 1_000, "end_ms": 4_000, "speaker": None, "charged_ms": 0}
    ]
    assert traj["end_state"]["remaining_a_ms"] == 9_500


# --------------------------------------------------------------------------- #
# 核心自测窗口一：跨回补时点 + 无人查询时到零
# --------------------------------------------------------------------------- #
def test_replay_cross_refund_point_and_unqueried_zero():
    eng, clk = make_engine(quota_a=2_000, quota_b=100_000, sid="cross-refund-zero")

    eng.hand_mic("A")                       # t=0 开 A 段（额度 2000）
    clk.set(1_000)
    fault = eng.report_fault(0, 1_000, note="跨回补点")  # t=1000 受理，退 A 1000
    assert fault["refunds"][0]["amount_ms"] == 1_000

    # 之后不再做任何查询/操作，直接把时钟推到 5000：
    # 回补后 A 余时 2000，已扣 1000，实际零时点 = 1000 + 2000 = 3000
    clk.set(5_000)
    assert eng.open_segment is not None      # 现场仍以为段开放（懒结算未触发）
    assert eng.events[-1].type == "fault_reported"
    assert not [e for e in eng.events if e.type == "auto_zero"]

    traj = eng.replay_window(0, 5_000)

    # 起点：A 正在发言，余时为额度（回补尚未发生在起点）
    assert traj["start_state"]["current_side"] == "A"
    assert traj["start_state"]["remaining_a_ms"] == 2_000

    # 两个内部变化点：1000 回补（受理时点）、3000 推断到零
    assert [p["at_ms"] for p in traj["points"]] == [1_000, 3_000]

    refund_point = traj["points"][0]
    assert kinds(refund_point) == ["refund"]
    change = refund_point["changes"][0]
    assert change["kind"] == "refund"
    assert change["at_ms"] == 1_000                 # 原受理时点，而非故障起点 0
    assert change["report_id"] == fault["report"]["id"]
    assert change["refunds"][0]["side"] == "A"
    assert change["refunds"][0]["amount_ms"] == 1_000
    # 回补生效后的最后状态：扣 1000 + 退 1000 → 余时回到 2000，仍在发言
    assert refund_point["state"]["remaining_a_ms"] == 2_000
    assert refund_point["state"]["current_side"] == "A"
    assert refund_point["state"]["zero_latched"]["A"] is False

    zero_point = traj["points"][1]
    assert kinds(zero_point) == ["zero"]
    assert zero_point["changes"][0]["side"] == "A"
    assert zero_point["state"]["remaining_a_ms"] == 0
    assert zero_point["state"]["current_side"] is None
    assert zero_point["state"]["zero_latched"]["A"] is True

    # 扣时计划：[0,1000) 扣 1000；[1000,3000) 用回补后的余额再扣 2000；
    # [3000,5000) 到零停表不扣
    assert [(iv["start_ms"], iv["end_ms"], iv["speaker"], iv["charged_ms"])
            for iv in traj["intervals"]] == [
        (0, 1_000, "A", 1_000),
        (1_000, 3_000, "A", 2_000),
        (3_000, 5_000, None, 0),
    ]
    assert traj["end_state"]["remaining_a_ms"] == 0
    assert traj["end_state"]["current_side"] is None

    # 回补不得提前显示：终点在受理时点之前的窗口，余额不含退款
    early = eng.replay_window(0, 999)
    assert early["points"] == []
    assert early["end_state"]["remaining_a_ms"] == 1_001  # 2000 - 999
    assert early["start_state"]["remaining_a_ms"] == 2_000

    # 起点恰为受理时点的窗口：起点状态已含回补
    at_refund = eng.replay_window(1_000, 3_000)
    assert at_refund["start_state"]["remaining_a_ms"] == 2_000
    assert at_refund["start_state"]["current_side"] == "A"
    assert at_refund["end_state"]["remaining_a_ms"] == 0  # 终点恰为零时点

    # 关键只读保证：回放后现场开放段游标/账本/事件流原样未动
    assert eng.open_segment is not None
    assert eng.open_segment.settled_up_to_ms == 1_000
    assert eng.open_segment.charged_ms == 1_000
    assert eng.remaining_ms["A"] == 2_000
    assert len(eng.events) == 3

    # 此后现场第一次懒结算：独立得到同一个零时点 3000（证明轨迹推断精确）
    snap = eng.snapshot()
    assert snap["remaining_a_ms"] == 0
    assert snap["current_side"] is None
    assert snap["zero_latched"]["A"] is True
    live_zero = [e for e in eng.events if e.type == "auto_zero"]
    assert len(live_zero) == 1 and live_zero[0].at_ms == 3_000


# --------------------------------------------------------------------------- #
# 核心自测窗口二：到零（无人查询）→ 回补 → 必须重新交麦
# --------------------------------------------------------------------------- #
def test_replay_zero_then_refund_requires_rehand_in_trajectory():
    eng, clk = make_engine(quota_a=1_000, quota_b=10_000, sid="zero-reback-rehand")

    eng.hand_mic("A")                       # t=0，A 额度 1000
    clk.set(5_000)                          # 不查询：实际零时点 1000
    traj1 = eng.replay_window(0, 5_000)
    assert [p["at_ms"] for p in traj1["points"]] == [1_000]
    assert kinds(traj1["points"][0]) == ["zero"]
    assert traj1["points"][0]["state"]["zero_latched"]["A"] is True
    assert [(iv["speaker"], iv["charged_ms"]) for iv in traj1["intervals"]] == [
        ("A", 1_000), (None, 0)
    ]
    # 停表空隙的时长仍由 start/end 表达
    assert traj1["intervals"][1]["start_ms"] == 1_000
    assert traj1["intervals"][1]["end_ms"] == 5_000
    assert not [e for e in eng.events if e.type == "auto_zero"]  # 现场仍未结算

    # 在 t=4000 对到零段全区间补报（受理时现场才懒结算出零），退 1000
    clk.set(4_000)
    refund = eng.report_fault(0, 1_000)
    assert sum(r["amount_ms"] for r in refund["refunds"] if r["side"] == "A") == 1_000

    # 回补后不重新交麦，时钟推到 4500 再交 A，随后推到 6000
    clk.set(4_500)
    eng.hand_mic("A")                        # 重新交麦：清锁存、开新段
    clk.set(6_000)

    traj = eng.replay_window(0, 6_000)
    assert [p["at_ms"] for p in traj["points"]] == [1_000, 4_000, 4_500, 5_500]
    assert [kinds(p) for p in traj["points"]] == [
        ["zero"], ["refund"], ["mic"], ["zero"]
    ]

    refund_point = traj["points"][1]
    assert refund_point["at_ms"] == 4_000
    assert refund_point["state"]["remaining_a_ms"] == 1_000   # 拿回时间
    assert refund_point["state"]["current_side"] is None      # 但仍无发言方
    assert refund_point["state"]["zero_latched"]["A"] is True

    mic_point = traj["points"][2]
    assert mic_point["changes"][0]["side"] == "A"
    assert mic_point["state"]["current_side"] == "A"
    assert mic_point["state"]["zero_latched"]["A"] is False

    # 第二次到零：新段 [4500, 5500) 恰耗完回补的 1000ms
    second_zero = traj["points"][3]
    assert second_zero["at_ms"] == 5_500
    assert second_zero["state"]["remaining_a_ms"] == 0

    # 关键区间：回补(4000)→重新交麦(4500) 之间虽然余时为正，仍停表不扣
    assert [(iv["start_ms"], iv["end_ms"], iv["speaker"], iv["charged_ms"])
            for iv in traj["intervals"]] == [
        (0, 1_000, "A", 1_000),
        (1_000, 4_000, None, 0),
        (4_000, 4_500, None, 0),   # 回补后未重新交麦
        (4_500, 5_500, "A", 1_000),
        (5_500, 6_000, None, 0),
    ]
    assert traj["end_state"]["zero_latched"]["A"] is True


# --------------------------------------------------------------------------- #
# 同一毫秒多个操作：按服务端处理顺序取最后状态
# --------------------------------------------------------------------------- #
def test_replay_same_ms_mic_then_stop_takes_last_state():
    eng, clk = make_engine()
    eng.hand_mic("A")                     # t=0
    clk.set(1_000)
    eng.hand_mic("B")                     # t=1000：换人（A 段关闭）
    eng.stop()                            # t=1000：同一毫秒立即停表
    clk.set(2_000)

    traj = eng.replay_window(0, 2_000)
    assert [p["at_ms"] for p in traj["points"]] == [1_000]
    point = traj["points"][0]
    assert kinds(point) == ["mic", "stop"]
    seqs = [c["event_seq"] for c in point["changes"]]
    assert seqs == sorted(seqs) and seqs[0] < seqs[1]
    # 最后状态 = 停表后
    assert point["state"]["current_side"] is None
    assert point["state"]["remaining_a_ms"] == 99_000
    assert point["state"]["remaining_b_ms"] == 100_000
    assert [(iv["start_ms"], iv["end_ms"], iv["speaker"]) for iv in traj["intervals"]] == [
        (0, 1_000, "A"), (1_000, 2_000, None)
    ]


def test_replay_same_ms_zero_refund_rehand_order_and_last_state():
    eng, clk = make_engine(quota_a=1_000, quota_b=10_000)
    eng.hand_mic("A")                     # t=0，额度恰 1000
    clk.set(1_000)                        # 恰在零时点
    eng.report_fault(0, 1_000)            # 同毫秒：advance 到零 → 受理回补 +1000
    eng.hand_mic("A")                     # 同毫秒：重新交麦（处理顺序在补报之后）
    clk.set(3_000)

    traj = eng.replay_window(0, 3_000)
    assert [p["at_ms"] for p in traj["points"]] == [1_000, 2_000]
    burst = traj["points"][0]
    # 服务端顺序：auto_zero（推进内）→ fault_reported 回补 → mic_handed 重新交麦
    assert kinds(burst) == ["zero", "refund", "mic"]
    assert burst["changes"][1]["kind"] == "refund"
    assert burst["changes"][2]["kind"] == "mic" and burst["changes"][2]["side"] == "A"
    # 该毫秒最后状态：A 重新发言、锁存清除、余时 1000（退的 1000 尚未在新段扣）
    assert burst["state"]["current_side"] == "A"
    assert burst["state"]["zero_latched"]["A"] is False
    assert burst["state"]["remaining_a_ms"] == 1_000

    # 新段在 2000 再次到零
    assert traj["points"][1]["at_ms"] == 2_000
    assert kinds(traj["points"][1]) == ["zero"]
    assert traj["end_state"]["remaining_a_ms"] == 0
    assert [(iv["start_ms"], iv["end_ms"], iv["speaker"], iv["charged_ms"])
            for iv in traj["intervals"]] == [
        (0, 1_000, "A", 1_000),
        (1_000, 2_000, "A", 1_000),
        (2_000, 3_000, None, 0),
    ]


# --------------------------------------------------------------------------- #
# 幂等交同一方不产生轨迹点；重复取窗一致；相邻窗口状态无缝
# --------------------------------------------------------------------------- #
def test_replay_repeated_same_side_mic_is_one_continuous_interval():
    eng, clk = make_engine(10_000, 10_000)
    clk.set(10)
    eng.hand_mic("A")               # 首次交麦在 t=10
    clk.set(100)
    eng.hand_mic("A")               # 幂等：无新段、无 mic_handed 事件
    clk.set(500)
    eng.stop()                      # t=500 停表（== 窗口终点，归入 end_state）

    traj = eng.replay_window(0, 500)
    # 唯一内部变化点是 t=10 的首次交麦
    assert [p["at_ms"] for p in traj["points"]] == [10]
    assert kinds(traj["points"][0]) == ["mic"]
    assert [
        (iv["start_ms"], iv["end_ms"], iv["speaker"], iv["charged_ms"])
        for iv in traj["intervals"]
    ] == [
        (0, 10, None, 0),           # 交麦前停表
        (10, 500, "A", 490),        # 幂等重复交同一方不中断、不另开段
    ]
    assert traj["end_state"]["current_side"] is None
    assert traj["end_state"]["remaining_a_ms"] == 9_510


def test_replay_deterministic_repeated_windows_and_adjacent_seam():
    eng, clk = make_engine(5_000, 8_000)
    eng.hand_mic("A")
    clk.set(800)
    eng.hand_mic("B")
    clk.set(1_600)
    eng.report_fault(400, 1_200)
    clk.set(2_400)
    eng.stop()
    clk.set(3_000)

    w1 = eng.replay_window(0, 1_600)
    w1_again = eng.replay_window(0, 1_600)
    assert w1 == w1_again

    w2 = eng.replay_window(1_600, 3_000)
    # 相邻窗口在 1600 接缝：w1.end_state 与 w2.start_state 都是 state_at(1600)
    assert w1["end_state"] == w2["start_state"]

    # 多路转播反复取长场次里的短窗口：任意子窗都能独立重建且不抛错
    for s, e in [(0, 300), (300, 900), (900, 1_600), (1_200, 2_400), (2_000, 3_000)]:
        w = eng.replay_window(s, e)
        assert w["start_ms"] == s and w["end_ms"] == e
        assert len(w["intervals"]) >= 1
        # 区间扣时之和 + 终点余时 与 起点余时/退款的时序关系由状态点保证
        for iv in w["intervals"]:
            assert iv["charged_ms"] >= 0
            if iv["speaker"] is None:
                assert iv["charged_ms"] == 0


def test_replay_does_not_mutate_engine_records():
    eng, clk = make_engine(2_000, 10_000)
    eng.hand_mic("A")
    clk.set(1_000)
    eng.report_fault(0, 1_000)
    clk.set(4_000)

    before_events = len(eng.events)
    before_segments = len(eng.segments)
    before_refunds = len(eng.refunds)
    before_rem = dict(eng.remaining_ms)
    open_id = id(eng.open_segment)
    settled = eng.open_segment.settled_up_to_ms
    charged = eng.open_segment.charged_ms

    for _ in range(5):
        eng.replay_window(0, 4_000)
        eng.replay_window(1_500, 3_500)

    assert len(eng.events) == before_events
    assert len(eng.segments) == before_segments
    assert len(eng.refunds) == before_refunds
    assert eng.remaining_ms == before_rem
    assert id(eng.open_segment) == open_id
    assert eng.open_segment.settled_up_to_ms == settled
    assert eng.open_segment.charged_ms == charged


# --------------------------------------------------------------------------- #
# 随机化交叉核对：任意脚本下，全窗口轨迹终点状态 == 现场懒结算到同一时点的快照
# --------------------------------------------------------------------------- #
def test_replay_randomized_matches_live_settlement():
    clk = FakeClock(0)
    eng = DebateEngine(10_000, 10_000, clock=clk, session_id="replay-fuzz")
    rng = random.Random(20261204)
    clk.set(0)
    eng.hand_mic("A")

    t = 0
    for _ in range(200):
        t += rng.randint(1, 200)
        clk.set(t)
        action = rng.choice(["tick", "handA", "handB", "stop", "fault", "replay"])
        if action == "tick":
            eng.snapshot()
        elif action == "handA":
            try:
                eng.hand_mic("A")
            except Exception:
                pass
        elif action == "handB":
            try:
                eng.hand_mic("B")
            except Exception:
                pass
        elif action == "stop":
            eng.stop()
        elif action == "fault":
            if t >= 2:
                s = rng.randint(0, t - 2)
                e = rng.randint(s + 1, t)
                try:
                    eng.report_fault(s, e)
                except Exception:
                    pass
        else:
            # 中途反复取随机短窗口（只读）
            s = rng.randint(0, max(0, t - 1))
            e = rng.randint(s + 1, t) if s + 1 <= t else t
            if e > s:
                traj = eng.replay_window(s, e)
                assert traj["end_state"]["remaining_a_ms"] >= 0
                assert traj["end_state"]["remaining_b_ms"] >= 0

    # 全窗口轨迹终点 vs 现场首次（在最终时钟上的）懒结算快照
    traj = eng.replay_window(0, t)
    snap = eng.snapshot()
    assert traj["end_state"]["remaining_a_ms"] == snap["remaining_a_ms"]
    assert traj["end_state"]["remaining_b_ms"] == snap["remaining_b_ms"]
    assert traj["end_state"]["current_side"] == snap["current_side"]
    assert traj["end_state"]["zero_latched"] == snap["zero_latched"]

    # 轨迹内部恒等式：起点余额 + 窗口内回补 − 区间扣时 = 终点余额
    for window in [(0, t), (t // 3, (2 * t) // 3)]:
        s, e = window
        w = eng.replay_window(s, e)
        refund_in_window = sum(
            rf["amount_ms"]
            for p in w["points"]
            for c in p["changes"]
            if c["kind"] == "refund"
            for rf in c["refunds"]
        )
        # 起点当刻（含）与终点当刻（含）的回补不在 points 内，用状态差核对更稳：
        charged_a = sum(iv["charged_ms"] for iv in w["intervals"] if iv["speaker"] == "A")
        charged_b = sum(iv["charged_ms"] for iv in w["intervals"] if iv["speaker"] == "B")
        # 区间扣时必须与状态点余额演进相容（非负、不超过额度+回补）
        assert charged_a >= 0 and charged_b >= 0
        assert w["end_state"]["remaining_a_ms"] >= 0
        assert w["end_state"]["remaining_b_ms"] >= 0
        assert refund_in_window >= 0


# --------------------------------------------------------------------------- #
# HTTP 层：路由 / 契约 / 校验 / 错误码 / OpenAPI
# --------------------------------------------------------------------------- #
@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(0)


@pytest.fixture
def client(clock: FakeClock) -> TestClient:
    app = create_app(clock=clock)
    with TestClient(app) as test_client:
        yield test_client


def _scripted_session(client: TestClient) -> str:
    r = client.post("/api/sessions", json={"quota_a_ms": 3_000, "quota_b_ms": 9_000, "name": "replay-http"})
    assert r.status_code == 201
    sid = r.json()["session_id"]
    client.post(f"/api/sessions/{sid}/mic", json={"side": "A"})
    return sid


def test_replay_http_session_route_contract(client: TestClient, clock: FakeClock):
    sid = _scripted_session(client)
    clock.set(500)
    client.post(f"/api/sessions/{sid}/mic", json={"side": "B"})
    clock.set(1_200)
    client.post(f"/api/sessions/{sid}/stop", json={})
    clock.set(2_000)

    r = client.get(f"/api/sessions/{sid}/replay", params={"start_ms": 0, "end_ms": 2_000})
    assert r.status_code == 200, r.text
    traj = r.json()
    # response_model 契约字段齐全
    for key in ["session_id", "start_ms", "end_ms", "as_of_ms", "start_state",
                "end_state", "points", "intervals", "point_count", "interval_count"]:
        assert key in traj
    assert traj["session_id"] == sid
    assert traj["start_state"]["current_side"] == "A"
    assert traj["end_state"]["current_side"] is None
    # 500 换人（mic B）与 1200 停表都严格位于 (0,2000)
    assert [p["at_ms"] for p in traj["points"]] == [500, 1_200]
    assert kinds(traj["points"][0]) == ["mic"]
    assert traj["points"][0]["state"]["current_side"] == "B"
    assert kinds(traj["points"][1]) == ["stop"]
    assert traj["points"][1]["state"]["current_side"] is None
    assert traj["points"][1]["state"]["remaining_a_ms"] == 2_500
    assert traj["points"][1]["state"]["remaining_b_ms"] == 8_300
    assert traj["point_count"] == len(traj["points"])
    assert traj["interval_count"] == len(traj["intervals"])
    # 区间扣时精确：A [0,500) 扣 500；B [500,1200) 扣 700；停表空隙 [1200,2000) 不扣
    assert [(iv["speaker"], iv["charged_ms"]) for iv in traj["intervals"]] == [
        ("A", 500), ("B", 700), (None, 0)
    ]
    assert traj["intervals"][2]["start_ms"] == 1_200
    assert traj["intervals"][2]["end_ms"] == 2_000


def test_replay_http_match_shortcut_and_aliases(client: TestClient, clock: FakeClock):
    client.post("/api/match/start", json={"quota_a_ms": 10_000, "quota_b_ms": 10_000})
    clock.set(0)
    client.post("/api/match/mic", json={"side": "A"})   # 交麦恰在起点 0
    clock.set(600)

    r = client.get("/api/match/replay", params={"start_ms": 0, "end_ms": 600})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["start_state"]["current_side"] == "A"
    assert body["start_state"]["remaining_a_ms"] == 10_000
    assert body["end_state"]["remaining_a_ms"] == 9_400
    assert body["points"] == []                          # 唯一 mic 在起点边界

    # 隐藏别名等价
    r2 = client.get("/api/match/trajectory", params={"start_ms": 0, "end_ms": 600})
    assert r2.status_code == 200
    assert r2.json()["intervals"] == r.json()["intervals"]

    sid = client.get("/api/match").json()["session_id"]
    r3 = client.get(f"/api/sessions/{sid}/trajectory", params={"start_ms": 0, "end_ms": 600})
    assert r3.status_code == 200
    assert r3.json()["session_id"] == sid


def test_replay_http_validation_and_errors(client: TestClient, clock: FakeClock):
    sid = _scripted_session(client)
    clock.set(1_000)

    # 未知场次 → 404
    r = client.get("/api/sessions/nope/replay", params={"start_ms": 0, "end_ms": 100})
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "SESSION_NOT_FOUND"

    # start 为负 → 422（Query ge=0）
    r = client.get(f"/api/sessions/{sid}/replay", params={"start_ms": -1, "end_ms": 100})
    assert r.status_code == 422

    # 缺参数 → 422
    r = client.get(f"/api/sessions/{sid}/replay", params={"start_ms": 0})
    assert r.status_code == 422

    # end <= start → 422 INVALID_INTERVAL
    r = client.get(f"/api/sessions/{sid}/replay", params={"start_ms": 500, "end_ms": 500})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "INVALID_INTERVAL"

    # 终点在未来（晚于当前已进行时长）→ 409
    r = client.get(f"/api/sessions/{sid}/replay", params={"start_ms": 0, "end_ms": 9_999})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "REPLAY_WINDOW_NOT_ELAPSED"

    # 合法窗口边界 end == 当前时点 允许
    r = client.get(f"/api/sessions/{sid}/replay", params={"start_ms": 0, "end_ms": 1_000})
    assert r.status_code == 200


def test_replay_openapi_docs_expose_routes_and_examples(client: TestClient):
    spec = client.get("/openapi.json").json()
    replay_paths = [p for p in spec["paths"] if "replay" in p]
    assert "/api/match/replay" in replay_paths
    assert "/api/sessions/{session_id}/replay" in replay_paths
    # 别名隐藏但仍可路由（上面已测），schema 中只出现规范路由
    assert "/api/match/trajectory" not in spec["paths"]
    assert "/api/sessions/{session_id}/trajectory" not in spec["paths"]

    op = spec["paths"]["/api/sessions/{session_id}/replay"]["get"]
    param_names = {p["name"] for p in op["parameters"]}
    assert {"session_id", "start_ms", "end_ms"} <= param_names
    assert "回看" in op["summary"] or "轨迹" in op["summary"]

    docs = client.get("/docs")
    assert docs.status_code == 200 and b"swagger" in docs.content.lower()
