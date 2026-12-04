# 验证报告（收尾核对）

- **2026-12-04 第二轮（回看轨迹 Replay 功能）**：新增 `app/replay.py` 纯重建器、
  `GET /api/sessions/{id}/replay` 与 `GET /api/match/replay`（含 `/trajectory` 别名）、
  `tests/test_replay.py` 14 个用例、`scripts/verify_replay.py` 32 项真实实测、
  控制台⑤号回看卡片、Compose `replay-verify` profile。结果：**pytest 37 passed**
  （原 23 + 新 14）；`verify_replay.py` 连续两次 **32/32**；原 `verify_live.py`
  在新代码上复跑 **32/32** 无回归；详见下文「第 6 节」。
- 2026-12-02 首轮（实时计时基线）：分支 `main`（初始归档提交 `3b9c344`，
  工作区为归档展开的全部文件）。

---

## 6. 回看轨迹（Replay）交付核对（2026-12-04）

### 6.1 实现位置与需求对照

| 任务要求 | 实现 | 验证 |
| --- | --- | --- |
| 按场次取回看轨迹 API，输入开场后起止毫秒 | `GET /api/sessions/{session_id}/replay?start_ms&end_ms`（`app/main.py`），当前场快捷版 `GET /api/match/replay`；隐藏别名 `/trajectory` 各一对 | pytest HTTP 契约 + 实测 0 节 |
| 沿用实时接口约定 | 同一 FastAPI 应用、同一把引擎锁与错误信封（`detail.code/message`）、Pydantic 响应模型、`/docs` 新增「回看轨迹」标签组；404 `SESSION_NOT_FOUND`、422 `INVALID_INTERVAL`、新增 409 `REPLAY_WINDOW_NOT_ELAPSED` | `test_replay_http_*`、OpenAPI 断言 |
| 返回起点双方余时及发言方 | `ReplayTrajectory.start_state: ReplayState`（`remaining_a/b_ms`、`current_side`、`clock_running`、`zero_latched`，含起点当刻操作） | 14 个用例 + 实测 C/D |
| 列出起点之后、终点之前因交麦/停表/到零/回补改变计时的时点及生效后状态 | `points[].at_ms/changes[]/state`；`kind ∈ mic/stop/zero/refund`，`state` 为该毫秒全部效果生效后状态 | 全部场景断言 |
| 同一毫秒多操作按服务端处理顺序取最后状态 | 标记按 `(at_ms, Event.seq)` 排序；到零在推进中先于同刻操作效果产生（与引擎 `advance` 先结算一致）；同毫秒效果按序应用，点状态取最后；`changes[].order/event_seq` 保留顺序 | `test_replay_same_ms_mic_then_stop_*`、`test_replay_same_ms_zero_refund_rehand_*` |
| 状态点→下一点/窗口终点按录像经过扣发言方余时，停表不扣 | `intervals[]` 边界=起点+变化点+终点；有发言方 `charged_ms=end-start`，`speaker=null` 时 `charged_ms=0` | 区间精确断言 + Node 滑块积分核对 |
| 故障补报只在原受理时点退时，不提前显示 | refund 标记取 `fault_reported.at_ms`（=`reported_at_ms`），与故障区间起点无关；`state_at` 只累加 `at<=t` 的退还 | `test_..._cross_refund...`（窗口终于 `t_acc-1` 不含退款）+ 实测 C「受理前子窗口」 |
| 即使当时没有查询也标出实际到零时点 | 纯重建器按余额 1ms/ms 推进，精确零时点插入 `zero`，不依赖 `auto_zero` 事件/懒结算 | 引擎用例断言回放后 `eng.events` 无 `auto_zero`；实测 C 轨迹 `zero@4502` 与回放后首次现场结算的 `auto_zero@4502` 逐毫秒相等 |
| 到零方拿回时间后仍须重新交麦 | 重建状态机维护 latch：zero/refund 不改发言方，仅 mic 清锁存；回补→重新交麦区间 `speaker=null,charged=0` | `test_replay_zero_then_refund_requires_rehand...` 五段区间精确断言 + 实测 D `gap=[2007,2510) null/0` |
| 多路转播反复取长场次短窗口；每次只用一份已生效记录 | `engine.replay_window` 锁内一次性复制 events/refunds 不可变副本，锁外纯函数计算；响应无请求级状态 | `test_replay_deterministic_repeated_windows...`（5 个短窗+重复全等+接缝相等）、实测 C 重复轨迹全等 |
| 不推进/改动现场计时账；现场操作不等轨迹算完 | 回放路径不调用 `advance`、不写任何字段；锁只覆盖 O(记录数) 复制，计算在锁外线程池 | `test_replay_does_not_mutate_engine_records`（段游标/charged/余额/事件数/对象 id 前后不变）；37 测试 + 并发既有测试通过；服务日志无 traceback |
| Docker Compose 启动、/docs 演示回看 | `docker-compose.yml` 新增 `replay-verify` profile 服务；应用代码在镜像 `COPY app` 内；`/docs` 含路由与中文参数说明/示例；`/console` 新增⑤卡片+拖动滑块 | YAML 解析 4 服务；本机以 Dockerfile 同款 uvicorn 命令实测；**沙箱无 Docker 运行时，未实际 compose up（同首轮限制）** |
| 交付前核对 + 自测两条指定窗口 + 说明 | 新增 14 个 pytest（含两条指定窗口的确定性版本与 200 步随机交叉核对）+ 32 项真实墙钟实测；本报告与 README 第 2/3/5 节 | 见 6.2–6.4 |

