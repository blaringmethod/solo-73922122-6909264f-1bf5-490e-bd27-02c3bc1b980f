"""HTTP 层测试：TestClient + 注入 FakeClock 做端到端确定性验证。"""

from __future__ import annotations

import concurrent.futures

import pytest
from fastapi.testclient import TestClient

from app.clock import FakeClock
from app.main import create_app


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(0)


@pytest.fixture
def client(clock: FakeClock) -> TestClient:
    app = create_app(clock=clock)
    with TestClient(app) as test_client:
        yield test_client


def test_docs_openapi_health_console(client: TestClient):
    assert client.get("/healthz").json() == {
        "status": "ok",
        "service": "debate-timer",
        "docs": "/docs",
    }
    docs = client.get("/docs")
    assert docs.status_code == 200
    assert "swagger" in docs.text.lower()

    spec = client.get("/openapi.json").json()
    assert "/api/match/start" in spec["paths"]
    assert "/api/match/faults" in spec["paths"]
    assert "/api/sessions/{session_id}/fault-reports" in spec["paths"]

    console = client.get("/console")
    assert console.status_code == 200 and "自由辩论" in console.text

    # 根路径重定向到 /docs（TestClient 默认跟随重定向）
    root = client.get("/")
    assert root.status_code == 200
    assert "swagger" in root.text.lower()


def test_match_http_zero_then_post_zero_refund_rehand(client: TestClient, clock: FakeClock):
    # 开场：A 额度 1000ms
    r = client.post("/api/match/start", json={"quota_a_ms": 1000, "quota_b_ms": 10000, "name": "api-zero"})
    assert r.status_code == 201
    assert r.json()["session_id"].startswith("sess_")

    clock.set(100)
    assert client.post("/api/match/mic", json={"side": "A"}).status_code == 200

    clock.set(600)
    snap = client.get("/api/match").json()
    assert snap["remaining_a_ms"] == 500
    assert snap["current_side"] == "A"

    # 到零自动停表（零时点 = 100 + 1000 = 1100）
    clock.set(1200)
    snap = client.get("/api/match").json()
    assert snap["remaining_a_ms"] == 0
    assert snap["current_side"] is None
    assert snap["zero_latched"]["A"] is True

    # 未回补前再次交 A → 409
    denied = client.post("/api/match/mic", json={"side": "A"})
    assert denied.status_code == 409
    assert denied.json()["detail"]["code"] == "SIDE_EXHAUSTED"

    # 补报覆盖整段实扣 [100,1100)
    r = client.post("/api/match/faults", json={"start_ms": 100, "end_ms": 1100, "note": "HTTP 实测"})
    assert r.status_code == 201
    body = r.json()
    a_refund = sum(x["amount_ms"] for x in body["refunds"] if x["side"] == "A")
    assert a_refund == 1000
    assert body["snapshot"]["remaining_a_ms"] == 1000
    assert body["snapshot"]["current_side"] is None

    # 回补期间转播端连续取数：余时不变、发言方仍为空
    clock.set(1300)
    s1 = client.get("/api/match").json()
    clock.set(1400)
    s2 = client.get("/api/match").json()
    assert (s1["remaining_a_ms"], s1["current_side"]) == (1000, None)
    assert (s2["remaining_a_ms"], s2["current_side"]) == (1000, None)

    # 重新交麦才开表
    clock.set(1500)
    reopened = client.post("/api/match/mic", json={"side": "A"})
    assert reopened.status_code == 200
    assert reopened.json()["current_side"] == "A"
    assert reopened.json()["zero_latched"]["A"] is False

    clock.set(1800)
    running = client.get("/api/match").json()
    assert running["remaining_a_ms"] == 700  # 1000 - 300

    stopped = client.post("/api/match/stop", json={"reason": "测试结束"})
    assert stopped.status_code == 200
    assert stopped.json()["current_side"] is None


def test_match_http_cross_side_overlap_union(client: TestClient, clock: FakeClock):
    client.post("/api/match/start", json={"quota_a_ms": 100_000, "quota_b_ms": 100_000})

    clock.set(0)
    client.post("/api/match/mic", json={"side": "A"})
    clock.set(1000)
    client.post("/api/match/mic", json={"side": "B"})
    clock.set(2000)
    client.post("/api/match/stop", json={})

    r1 = client.post("/api/match/faults", json={"start_ms": 500, "end_ms": 1500})
    assert r1.status_code == 201
    totals = {"A": 0, "B": 0}
    for rf in r1.json()["refunds"]:
        totals[rf["side"]] += rf["amount_ms"]
    assert totals == {"A": 500, "B": 500}

    # 重叠补报：只退新增片段 [1500,1800)
    r2 = client.post("/api/match/faults", json={"start_ms": 1200, "end_ms": 1800})
    assert [rf for rf in r2.json()["refunds"] if rf["side"] == "A"] == []
    assert sum(rf["amount_ms"] for rf in r2.json()["refunds"]) == 300

    r3 = client.post("/api/match/faults", json={"start_ms": 500, "end_ms": 1500})
    assert r3.json()["refunds"] == []

    snap = client.get("/api/match").json()
    assert snap["refunded_a_ms"] == 500
    assert snap["refunded_b_ms"] == 800


def test_session_scoped_routes_and_error_codes(client: TestClient):
    r = client.post("/api/sessions", json={"quota_a_ms": 500, "quota_b_ms": 500, "name": "多场"})
    assert r.status_code == 201
    sid = r.json()["session_id"]

    assert client.get(f"/api/sessions/{sid}").status_code == 200
    assert client.get("/api/sessions/does-not-exist").status_code == 404

    # 非法发言方 → 422
    assert client.post(f"/api/sessions/{sid}/mic", json={"side": "C"}).status_code == 422

    client.post(f"/api/sessions/{sid}/mic", json={"side": "A"})  # 虚拟时钟停在 0

    # 故障结束在未来 → 409
    future = client.post(f"/api/sessions/{sid}/fault-reports", json={"start_ms": 0, "end_ms": 100})
    assert future.status_code == 409
    assert future.json()["detail"]["code"] == "FAULT_INTERVAL_NOT_ELAPSED"

    # 区间倒置/零长 → 422
    bad = client.post(f"/api/sessions/{sid}/fault-reports", json={"start_ms": 10, "end_ms": 5})
    assert bad.status_code == 422

    listing = client.get("/api/sessions").json()
    assert any(s["session_id"] == sid for s in listing["sessions"])


def test_intuitive_alias_routes(client: TestClient):
    assert client.post("/api/start", json={}).status_code == 201
    state = client.get("/api/state").json()
    assert state["session_id"] == client.get("/api/match").json()["session_id"]
    assert client.post("/api/mic", json={"side": "B"}).status_code == 200
    assert client.post("/api/stop", json={}).status_code == 200


def test_concurrent_polls_see_consistent_snapshot(client: TestClient, clock: FakeClock):
    client.post("/api/match/start", json={"quota_a_ms": 100_000, "quota_b_ms": 100_000})
    clock.set(100)
    client.post("/api/match/mic", json={"side": "A"})
    clock.set(5000)

    def poll(_):
        return client.get("/api/match")

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(poll, range(24)))

    assert all(r.status_code == 200 for r in responses)
    snapshots = [r.json() for r in responses]
    # 同一虚拟时点、同一把锁串行结算：所有快照余时一致
    assert {s["remaining_a_ms"] for s in snapshots} == {95_100}
    assert all(s["as_of_ms"] == 5000 for s in snapshots)
