#!/usr/bin/env python3
"""对正在运行的 debate-timer 服务做“回看轨迹”真实计时端到端实测。

与 verify_live.py 同样使用真实墙钟与真实 HTTP，但专注本次新增的 Replay API：

  C. 跨回补时点 + 无人查询时到零的窗口：
     A 额度 4000ms，交麦后约 0.6s 对已实扣前缀补报 500ms 故障（回补在受理
     时点生效）；之后不做任何查询，等待回补后的余额在精确零时点耗尽；
     直接取 [0, 当前] 轨迹，断言：
       - 回补点位于“受理时点”而非故障区间起点，金额/报告 ID 与补报响应一致；
       - 轨迹重建出的 zero 点恰为“段起点 + 回补后总扣时”；
       - 回放本身不改账；随后第一次 GET /api/match 现场懒结算得到的 auto_zero
         时点与轨迹 zero 点**完全相等**；
       - 受理时点之前结束的子窗口不含退款（回补不提前显示）；
       - 同一窗口重复轨迹一致、相邻窗口在接缝状态相等。
  D. 到零 → 回补 → 重新交麦：
     A 额度 1500ms，交麦后不轮询直接等到零；轨迹标出零时点（== 段起点+1500）；
     对零段全区间补报退 1500；回补后、重新交麦前的轨迹区间 speaker=null 不扣；
     重新交麦后尾段按真实经过继续扣时。

另校验 /docs 与 /openapi.json 含 replay 路由。仅依赖 Python 标准库；
退出码 0 表示全部检查通过。

用法：
  python3 scripts/verify_replay.py [--base-url http://127.0.0.1:8000] [--timeout 20]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Optional


class Client:
    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")

    def call(self, method: str, path: str, body: Optional[dict] = None) -> tuple[int, Any]:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload: Any = json.loads(raw)
            except json.JSONDecodeError:
                payload = raw
            return exc.code, payload

    def wait_health(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                status, _ = self.call("GET", "/healthz")
                if status == 200:
                    return True
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.3)
        return False


class Report:
    def __init__(self) -> None:
        self.checks: list[tuple[str, bool, str]] = []
        self.failures = 0

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append((name, bool(ok), detail))
        if ok:
            print(f"  ✅ {name} {('— ' + detail) if detail else ''}")
        else:
            self.failures += 1
            print(f"  ❌ {name} — {detail}")

    def section(self, title: str) -> None:
        print(f"\n=== {title} ===")

    def summary(self) -> int:
        total = len(self.checks)
        passed = total - self.failures
        print(f"\n──────── Replay 结果：{passed}/{total} 项通过，{self.failures} 项失败 ────────")
        return 1 if self.failures else 0


NOW_RE = re.compile(r"当前已进行时长\s*(\d+)\s*ms")


def replay_safe(client: Client, start_ms: int, guess_end: int = 10_000_000) -> tuple[int, dict]:
    """取轨迹；若猜测终点超过服务端当前时长（409），按错误消息里的 now 重试。"""

    status, body = client.call(
        "GET", f"/api/match/replay?start_ms={start_ms}&end_ms={guess_end}"
    )
    if status == 409 and isinstance(body, dict):
        detail = body.get("detail") or {}
        msg = detail.get("message", "") if isinstance(detail, dict) else ""
        match = NOW_RE.search(msg)
        if match:
            now_ms = int(match.group(1))
            status, body = client.call(
                "GET", f"/api/match/replay?start_ms={start_ms}&end_ms={now_ms}"
            )
    return status, body if isinstance(body, dict) else {}


def point_at(traj: dict, at_ms: int) -> Optional[dict]:
    return next((p for p in traj.get("points", []) if p["at_ms"] == at_ms), None)


def find_point_kind(traj: dict, kind: str) -> Optional[dict]:
    for p in traj.get("points", []):
        if any(c["kind"] == kind for c in p["changes"]):
            return p
    return None


def scenario_docs(client: Client, rep: Report) -> None:
    rep.section("0. /docs 与 OpenAPI 暴露 Replay 路由")
    try:
        with urllib.request.urlopen(client.base + "/docs", timeout=10) as resp:
            docs_ok = resp.status == 200 and b"swagger" in resp.read(200_000).lower()
        rep.check("GET /docs 返回 Swagger UI", docs_ok)
    except Exception as exc:  # noqa: BLE001
        rep.check("GET /docs 返回 Swagger UI", False, repr(exc))

    status, spec = client.call("GET", "/openapi.json")
    paths = set(spec.get("paths", {})) if isinstance(spec, dict) else set()
    rep.check(
        "OpenAPI 包含 match/session 两个 replay 路由",
        status == 200
        and "/api/match/replay" in paths
        and "/api/sessions/{session_id}/replay" in paths,
        f"status={status}",
    )


def scenario_cross_refund_unqueried_zero(client: Client, rep: Report) -> None:
    rep.section("C. 跨回补时点 + 无人查询时到零（真实计时）")

    status, start = client.call(
        "POST", "/api/match/start",
        {"quota_a_ms": 4_000, "quota_b_ms": 60_000, "name": "replay-cross-refund-zero"},
    )
    rep.check("开场 A=4000ms", status == 201, f"status={status}")

    status, mic = client.call("POST", "/api/match/mic", {"side": "A"})
    rep.check("交麦 A", status == 200, f"status={status}")
    if status != 200:
        return
    mic_snap = mic
    seg_a = next((g for g in mic_snap.get("segments", []) if g["side"] == "A"), None)
    if not seg_a:
        rep.check("交麦响应含开放 A 段", False, str(mic_snap)[:200])
        return
    seg_start = seg_a["start_ms"]
    print(f"    A 段起点 seg_start={seg_start}ms（mic as_of={mic_snap.get('as_of_ms')}）")

    time.sleep(0.6)

    # 补报一个固定 500ms 的故障前缀（落在约 600ms 的已扣前缀内），
    # 受理时刻 t_acc 由服务端报告记录给出。
    fault_start = seg_start
    fault_end = seg_start + 500
    status, fault = client.call(
        "POST", "/api/match/faults",
        {"start_ms": fault_start, "end_ms": fault_end, "note": "replay-cross-500"},
    )
    rep.check("跨回补点故障补报受理 201", status == 201, f"status={status}")
    if status != 201:
        print("    响应：", fault)
        return
    t_acc = fault["report"]["reported_at_ms"]
    a_refund = sum(r["amount_ms"] for r in fault.get("refunds", []) if r["side"] == "A")
    rep.check("本次补报退 A 恰好 500ms", a_refund == 500, f"实际 A 退还 {a_refund}")
    rep.check("回补受理时点 reported_at_ms 落在故障区间之后", t_acc >= fault_end,
              f"reported_at={t_acc} fault=[{fault_start},{fault_end})")
    print(f"    回补受理时刻 t_acc={t_acc}ms；回补后 A 余时="
          f"{fault['snapshot']['remaining_a_ms']}")

    # 关键：此后不做任何查询/操作，等待回补后的余额耗尽（约再 3.9s）
    time.sleep(5.0)

    # 第一次取轨迹（409 时按消息中的 now 收紧终点；replay 本身不推进账）
    status, traj = replay_safe(client, 0)
    rep.check("GET /api/match/replay [0, 当前] 200 且契约字段齐全",
              status == 200 and all(k in traj for k in
              ("start_state", "end_state", "points", "intervals", "as_of_ms")),
              f"status={status}")
    if status != 200:
        print("    轨迹响应：", traj)
        return
    win_end = traj["end_ms"]

    # 重复取同一窗口：轨迹内容一致（as_of_ms 允许随请求时刻变化）
    _, traj_again = replay_safe(client, 0, guess_end=win_end)
    same_without_asof = {k: v for k, v in traj.items() if k != "as_of_ms"}
    again_without_asof = {k: v for k, v in traj_again.items() if k != "as_of_ms"}
    rep.check("同一窗口重复轨迹完全一致（只读、确定性）",
              traj_again.get("end_ms") == win_end and same_without_asof == again_without_asof,
              f"end={win_end} vs {traj_again.get('end_ms')}")

    # 回补点：at_ms 必须是受理时点 t_acc，而不是故障起点 seg_start
    rp = point_at(traj, t_acc)
    rep.check("轨迹在原受理时点 %dms 标出 refund 点" % t_acc,
              rp is not None and any(c["kind"] == "refund" for c in rp["changes"]),
              f"points={[p['at_ms'] for p in traj['points']]}")
    if rp:
        rc = next(c for c in rp["changes"] if c["kind"] == "refund")
        rf_a = sum(x["amount_ms"] for x in rc.get("refunds", []) if x["side"] == "A")
        rep.check("回补点明细金额/报告与补报响应一致（A+500）",
                  rc.get("report_id") == fault["report"]["id"] and rf_a == 500,
                  f"report={rc.get('report_id')} rfA={rf_a}")
        rep.check("回补点生效后 A 余时=补报快照余时且仍在发言",
                  rp["state"]["remaining_a_ms"] == fault["snapshot"]["remaining_a_ms"]
                  and rp["state"]["current_side"] == "A",
                  f"state={rp['state']}")

    # 推断的实际到零点（无人查询）
    zp = find_point_kind(traj, "zero")
    rep.check("轨迹标出 A 的实际到零 zero 点（即使期间无人查询）",
              zp is not None and zp["changes"][0].get("side") == "A",
              f"points={[(p['at_ms'], [c['kind'] for c in p['changes']]) for p in traj['points']]}")
    if not zp:
        return
    z_replay = zp["at_ms"]
    rep.check("zero 点状态为余时 0、无发言方、A 锁存",
              zp["state"]["remaining_a_ms"] == 0
              and zp["state"]["current_side"] is None
              and zp["state"]["zero_latched"]["A"] is True,
              f"state={zp['state']}")
    rep.check("时序：回补点(%d) 早于 到零点(%d)" % (t_acc, z_replay), t_acc < z_replay)

    # A 方区间扣时总和 == 零时点 - 段起点（回补不中断连续发言）
    charged_a = sum(iv["charged_ms"] for iv in traj["intervals"] if iv["speaker"] == "A")
    rep.check("A 区间扣时总和 == zero_at - segment.start",
              charged_a == z_replay - seg_start,
              f"charged_a={charged_a} z_replay={z_replay} seg_start={seg_start}")
    tail = traj["intervals"][-1]
    rep.check("窗口尾部为停表区间且不扣时",
              tail["speaker"] is None and tail["charged_ms"] == 0
              and tail["end_ms"] == win_end,
              f"tail={tail}")

    # 回补不提前显示：终点在受理时点之前 1ms 的子窗口，余额不含退款
    early_end = max(1, t_acc - 1)
    status, early = client.call(
        "GET", f"/api/match/replay?start_ms=0&end_ms={early_end}"
    )
    if status == 200:
        early_charged_a = sum(iv["charged_ms"] for iv in early["intervals"] if iv["speaker"] == "A")
        rep.check("受理前子窗口不含回补：end 余时 == 额度 − A 扣时",
                  early["end_state"]["remaining_a_ms"] == 4_000 - early_charged_a,
                  f"rem={early['end_state']['remaining_a_ms']} charged_a={early_charged_a}")
    else:
        rep.check("受理前子窗口查询 200", False, f"status={status} body={early}")

    # 相邻窗口接缝：[0,t_acc] 的 end_state == [t_acc, z_replay] 的 start_state
    _, w_left = client.call("GET", f"/api/match/replay?start_ms=0&end_ms={t_acc}")
    _, w_right = client.call("GET", f"/api/match/replay?start_ms={t_acc}&end_ms={z_replay}")
    if isinstance(w_left, dict) and isinstance(w_right, dict) and w_left.get("end_state"):
        rep.check("相邻窗口在接缝 %dms 的状态完全相等" % t_acc,
                  w_left["end_state"] == w_right["start_state"],
                  f"left_end={w_left.get('end_state')} right_start={w_right.get('start_state')}")
    else:
        rep.check("相邻窗口接缝核对", False, f"left={w_left} right={w_right}")

    # 回放只读：此后第一次现场 GET 触发懒结算，得到的 auto_zero 必须与轨迹零时点一致
    _, snap = client.call("GET", "/api/match")
    zero_seg = next((g for g in snap.get("segments", [])
                     if g["side"] == "A" and g["close_reason"] == "zero"), None)
    live_zero_events = [e for e in snap.get("events", []) if e["type"] == "auto_zero"]
    rep.check("回放后现场首次结算观察到同一零时点（段 end_ms == 轨迹 zero_at）",
              zero_seg is not None and zero_seg["end_ms"] == z_replay
              and zero_seg["charged_ms"] == z_replay - seg_start,
              f"zero_seg={zero_seg} replay_z={z_replay}")
    rep.check("现场 auto_zero 事件时点与轨迹推断完全相等（无人查询也被轨迹标出）",
              any(e["at_ms"] == z_replay for e in live_zero_events),
              f"auto_zero={[e['at_ms'] for e in live_zero_events]} replay={z_replay}")


def scenario_rehand_after_refund(client: Client, rep: Report) -> None:
    rep.section("D. 到零 → 回补 → 重新交麦（轨迹中的停表/续扣）")

    status, _ = client.call(
        "POST", "/api/match/start",
        {"quota_a_ms": 1_500, "quota_b_ms": 60_000, "name": "replay-rehand-rule"},
    )
    rep.check("新开一场 A=1500ms", status == 201, f"status={status}")

    status, mic = client.call("POST", "/api/match/mic", {"side": "A"})
    rep.check("交麦 A", status == 200, f"status={status}")
    seg = next((g for g in mic.get("segments", []) if g["side"] == "A"), None)
    if not seg:
        rep.check("交麦响应含 A 段", False, str(mic)[:200])
        return
    seg_start = seg["start_ms"]

    time.sleep(2.0)  # 远超 1500ms 零时点，且期间不轮询

    status, traj = replay_safe(client, 0)
    if status != 200:
        rep.check("到零窗口轨迹 200", False, f"status={status} body={traj}")
        return
    zp = find_point_kind(traj, "zero")
    rep.check("无人查询窗口标出 zero，且零时点 == 段起点 + 额度 1500",
              zp is not None and zp["at_ms"] == seg_start + 1_500,
              f"replay_zero={zp and zp['at_ms']} seg_start={seg_start}")
    z_at = zp["at_ms"] if zp else seg_start + 1_500

    # 对零段全区间补报 → 退 1500（服务端在此刻才懒结算出零）
    status, fault = client.call(
        "POST", "/api/match/faults",
        {"start_ms": seg_start, "end_ms": z_at, "note": "replay-rehand"},
    )
    rep.check("对零段全区间补报 201", status == 201, f"status={status}")
    if status != 201:
        print("    响应：", fault)
        return
    t_f = fault["report"]["reported_at_ms"]
    refund_a = sum(r["amount_ms"] for r in fault.get("refunds", []) if r["side"] == "A")
    rep.check("A 获退整段 1500ms", refund_a == 1_500, f"refund_a={refund_a}")
    rep.check("回补快照：余时 1500、无发言方、锁存保留",
              fault["snapshot"]["remaining_a_ms"] == 1_500
              and fault["snapshot"]["current_side"] is None
              and fault["snapshot"]["zero_latched"]["A"] is True,
              f"snap={fault['snapshot'].get('remaining_a_ms')}/{fault['snapshot'].get('current_side')}")

    time.sleep(0.5)  # 回补后故意不交麦

    # 重新交麦
    status, reopened = client.call("POST", "/api/match/mic", {"side": "A"})
    t_re = reopened.get("as_of_ms") if isinstance(reopened, dict) else None
    rep.check("回补后重新交麦 A 成功并清锁存",
              status == 200 and reopened.get("current_side") == "A"
              and reopened.get("zero_latched", {}).get("A") is False,
              f"status={status} as_of={t_re}")

    time.sleep(0.6)
    status, final = replay_safe(client, 0)
    if status != 200:
        rep.check("终态轨迹 200", False, f"status={status}")
        return

    # 回补点与重新交麦点都在轨迹中
    fp = point_at(final, t_f)
    mp = point_at(final, t_re) if t_re is not None else None
    rep.check("终态轨迹含回补点(@受理)与重新交麦点",
              fp is not None and any(c["kind"] == "refund" for c in fp["changes"])
              and mp is not None and any(c["kind"] == "mic" and c.get("side") == "A" for c in mp["changes"]),
              f"t_f={t_f} t_re={t_re} points={[p['at_ms'] for p in final['points']]}")

    # [回补受理, 重新交麦) 区间：speaker=null、charged=0（拿回时间也不自动开表）
    gap = next((iv for iv in final["intervals"]
                if iv["start_ms"] == t_f and iv["end_ms"] == t_re), None)
    rep.check("回补→重新交麦之间的区间停表不扣",
              gap is not None and gap["speaker"] is None and gap["charged_ms"] == 0,
              f"gap={gap}")

    # 重新交麦后的尾段：A 发言并按真实经过扣约 600ms
    tail_a = [iv for iv in final["intervals"] if iv["speaker"] == "A" and iv["start_ms"] >= (t_re or 0)]
    tail = tail_a[-1] if tail_a else None
    rep.check("重新交麦后尾段按录像经过扣时（约 600ms，容忍调度）",
              tail is not None and 300 <= tail["charged_ms"] <= 1_200,
              f"tail={tail}")

    status, stopped = client.call("POST", "/api/match/stop", {})
    rep.check("收尾停表", status == 200 and stopped.get("current_side") is None, f"status={status}")


def main() -> int:
    parser = argparse.ArgumentParser(description="debate-timer Replay 回看轨迹真实计时实测")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--wait-health", type=float, default=20.0)
    args = parser.parse_args()

    client = Client(args.base_url)
    rep = Report()
    print(f"目标服务：{args.base_url}")
    if not client.wait_health(args.wait_health):
        print(f"❌ 服务在 {args.wait_health}s 内未通过 /healthz，请先启动：docker compose up --build")
        return 2

    scenario_docs(client, rep)
    scenario_cross_refund_unqueried_zero(client, rep)
    scenario_rehand_after_refund(client, rep)
    return rep.summary()


if __name__ == "__main__":
    sys.exit(main())