### 6.2 自动化测试：37 passed

```bash
PYTHONPATH=/workspace/.pydeps:/workspace python3 -m pytest -v   # 37 passed（日志 /tmp/debate-pytest-replay.log）
python3 -m compileall -q app tests scripts                     # COMPILE_OK
node --check <(提取 console.html 内联脚本)                      # JS_SYNTAX_OK；滑块积分函数 Node 核对 SCRUB_MATH_OK
```

新增 `tests/test_replay.py`（14 个）：

1. `test_replay_start_state_points_and_intervals` — 起点状态、1000ms 换人点后状态、
   两段区间各扣 1000；子窗口 `[500,1500)` 连续扣减与边界裁剪。
2. `test_replay_stopped_gap_does_not_charge` — 停表空隙无点、区间 `speaker=null/charged=0`。
3. `test_replay_cross_refund_point_and_unqueried_zero` — **指定窗口一（确定性）**：
   A 额度 2000，t=0 交麦；t=1000 补报 `[0,1000)` 退 1000（受理点=1000）；
   时钟直推 5000 且期间无查询 → 轨迹点 `@1000 refund`（状态余时回到 2000、仍发言）
   与 `@3000 zero`（=1000+回补后余额 2000）；区间
   `[0,1000)A1000 / [1000,3000)A2000 / [3000,5000)null0`；
   终于 999 的窗口余时 1001（退款未提前）；回放后现场段游标仍停在 1000、
   事件数不变；随后 `snapshot()` 独立结算出 `auto_zero@3000`，与轨迹一致。
4. `test_replay_zero_then_refund_requires_rehand_in_trajectory` — **指定窗口二的完整规则**：
   额度 1000，无查询到零 `@1000`；t=4000 补报退 1000（受理时现场才结算出零）；
   t=4500 重新交 A；终局轨迹点 `[1000 zero, 4000 refund(rem1000/无发言/锁存),
   4500 mic(发言/清锁), 5500 zero]`；五段区间中 `[4000,4500)` 明确
   `speaker=null,charged=0`。
5. `test_replay_same_ms_mic_then_stop_takes_last_state` — 同一 1000ms 先交 B 后停表：
   点内 changes 顺序 `[mic(seq<), stop]`，点状态为停表后最后状态。
