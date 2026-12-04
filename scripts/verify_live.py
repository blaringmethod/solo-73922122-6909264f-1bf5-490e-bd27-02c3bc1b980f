#!/usr/bin/env python3
"""对正在运行的 debate-timer 服务做真实计时端到端实测。

覆盖任务要求的两条关键路径（使用真实墙钟与真实 HTTP）：
  A. 跨双方、跨多次交麦的重叠故障回补，且重叠补报只退一次；
  B. 一方到零自动停表 → 未回补交麦被拒 → 回补 → 查询期间余时稳定、
     当前发言方不变 → 重新交麦后才继续扣时。

另外校验 /docs 与 /openapi.json 可访问、快照恒等式与“并集独立重算”。

用法：
  python3 scripts/verify_live.py [--base-url http://127.0.0.1:8000] [--timeout 20]

仅依赖 Python 标准库；退出码 0 表示全部检查通过。
"""

from __future__ import annotations

import argparse
import json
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
            except Exception:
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
        print(f"\n──────── 结果：{passed}/{total} 项通过，{self.failures} 项失败 ────────")
        return 1 if self.failures else 0


def overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> int:
    return max(0, min(a_end, b_end) - max(a_start, b_start))


def merge_union(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    ordered = sorted((s, e) for s, e in intervals if e > s)
    merged: list[list[int]] = []
    for s, e in ordered:
        if not merged or s > merged[-1][1]:
            merged.append([s, e])
        elif e > merged[-1][1]:
            merged[-1][1] = e
    return [(s, e) for s, e in merged]


def refund_totals(result: dict) -> dict[str, int]:
    totals = {"A": 0, "B": 0}
    for rf in result.get("refunds", []):
        totals[rf["side"]] += rf["amount_ms"]
    return totals


def wait_for_state(
    client: Client,
    predicate,
    timeout: float = 8.0,
    interval: float = 0.1,
) -> Optional[dict]:
    deadline = time.monotonic() + timeout
    last: Optional[dict] = None
    while time.monotonic() < deadline:
        status, snap = client.call("GET", "/api/match")
        if status == 200 and isinstance(snap, dict):
            last = snap
            if predicate(snap):
                return snap
        time.sleep(interval)
    return last


def scenario_docs(client: Client, rep: Report) -> None:
    rep.section("0. /docs 与 OpenAPI 可访问")
    try:
        with urllib.request.urlopen(client.base + "/docs", timeout=10) as resp:
            docs_ok = resp.status == 200 and b"swagger" in resp.read(200000).lower()
        rep.check("GET /docs 返回 Swagger UI", docs_ok)
    except Exception as exc:  # noqa: BLE001
        rep.check("GET /docs 返回 Swagger UI", False, repr(exc))

    status, spec = client.call("GET", "/openapi.json")
    paths = set(spec.get("paths", {})) if isinstance(spec, dict) else set()
    rep.check(
        "OpenAPI 包含 match 与 sessions 路由",
        status == 200 and "/api/match/faults" in paths and "/api/sessions/{session_id}/mic" in paths,
        f"status={status}",
    )


def scenario_cross_side_overlap(client: Client, rep: Report) -> None:
    rep.section("A. 跨双方的重叠回补（真实计时）")

    status, start = client.call(
        "POST", "/api/match/start",
        {"quota_a_ms": 120_000, "quota_b_ms": 120_000, "name": "verify-cross-overlap"},
    )
    rep.check("开场 POST /api/match/start", status == 201, f"status={status}")

    status, _ = client.call("POST", "/api/match/mic", {"side": "A"})
    rep.check("交麦 A", status == 200, f"status={status}")
    time.sleep(0.8)

    status, mic_b = client.call("POST", "/api/match/mic", {"side": "B"})
    rep.check("约 0.8s 后交麦 B（A 段关闭）", status == 200, f"status={status}")
    time.sleep(0.8)

    status, _ = client.call("POST", "/api/match/stop", {})
    rep.check("停表（B 段关闭）", status == 200, f"status={status}")

    _, snap = client.call("GET", "/api/match")
    seg_a = next((g for g in snap["segments"] if g["side"] == "A" and g["close_reason"] == "handoff"), None)
    seg_b = next((g for g in snap["segments"] if g["side"] == "B" and g["close_reason"] == "stop"), None)
    rep.check("取到 A/B 两个已关闭发言段", seg_a is not None and seg_b is not None,
              f"A={seg_a} B={seg_b}")
    if not seg_a or not seg_b:
        return

    a0, a_end = seg_a["start_ms"], seg_a["start_ms"] + seg_a["charged_ms"]
    b0, b_end = seg_b["start_ms"], seg_b["start_ms"] + seg_b["charged_ms"]
    rep.check("两段在换人边界相接", a_end == b0, f"A_end={a_end} B_start={b0}")
    print(f"    实测段：A [{a0},{a_end}) 实扣 {seg_a['charged_ms']}ms；"
          f"B [{b0},{b_end}) 实扣 {seg_b['charged_ms']}ms；as_of={snap['as_of_ms']}")

    margin = 250
    f1s, f1e = a0 + margin, b_end - margin
    rep.check("构造的首报区间跨越双方且为过去时段",
              f1s < a_end and b0 < f1e and f1e <= snap["as_of_ms"],
              f"fault1=[{f1s},{f1e})")

    status, r1 = client.call("POST", "/api/match/faults",
                             {"start_ms": f1s, "end_ms": f1e, "note": "verify-cross-1"})
    rep.check("首报受理 201", status == 201, f"status={status}")
    if status != 201:
        print("    响应：", r1)
        return

    exp_a = overlap(f1s, f1e, a0, a_end)
    exp_b = overlap(f1s, f1e, b0, b_end)
    act1 = refund_totals(r1)
    rep.check("首报按实扣重叠分别退还 A/B（精确等于段区间重叠）",
              act1["A"] == exp_a and act1["B"] == exp_b and exp_a > 0 and exp_b > 0,
              f"期望 A+{exp_a}/B+{exp_b}，实际 A+{act1['A']}/B+{act1['B']}")
    rep.check("首报产生两笔退还且分属两个段",
              len(r1["refunds"]) == 2 and {rf["segment_id"] for rf in r1["refunds"]} ==
              {seg_a["id"], seg_b["id"]},
              f"refunds={[(r['side'], r['amount_ms']) for r in r1['refunds']]}")

    # 第二报与首报重叠 120ms，并向 B 段尾部延伸 190ms
    f2s, f2e = f1e - 120, b_end - 60
    status, r2 = client.call("POST", "/api/match/faults",
                             {"start_ms": f2s, "end_ms": f2e, "note": "verify-cross-2-overlap"})
    rep.check("重叠二报受理 201", status == 201, f"status={status}")
    if status == 201:
        act2 = refund_totals(r2)
        expected_new = f2e - f1e  # 与并集 [f1s,f1e) 重叠部分之外的新增
        rep.check("重叠补报只退新增片段（仅 B +%dms，A 为 0）" % expected_new,
                  act2 == {"A": 0, "B": expected_new} and expected_new == 190,
                  f"实际 {act2}")
        rep.check("二报记录了重叠免退毫秒数",
                  r2["report"]["already_covered_ms"] == 120
                  and r2["report"]["newly_covered_ms"] == expected_new,
                  f"new={r2['report']['newly_covered_ms']} overlap={r2['report']['already_covered_ms']}")

    # 完全重复首报 → 零退还
    status, r3 = client.call("POST", "/api/match/faults", {"start_ms": f1s, "end_ms": f1e})
    rep.check("完全重复补报零退还", status == 201 and r3["refunds"] == [],
              f"refunds={r3.get('refunds')}")

    # 终态快照：恒等式 + 独立并集重算
    _, final = client.call("GET", "/api/match")
    for side, q, ch, rf_, rem in [
        ("A", final["quota_a_ms"], final["charged_a_ms"], final["refunded_a_ms"], final["remaining_a_ms"]),
        ("B", final["quota_b_ms"], final["charged_b_ms"], final["refunded_b_ms"], final["remaining_b_ms"]),
    ]:
        rep.check(f"{side} 方余额恒等式 额度−毛扣+退还=余时", rem == q - ch + rf_,
                  f"{q}-{ch}+{rf_}={q - ch + rf_} vs {rem}")

    union = merge_union([(r["start_ms"], r["end_ms"]) for r in final["fault_reports"]])
    calc = {"A": 0, "B": 0}
    for g in final["segments"]:
        ce = g["start_ms"] + g["charged_ms"]
        for us, ue in union:
            calc[g["side"]] += overlap(us, ue, g["start_ms"], ce)
    rep.check("全部报告并集 ∩ 各段实扣 的独立重算 == 服务端退还总额",
              calc == {"A": final["refunded_a_ms"], "B": final["refunded_b_ms"]},
              f"重算={calc} 服务端=A{final['refunded_a_ms']}/B{final['refunded_b_ms']}")


def scenario_post_zero_backfill(client: Client, rep: Report) -> None:
    rep.section("B. 到零后回补，须重新交麦才开表（真实计时）")

    status, start = client.call("POST", "/api/match/start",
                                {"quota_a_ms": 1_500, "quota_b_ms": 60_000, "name": "verify-post-zero"})
    rep.check("新开一场（A 额度 1500ms）", status == 201, f"status={status}")

    status, _ = client.call("POST", "/api/match/mic", {"side": "A"})
    rep.check("交麦 A 开始发言", status == 200, f"status={status}")

    zero_snap = wait_for_state(
        client,
        lambda s: s.get("remaining_a_ms") == 0 and s.get("current_side") is None,
        timeout=8.0,
    )
    rep.check("约 1.5s 后 A 到零并自动停表（轮询观察到）",
              zero_snap is not None,
              f"as_of={zero_snap and zero_snap['as_of_ms']}")
    if not zero_snap:
        return

    zero_seg = next((g for g in zero_snap["segments"] if g["side"] == "A" and g["close_reason"] == "zero"), None)
    rep.check("到零段实扣恰为额度 1500ms、结束于零时点",
              zero_seg is not None and zero_seg["charged_ms"] == 1_500
              and zero_seg["end_ms"] == zero_seg["start_ms"] + 1_500,
              f"zero_seg={zero_seg}")

    status, denied = client.call("POST", "/api/match/mic", {"side": "A"})
    code = (denied or {}).get("detail", {}).get("code") if isinstance(denied, dict) else None
    rep.check("回补前再次交 A 被拒绝（409 SIDE_EXHAUSTED）",
              status == 409 and code == "SIDE_EXHAUSTED", f"status={status} code={code}")

    zs = zero_seg["start_ms"]
    ze = zs + zero_seg["charged_ms"]
    status, r = client.call("POST", "/api/match/faults",
                            {"start_ms": zs, "end_ms": ze, "note": "verify-post-zero-refund"})
    rep.check("对到零段全区间补报受理", status == 201, f"status={status}")
    if status != 201:
        print("    响应：", r)
        return
    a_refund = sum(rf["amount_ms"] for rf in r["refunds"] if rf["side"] == "A")
    rep.check("A 获退整段实扣 1500ms", a_refund == 1_500, f"实际退还 {a_refund}ms")

    after = r["snapshot"]
    rep.check("回补后余时恢复为 1500ms", after["remaining_a_ms"] == 1_500,
              f"remaining_a={after['remaining_a_ms']}")
    rep.check("回补不改当前发言方（仍为停表/None）且锁存保留",
              after["current_side"] is None and after["zero_latched"]["A"] is True,
              f"current={after['current_side']} latch={after['zero_latched']['A']}")

    _, p1 = client.call("GET", "/api/match")
    time.sleep(0.4)
    _, p2 = client.call("GET", "/api/match")
    rep.check("回补期间转播端两次取数：余时不变、发言方仍为空、as_of 正常前进",
              p1["remaining_a_ms"] == 1_500 and p2["remaining_a_ms"] == 1_500
              and p1["current_side"] is None and p2["current_side"] is None
              and p2["as_of_ms"] > p1["as_of_ms"],
              f"p1(as_of={p1['as_of_ms']},rem={p1['remaining_a_ms']}) "
              f"p2(as_of={p2['as_of_ms']},rem={p2['remaining_a_ms']})")

    status, reopened = client.call("POST", "/api/match/mic", {"side": "A"})
    rep.check("重新交麦 A 成功并清除锁存",
              status == 200 and reopened["current_side"] == "A"
              and reopened["zero_latched"]["A"] is False,
              f"status={status} current={reopened.get('current_side')}")

    time.sleep(0.5)
    _, running = client.call("GET", "/api/match")
    expected_rem = running["quota_a_ms"] - running["charged_a_ms"] + running["refunded_a_ms"]
    rep.check("重新交麦后按实际经过继续扣时（约再扣 500ms，余时约 1000ms）",
              running["current_side"] == "A"
              and 800 <= running["remaining_a_ms"] <= 1_200
              and running["remaining_a_ms"] == expected_rem,
              f"remaining_a={running['remaining_a_ms']} charged_a={running['charged_a_ms']} "
              f"refunded_a={running['refunded_a_ms']}")

    status, stopped = client.call("POST", "/api/match/stop", {})
    rep.check("收尾停表", status == 200 and stopped["current_side"] is None, f"status={status}")


def main() -> int:
    parser = argparse.ArgumentParser(description="debate-timer 真实计时端到端实测")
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
    scenario_cross_side_overlap(client, rep)
    scenario_post_zero_backfill(client, rep)
    return rep.summary()


if __name__ == "__main__":
    sys.exit(main())