6. `test_replay_same_ms_zero_refund_rehand_order_and_last_state` — 同一毫秒
   零时点恰为 1000：补报（advance 内先 zero）→ 回补 +1000 → 重新交麦；
   点内顺序 `[zero, refund, mic]`，最后状态 A 发言、锁存清除、余时 1000；
   新段 `@2000` 再次到零。
7. `test_replay_repeated_same_side_mic_is_one_continuous_interval` — 幂等重复交同一方
   不产生点/不中断区间；`[10,500)` 连续扣 490，终余 9510。
8. `test_replay_deterministic_repeated_windows_and_adjacent_seam` — 同窗两次响应全等；
   `[0,1600].end_state == [1600,3000].start_state`；5 个长短子窗均可重建。
9. `test_replay_does_not_mutate_engine_records` — 连续 10 次不同窗口回放后，
   事件数/段数/退还数/余额/开放段对象 id/`settled_up_to_ms`/`charged_ms` 全部不变。
10. `test_replay_randomized_matches_live_settlement` — 200 步随机交麦/停表/补报/
    快照/随机短窗回放（种子 20261204）：全窗口轨迹 `end_state` 与现场最终
    `snapshot()` 的余时、发言方、锁存逐项相等。
11–14. HTTP 层：场次路由契约（200 + 字段 + 点/区间精确）、`/api/match/replay`
    快捷路由与两个 `/trajectory` 别名等价、404/422/409 错误码与边界 `end==now` 允许、
    OpenAPI 含规范路由且别名隐藏、`/docs` 可访问。

原有 23 个测试（`test_engine.py` 17 + `test_api.py` 6）全部保持通过。

### 6.3 真实服务端到端实测：两套脚本各 32/32

以与 Dockerfile `CMD` 完全相同的命令
`PYTHONPATH=/workspace/.pydeps:/workspace python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1`
启动真实服务（日志 `/tmp/debate-uvicorn-replay.log`，无 Traceback/500），
依赖为 `requirements-dev.txt` 锁定版本安装到项目内 `.pydeps/`（gitignore）。

**`scripts/verify_replay.py` 连续两次运行均 32/32，退出码 0**
（日志 `/tmp/debate-verify-replay.log`；第二次尾段扣时 603ms 同样通过）。
第一次运行关键实测数据（真实墙钟、边界全部从服务端记录派生）：

- 场景 C（跨回补 + 无人查询到零）：A 额度 4000；交麦段 `seg_0001 start=2ms`；
  sleep 0.6s 后补报固定前缀 `[2,502)` → **退 A 恰好 500ms**，受理时点
  `reported_at=606`，补报快照 A 余时 3896（=4000−实扣604+500）。
  随后 **5.0s 内不做任何查询**，直接取轨迹 `[0,5609]`：
  - 变化点 `@2 mic A`、`@606 refund(+500, report fr_0002)`、`@4502 zero A`；
  - `@606` 点状态余时 3896、仍发言（与补报快照一致）；
  - `@4502` zero 点余时 0、`current_side=null`、`latch.A=true`；
  - A 区间扣时总和 4500 == `4502 − 2`；尾区间 `[4502,5609)` 停表扣 0；
  - 受理前子窗 `[0,605)`：`end.remaining_a=3397 == 4000 − 区间扣时 603`，退款未提前；
  - 相邻窗口接缝 `state@606` 左右完全相等；同窗重复轨迹（除 `as_of_ms`）全等；
  - **回放后第一次 `GET /api/match` 现场懒结算**：到零段
    `seg_0001 end_ms=4502 charged_ms=4500 close_reason=zero`，
    事件 `auto_zero@4502` —— 与轨迹推断零时点**逐毫秒相等**。
- 场景 D（到零→回补→重新交麦）：A 额度 1500；交麦 `start=1`；sleep 2s 不轮询；
  轨迹 zero 点 `@1501 == 1+1500`；对零段 `[1,1501)` 补报（受理 `t_f=2007`）
  退 1500，快照余时 1500/无发言/锁存；sleep 0.5s 后 `@2510` 重新交 A 成功清锁；
  终局轨迹含点 `[1,1501 zero, 2007 refund, 2510 mic]`，
  关键区间 `[2007,2510) speaker=null charged=0`；重交后尾段 `[2510,3112)`
  真实扣 **602ms**（断言区间 300–1200 容忍调度）；收尾停表。
- 第 0 节：`/docs` 200 含 Swagger；`/openapi.json` 含两个 replay 规范路由。

**回归**：在同一份新代码服务上复跑首轮 `scripts/verify_live.py` → **32/32**
（日志 `/tmp/debate-verify-live-replay.log`），跨双方重叠回补与到零回补重交
两条老路径的全部断言（含恒等式与并集独立重算）依旧通过。

**控制台/前端**：`GET /console` 200 且含「回看轨迹」卡片；内联脚本 `node --check`
通过；用真实轨迹 JSON 在 Node 中核对滑块积分函数 `replayStateAt`：
`pos=750 → A 余 751`、`pos=1501 → 0/停表/锁存`、`pos=1800（受理后）→ 1500/停表/锁存`、
`pos=2200 → 1302/A`、`pos=2600 → 995/停表`，断言 `SCRUB_MATH_OK`。

**HTTP 错误形状人工核对**：未来终点 → 409
`{"detail":{"code":"REPLAY_WINDOW_NOT_ELAPSED","message":"回看终点 999999ms 晚于…当前已进行时长 86404ms…"}}`；
缺参数 → 422；未知场次 → 404 `SESSION_NOT_FOUND`。

### 6.4 Docker Compose 核对与未完成项

- `docker-compose.yml` 经 PyYAML 解析：4 个服务 `debate-timer / verify /
  replay-verify / tests`，新增 `replay-verify` 使用 `profiles: ["replay"]`、
  `depends_on: debate-timer(service_healthy)`、只读挂载 `./scripts`、
  命令 `python /app/scripts/verify_replay.py --base-url http://debate-timer:8000`；
  原有 verify/test profile 不变。应用新模块 `app/replay.py` 位于 Dockerfile
  `COPY app ./app` 范围内，镜像无需改动。
- **本沙箱仍无 Docker/容器运行时**（`docker` 命令不存在、无 `/var/run/docker.sock`、
  普通用户 uid=1000 无 sudo、无 root），故未实际执行 `docker compose up --build`；
  已用与镜像 CMD 相同的 uvicorn 命令 + 锁定依赖完成等价运行与两套实测。
  在交付环境执行 `docker compose up --build` 后打开 <http://localhost:8000/docs>
  的「回看轨迹」分组即可演示；`docker compose --profile replay run --rm replay-verify`
  可在容器网络内复现 32 项回放实测。
- 其余未完成/边界与首轮一致并在 README 第 5 节更新：内存存储+单 worker、
  无鉴权/CORS 全开放、无客户端对时、无终场结算；回看不提供历史记录版本化
  （后到的补报会按其受理时点并入重建），窗口终点不得超过当前已进行时长。

---

## 1. 验证环境与方式（2026-12-02 首轮，基线记录）

- 主机：Linux 7.0（容器沙箱），Python 3.11.2；依赖按 `requirements.txt` 锁定版本
  安装到项目内 `.pydeps/`（已 gitignore）：fastapi 0.115.6、uvicorn 0.34.0、
  pydantic 2.10.4、pytest 8.3.4、httpx 0.28.1。
- **本沙箱没有 Docker 运行时**（无 `docker`/`podman` 命令、无 `/var/run/docker.sock`、
  无 sudo、`unshare -U` 被禁），因此 `docker compose up` 无法在本机实际执行。
  替代验证：
  1. `docker-compose.yml` 经 PyYAML 解析校验（3 个服务、端口、profile、healthcheck 结构正确）；
  2. 用与 Dockerfile `CMD` 完全相同的命令
     `uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1`
     在本机启动真实服务（Python 3.11；镜像基址为 `python:3.12-slim`，代码未用版本独有语法）；
  3. 对该真实 HTTP 服务跑 `scripts/verify_live.py`（真实墙钟、真实 sleep、真实网络栈）。
- 另有 23 个 pytest 用例通过 `FakeClock` 做确定性时间驱动，覆盖引擎全部语义与 HTTP 层。

复现命令：

```bash
PYTHONPATH=/workspace/.pydeps:/workspace python3 -m pytest -q          # 23 passed
PYTHONPATH=/workspace/.pydeps:/workspace python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
python3 scripts/verify_live.py                                        # 32/32 通过，退出码 0
```

Docker 环境（交付目标环境）中的等价命令：

```bash
docker compose up --build                       # 服务 + /docs
docker compose --profile test run --rm tests     # 容器内 pytest
docker compose --profile verify run --rm verify  # 容器内真实计时实测
```

## 2. 自动化测试结果：23 passed

`python3 -m pytest -v` → **23 passed**（日志 `/tmp/debate-pytest.log`），
`python3 -m compileall app tests scripts` → `COMPILE_OK`。

引擎层（`tests/test_engine.py`，虚拟时钟精确到毫秒）：

| 用例 | 验证点 |
| --- | --- |
| `test_live_deduction_and_manual_stop` | 交麦后按经过扣时；停表结算；停表幂等 |
| `test_handoff_closes_segment_and_charges_each_side` | 换人关闭 A 段、开 B 段，两段区间/扣时精确 |
| `test_repeated_hand_to_same_side_is_idempotent` | 重复交同一方不产生新段、不重复扣 |
| `test_auto_zero_stops_clock_at_exact_zero_point` | 1000ms 额度在零时点 `[0,1000)` 自动收段停表、锁存；之后不续扣；有 `auto_zero` 事件 |
| `test_hand_to_exhausted_side_before_refund_is_rejected` | 到零后未回补交 A → `SIDE_EXHAUSTED`；交 B 正常 |
| `test_cross_both_sides_fault_refunds_each_actual_segment_overlap` | **跨双方核心场景**：故障 `[500,1500)` 跨 A 段 `[0,1000)` 与 B 段 `[1000,2000)`，分别退 A 500 / B 500，重叠区间与段 ID 正确 |
| `test_overlapping_reports_refund_union_only_once` | 二报 `[1200,1800)` 仅新增 `[1500,1800)` 退 B 300；完全重复报告零退还；累计 A 退 500 / B 退 800 |
| `test_fault_in_stopped_gap_refunds_nothing` | 故障落在停表间隙 → 0 退还，报告仍受理 |
| `test_adjacent_fault_intervals_merge_without_double_count` | 端点相接区间并集合并、不双退 |
| `test_post_zero_refund_only_changes_balance_until_rehand` | **到零后回补核心场景**：退 1000 后余时 1000、`current_side=None`、锁存仍在；两次后续查询余时稳定；重新交麦后才扣 300（余时 700），恒等式成立 |
| `test_refund_against_still_open_segment_keeps_accounting_consistent` | 故障与开放段重叠时退还不导致后续重复扣 |
| `test_future_fault_interval_rejected` / 3 个参数化非法区间 / 非法方 | 409 `FAULT_INTERVAL_NOT_ELAPSED`、422 `INVALID_INTERVAL`、`INVALID_SIDE` |
| `test_randomized_actions_preserve_invariants` | 300 步随机交麦/停表/补报：余额恒等式恒成立、余额非负、退还总额与“全部报告并集 ∩ 各段实扣”独立重算完全一致 |

HTTP 层（`tests/test_api.py`，TestClient + 注入 FakeClock）：

- `/healthz`、`/docs`（Swagger）、`/openapi.json`（含全部路由）、`/console`、`/`→`/docs`；
- 完整 HTTP 链路复现“到零 → 409 → 补报退 1000 → 轮询稳定 → 重新交麦 → 续扣”；
- HTTP 链路复现跨双方重叠回补与重复报告零退；
- `/api/sessions/{id}` 资源路由、404、422、409 错误码与错误体结构；
- `/api/start|state|mic|stop` 别名路由；
- 8 线程 24 次并发轮询：全部 200，同一虚拟时点下所有快照余时/`as_of` 完全一致。

## 3. 真实服务端到端实测：32/32 通过（连续两次）

对后台运行的 uvicorn（127.0.0.1:8000）执行 `scripts/verify_live.py`，
两次运行均 **32 项检查全部 ✅，退出码 0**（日志 `/tmp/debate-verify-live.log`）。
脚本用真实 `sleep` 制造经过时间，并**从服务端返回的段记录派生故障边界**，
因此断言是对真实计时数据的精确核对，而非硬编码毫秒。

### 场景 A：跨双方的重叠回补（第二次运行实测数据）

- 开场额度 A/B 各 120000ms；交麦 A → 0.8s → 交麦 B → 0.8s → 停表。
- 服务端实测段：
  - A：`seg_0001 [1,804)`，实扣 **803ms**，`close_reason=handoff`；
  - B：`seg_0002 [804,1606)`，实扣 **802ms**，`close_reason=stop`；
  - 换人边界精确相接（A_end = B_start = 804）。
- 首报故障 `[251,1356)`（跨越两段且完全处于已过去时段）：
  - 与 A 实扣区间重叠 `[251,804)` = **553ms → 退 A 553**；
  - 与 B 实扣区间重叠 `[804,1356)` = **552ms → 退 B 552**；
  - 两笔退还分属 `seg_0001`/`seg_0002`，金额与独立区间计算精确相等。
- 重叠二报 `[1236,1546)`（与首报重叠 120ms，向 B 尾部新增 `[1356,1546)` = 190ms）：
  - 仅生成 1 笔退还：**B +190ms，A 为 0**；
  - `newly_covered_ms=190`、`already_covered_ms=120`。
- 对首报完全重复提交：`refunds=[]`（重叠补报只退一次）。
- 终态恒等式：
  - A：`120000 − 803 + 553 = 119750`（与 `remaining_a_ms` 一致）；
  - B：`120000 − 802 + 742 = 119940`（742 = 552+190，与 `remaining_b_ms` 一致）。
- 用全部 3 份报告的并集对所有段实扣区间独立重算：`{A:553, B:742}`，
  与服务端 `refunded_a/b_ms` 完全一致。
- 第一次运行数据为 A 段 803ms / B 段 803ms，首报退 A 553 / B 553，
  二报 B +190，终态 A 119750 / B 119940，同样全部通过 —— 说明结论不依赖调度抖动。

### 场景 B：到零后回补，须重新交麦才开表

- 新开一场 A 额度 **1500ms**、B 60000ms；交麦 A 后轮询。
- 轮询在 `as_of=1536` 观察到 `remaining_a_ms=0` 且 `current_side=null`；
  到零段 `seg_0001`：`start_ms=1, end_ms=1501, charged_ms=1500, close_reason=zero`
  —— 实扣恰为额度，零时点精确。
- 回补前再次 `POST /api/match/mic {side:A}` → **HTTP 409 `SIDE_EXHAUSTED`**。
- 对到零段全区间 `[1,1501)` 补报 → 201，**A 获退恰好 1500ms**；
  快照 `remaining_a_ms=1500`，但 `current_side=null`、`zero_latched.A=true`
  （回补只改余时，不改发言方）。
- 回补期间两次 `GET /api/match`（间隔约 400ms）：
  `p1(as_of=1541, rem=1500, current=None)`、`p2(as_of=1943, rem=1500, current=None)`
  —— 时点前进、余时不变、无发言方（转播端照常取数且数据一致）。
- 重新 `POST /api/match/mic {side:A}` → 200，`current_side=A`、锁存清除；
  真实经过约 500ms 后查询：`remaining_a_ms=997`，
  `charged_a=2003`（1500 到零段 + ~503 新段）、`refunded_a=1500`，
  恒等式 `1500 − 2003 + 1500 = 997` 成立 —— 证明只有重新交麦后时钟才恢复扣时。
- 收尾 `POST /api/match/stop` → 200，`current_side=null`。

### 其他人工核对

- `GET /docs` → 200 且页面含 Swagger；`GET /openapi.json` 含
  `/api/match/*` 与 `/api/sessions/{session_id}/*` 全部路径与中文描述/示例。
- `GET /console` → 200（16017 字节，单文件控制台，轮询/操作/账本渲染）。
- `GET /healthz` → `{"status":"ok",...}`。
- 未知场次 → 404 `{"detail":{"code":"SESSION_NOT_FOUND",...}}`；
  非法故障区间 → 422 校验错误体；业务 409 错误体含 `code/message`。
- 服务运行日志（`/tmp/debate-uvicorn.log`）无 traceback；预期的 409 正常记录。
- `docker-compose.yml` 通过 YAML 解析；`Dockerfile` 含依赖安装、`EXPOSE 8000`、
  healthcheck 与单 worker CMD。

## 4. 需求 → 实现/验证对照

| 任务要求 | 实现位置 | 验证 |
| --- | --- | --- |
| FastAPI 单场计时 API | `app/main.py`（`/api/match/*`）+ `/api/sessions/*` | pytest + 实测 |
| 双方各有发言额度 | `MatchCreate.quota_a/b_ms`，引擎 `quota_ms` | 全部用例 |
| 交麦给任一方 / 停表 | `DebateEngine.hand_mic/stop` | 单测 + 实测 |
| 按实际经过扣时 | 懒结算 `advance()`，单调毫秒时钟 | 实测段扣时与 sleep 吻合 |
| 到零自动停表 | 零时点精确收段、`current=None`、`auto_zero` 事件 | 引擎用例 + 实测 B |
| 补报填开场后起止毫秒、只受理已过去有效时段 | `FaultReportRequest` + `end>now` 校验 → 409 | 单测 + HTTP 用例 |
| 故障跨多次交麦、按该段实扣分别退还双方 | 段实扣区间重叠算法，逐段生成 Refund | 场景 A 实测 |
| 重叠补报只退一次 | 故障区间并集 + 新增片段扣减 | 单测 + 场景 A 二报/重复报 |
| 回补只改余时 | `report_fault` 只加余额/写记录，不动 current/段 | 场景 B 轮询 |
| 到零方拿回时间后须重新交麦才开表 | `zero_latched` + `hand_mic` 显式清除 | 引擎用例 + 场景 B 实测 |
| 回补期间转播端照常取数、同一时点同一生效记录 | 单锁内单时点快照；并发轮询一致性测试 | 24 并发 GET + 实测轮询 |
| Docker Compose 启动、/docs 演示 | `Dockerfile`、`docker-compose.yml`、`/docs`、`/console` | YAML/命令等价验证；**未在本机实际 `compose up`（无 Docker）** |
| 收尾核对改动并说明 | 本文件 + 最终汇报 | — |

## 5. 未完成 / 未验证项（如实说明）

1. **未实际运行 `docker compose up`**：当前沙箱无 Docker/容器运行时且无提权能力。
   编排文件已做语法/结构校验，容器启动命令与依赖版本已在宿主机以相同方式实测；
   在具备 Docker 的环境执行 `docker compose up --build` 即可交付，
   也可用 `docker compose --profile verify run --rm verify` 复现上述 32 项实测。
2. **未做浏览器自动化点击**：`/console` 页面已通过 HTTP 200 与代码审查，
   其后端交互全部由 pytest/verify 覆盖；Swagger `/docs` 已验证可访问与 schema 完整。
3. **内存存储、单 worker、无鉴权**：与“单场计时”定位一致；重启丢失状态、
   不能多副本。生产化需替换 `app/store.py` 为持久化存储并引入认证（README 第 5 节已述）。
4. 未做客户端时钟同步/多终端对时；故障偏移以服务端开场时间线为准，
   计时员按同一开场填报（实测脚本即从服务端 `as_of_ms`/段边界取数）。
