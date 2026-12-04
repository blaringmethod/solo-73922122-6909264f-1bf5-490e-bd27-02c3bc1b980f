# 自由辩论单场计时 API（FastAPI + Docker Compose）

自由辩论中话筒故障有时到换人发言才发现。本服务提供**单场辩论的双方发言额度计时**：
计时员交麦给任一方或停表；发言方按实际经过扣时，余时到零自动停表；
事后补报话筒故障的开场后起止毫秒，系统按故障区间与各发言段**实扣时间**的重叠
跨段、跨双方分别退还，重叠补报通过区间并集只退一次；回补只改余时，
已到零的一方拿回时间后必须**重新交麦**才会开表。转播端可随时轮询，
每次得到同一时点、同一份已生效记录的一致快照。

针对“辩论录像往回拖、计时牌也要跟到当时位置”，新增**按场次回看轨迹**接口
`GET /api/sessions/{session_id}/replay?start_ms=&end_ms=`（当前场次快捷版
`GET /api/match/replay`）：输入开场后已过去的起止毫秒，返回起点双方余时与发言方，
再列出窗口内因**交麦、停表、到零、回补**改变计时的时点及生效后状态
（同一毫秒多个操作按服务端处理顺序取最后状态），并给出每个状态点到下一点/窗口
终点的逐段扣时计划。回补只在**原受理时点**退时、不会提前显示；即使当时没有
任何查询，实际到零时点也会被精确重建标出。轨迹由一份已生效记录只读重建，
不推进、不改动现场计时账，多路转播可反复取长场次里的短窗口。

- 技术栈：FastAPI 0.115 · Pydantic v2 · Uvicorn · Python 3.11+
- 交互式文档：启动后打开 <http://localhost:8000/docs>（Swagger UI，可直接在页面上演示）
- 可视化控制台：<http://localhost:8000/console>（无需构建前端，单文件原生 JS）
- 健康检查：<http://localhost:8000/healthz>

---

## 1. Docker Compose 启动（推荐）

```bash
docker compose up --build          # 构建并后台启动（前台加 -d）
# 打开 http://localhost:8000/docs 演示
docker compose logs -f debate-timer
docker compose down                # 停止
```

服务映射到宿主机 **8000** 端口，容器内带 `HEALTHCHECK`。
Compose 还附带可选 profile：

```bash
# 容器内跑 37 个确定性测试（pytest，虚拟时钟；含 14 个回看轨迹用例）
docker compose --profile test run --rm tests

# 容器内对运行中的服务跑实时计时端到端实测（32 项断言）
docker compose --profile verify run --rm verify

# 容器内跑回看轨迹端到端实测（32 项断言：跨回补时点 + 无人查询到零 + 回补后重新交麦）
docker compose --profile replay run --rm replay-verify
```

> 状态保存在进程内存中，因此镜像以 **单 worker** 启动（`--workers 1`）。
> 重启容器会清空场次；这符合“单场计时”的定位。需要持久化/多副本时，
> 只需把 `app/store.py` 的注册表替换为 Redis/数据库实现，引擎与 API 不变。

### 本地直接运行（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
# 开发热重载：
python3 -m uvicorn app.main:app --reload
```

测试：

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q                      # 37 passed（引擎 + HTTP + 回看轨迹，含虚拟时钟）
python3 scripts/verify_live.py           # 对已启动的服务做实时计时实测（32 项）
python3 scripts/verify_replay.py        # 回看轨迹真实计时实测（32 项）
```

---

## 2. 核心语义与记账模型

### 时间线

所有接口中的时间都是**相对本场开场的整数毫秒偏移**（`0 = 开场时刻`）。
服务端用单调时钟驱动，客户端补报只需填“开场后的起止毫秒”。

### 发言段（Segment）与扣时

- 每次 `mic A/B` 开启一个发言段 `[start_ms, …)`；换人或 `stop` 时结算关闭。
- 段内按真实经过**懒结算**：任何一次查询/操作都会把开放段结算到当前时点，
  从该方余时中扣除经过毫秒。
- 若某方余时在途中归零：恰好在 `段起点 + 段实扣上限` 的零时点关闭段、
  `current_side=null`、停表，并把该方记入 `zero_latched`（到零锁存），
  同时写入 `auto_zero` 事件。零时点之后不再扣时。

### 故障补报与退还

`POST /api/match/faults` 提交 `{start_ms, end_ms, note?}`：

1. 校验 `0 <= start_ms < end_ms`，且 `end_ms <= 服务端当前已进行时长`
   ——**只受理已过去的有效时段**，未来区间返回 `409 FAULT_INTERVAL_NOT_ELAPSED`。
2. 所有已受理故障区间合并为**并集**。本次报告只对
   `[start,end) − 历史并集` 的新增片段计算退还；与历史报告重叠的部分
   （`already_covered_ms`）不再退还 —— **重叠补报只退一次**；完全重复的报告退还 0。
3. 对每个新增片段，遍历全部发言段（含当前开放段），取它与段**实扣区间**
   `[segment.start_ms, segment.start_ms + segment.charged_ms)` 的重叠长度，
   按段所属方生成一笔 `Refund` 并加回该方余时。
   - 故障跨过多次交麦 → 命中多个段 → **分别退还双方**；
   - 故障落在停表/换人空隙（没有实扣区间）→ 该部分不退；
   - 到零段的实扣区间恰好截断在零时点，回补不会越过自动停表边界。
4. 退还只修改 `remaining_*` 与账本记录，**不改变 `current_side`、不开关表**。

### 到零后回补的重新交麦规则

某方到零 → 自动停表且 `zero_latched[side]=true`。此后即使故障回补让余时为正：

- `GET` 仍返回 `current_side=null`，且没有开放段，连续轮询余时保持不变；
- 直接再交麦给该方（在余时为 0 时）会得到 `409 SIDE_EXHAUSTED`；
- 回补生效后，计时员必须再次 `POST /api/match/mic {"side":"A"|"B"}`，
  该操作清除锁存并开启新段，时钟才继续扣时。

### 一致性

所有状态变更与快照构建都在同一把可重入锁内完成；每个请求只采样一次当前时点
（响应中的 `as_of_ms`），快照包含同一份 segments / fault_reports / refunds / events。
转播端轮询 `GET /api/match` 永远读到线性一致的完整状态，不会看到补报处理一半的中间态。

### 回看轨迹（Replay）语义

`GET /api/sessions/{session_id}/replay?start_ms=S&end_ms=E`（快捷版
`GET /api/match/replay`）把录像窗口 `[S, E)` 重建成一条计时牌轨迹。实现是
`app/replay.py` 中的**纯函数重建器**：引擎在锁内复制一份不可变的已生效记录
（事件流、退还明细、额度、当前偏移），释放锁后在锁外计算，全程不读时钟推进、
不调用 `advance`、不写任何账本——所以轨迹请求既不推进现场计时账，也不阻塞
现场交麦/停表/补报；同一窗口、同一份记录永远返回同一结果，多路转播可各自反复
取长场次里的短窗口。

轨迹契约与关键时序：

- **窗口约定**：半开区间 `[start_ms, end_ms)`；`0 <= start_ms < end_ms`，
  且 `end_ms <= 服务端当前已进行时长`，否则 `409 REPLAY_WINDOW_NOT_ELAPSED`
  （与故障补报“只受理已过去时段”一致）。
- **`start_state`**：起点当刻的双方余时、`current_side`、`clock_running`、
  `zero_latched`（含起点当刻生效的操作）；**`end_state`** 同理覆盖终点当刻。
- **`points`**：严格位于 `(start_ms, end_ms)` 内、因四类原因改变计时的时点，
  每条 `changes[]` 标注 `kind ∈ {mic, stop, zero, refund}`、毫秒 `at_ms`、
  关联 `event_seq`（实时事件流序号）与明细（交麦方/段 ID、退还笔等）。
- **同毫秒多操作取最后状态**：标记按 `(at_ms, event_seq)` 排序，到零在推进中
  先于同一时刻的操作效果产生（与引擎内 `advance` 先结算、后处理操作的顺序一致）；
  同一毫秒的全部效果按服务端处理顺序应用后，`point.state` 只给**最后状态**，
  逐条过程保留在 `changes`（带 `order`）。
- **扣时计划 `intervals`**：边界为 `[start] + 各变化点时刻 + [end]`；
  每个区间 `speaker` 非空时 `charged_ms = end - start`（转播端按录像经过时间
  扣该方余时），`speaker=null`（停表、到零等待、回补后尚未重新交麦）时
  `charged_ms=0`。控制台⑤号卡片的拖动条即按此规则在前端积分，拖动录像位置时
  计时牌实时跟随。
- **回补不提前**：`refund` 点的 `at_ms` 取 `fault_reported` 事件时刻
  （= 报告的 `reported_at_ms` 原受理时点），与故障区间自身的 `[start_ms,end_ms)`
  无关；受理之前的任何录像位置都看不到该笔退还（测试与实测均核对）。
- **无人查询的到零也标出**：重建器按 1ms/ms 推进发言区间并在余额耗尽处精确
  插入 `zero` 点（`at_ms = 段起点 + 累计实扣`，跨受理中途的回补也正确），
  不依赖现场是否跑过懒结算或存在 `auto_zero` 事件。实测中轨迹推断零时点与
  回放后现场第一次结算产生的 `auto_zero` 事件**逐毫秒相等**。
- **到零回补后仍须重新交麦**：轨迹状态机同样维护 `zero_latched`——zero/refund
  都不改发言方；只有后续 `mic` 效果清除锁存并开启新段。因此“回补受理 → 重新交麦”
  之间的区间始终是 `speaker=null, charged_ms=0`。
- 轨迹终点状态与现场在同一虚拟/墙钟时点懒结算后的快照（余时、发言方、锁存）
  一致；`tests/test_replay.py` 的随机交叉核对与 `scripts/verify_replay.py`
  真实计时实测分别覆盖这一点。

### 余额恒等式（可用于核对）

```
remaining_X_ms = quota_X_ms − Σ segments.charged_ms(side=X) + Σ refunds.amount_ms(side=X)
```

快照同时给出 `quota_* / charged_* / refunded_* / remaining_*`，实测脚本会逐项校验。

---

## 3. HTTP API 一览

规范路由（单场快捷，`/docs` 演示推荐）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/match/start` | 开场，body `{quota_a_ms, quota_b_ms, name?}`，默认各 10 分钟 |
| `GET` | `/api/match` | 当前场次完整快照（转播端轮询） |
| `GET` | `/api/match/replay?start_ms=&end_ms=` | **当前场次回看轨迹**（窗口内变化点 + 逐段扣时计划，只读） |
| `POST` | `/api/match/mic` | 交麦 `{side:"A"\|"B"}` |
| `POST` | `/api/match/stop` | 停表（body 可省略，或 `{reason?}`） |
| `POST` | `/api/match/faults` | 补报故障 `{start_ms, end_ms, note?}`，返回报告+退还+快照 |
| `GET` | `/healthz` | 健康检查 |

带场次 ID 的资源路由（支持多场并存，功能等价）：

| 方法 | 路径 |
| --- | --- |
| `POST /api/sessions` | 创建场次 |
| `GET /api/sessions` | 列出全部场次 |
| `GET /api/sessions/{session_id}` | 场次快照 |
| `GET /api/sessions/{session_id}/replay?start_ms=&end_ms=` | **按场次取回看轨迹**（另有隐藏别名 `/trajectory`） |
| `POST /api/sessions/{session_id}/mic` | 交麦 |
| `POST /api/sessions/{session_id}/stop` | 停表 |
| `POST /api/sessions/{session_id}/fault-reports` | 补报故障 |

另有直觉别名（不出现在 schema 文档中）：`POST /api/start`、`GET /api/state`、
`POST /api/mic`、`POST /api/stop`、`POST /api/fault`，以及回看别名
`GET /api/match/trajectory`、`GET /api/sessions/{id}/trajectory`。

错误响应统一为：

```json
{"detail": {"code": "SIDE_EXHAUSTED", "message": "A 方余时已为 0：…"}}
```

业务错误码：`SESSION_NOT_FOUND`(404)、`INVALID_INTERVAL`(422)、`INVALID_SIDE`(422)、
`FAULT_INTERVAL_NOT_ELAPSED`(409)、`REPLAY_WINDOW_NOT_ELAPSED`(409，回看终点晚于当前已进行时长)、
`SIDE_EXHAUSTED`(409)；请求体/查询参数校验错误为 FastAPI 默认 422。

### curl 走一遍“跨双方重叠回补 + 到零后回补”

```bash
BASE=http://localhost:8000

# 开场：A/B 各 120 秒（演示可用更小额度）
curl -s -X POST $BASE/api/match/start -H 'Content-Type: application/json' \
  -d '{"name":"演示场","quota_a_ms":120000,"quota_b_ms":120000}' | python3 -m json.tool

# 交麦 A，发言约 0.8s 后交麦 B，再约 0.8s 停表
curl -s -X POST $BASE/api/match/mic  -H 'Content-Type: application/json' -d '{"side":"A"}'
sleep 0.8
curl -s -X POST $BASE/api/match/mic  -H 'Content-Type: application/json' -d '{"side":"B"}'
sleep 0.8
curl -s -X POST $BASE/api/match/stop -H 'Content-Type: application/json' -d '{}'

# 查看段边界（start_ms / charged_ms），据此构造跨越两段的故障区间
curl -s $BASE/api/match | python3 -m json.tool

# 补报一个跨 A/B 两段的故障（示例偏移需按上一步实际段边界调整）
curl -s -X POST $BASE/api/match/faults -H 'Content-Type: application/json' \
  -d '{"start_ms":252,"end_ms":1358,"note":"话筒故障跨换人"}' | python3 -m json.tool

# 重叠补报只退新增部分；完全重复的报告 refunds 为 []
curl -s -X POST $BASE/api/match/faults -H 'Content-Type: application/json' \
  -d '{"start_ms":1200,"end_ms":1800}' | python3 -m json.tool
```

到零后回补：

```bash
curl -s -X POST $BASE/api/match/start -H 'Content-Type: application/json' \
  -d '{"quota_a_ms":1500,"quota_b_ms":60000}'   # A 只有 1.5s
curl -s -X POST $BASE/api/match/mic   -H 'Content-Type: application/json' -d '{"side":"A"}'
sleep 2                                        # A 自动到零停表
curl -s $BASE/api/match | python3 -m json.tool # remaining_a_ms=0, current_side=null

curl -s -X POST $BASE/api/match/mic -H 'Content-Type: application/json' -d '{"side":"A"}'
# => 409 SIDE_EXHAUSTED（回补前不允许直接开）

# 用到零段的 [start_ms, start_ms+charged_ms) 补报，拿回 1500ms
curl -s -X POST $BASE/api/match/faults -H 'Content-Type: application/json' \
  -d '{"start_ms":1,"end_ms":1501}' | python3 -m json.tool
curl -s $BASE/api/match | python3 -m json.tool # remaining_a_ms=1500，current_side 仍为 null

# 必须重新交麦才开表
curl -s -X POST $BASE/api/match/mic -H 'Content-Type: application/json' -d '{"side":"A"}'
```

回看轨迹（录像拖回演示；窗口端点用服务端 `as_of_ms` 或段边界对齐）：

```bash
BASE=http://localhost:8000

# 取整场 [0, 当前) 的轨迹：起点状态 + 全部内部变化点 + 逐段扣时计划
curl -s "$BASE/api/match/replay?start_ms=0&end_ms=3000" | python3 -m json.tool

# 按场次取（多场并存时）；短窗口可被多路转播反复拉取
SID=$(curl -s $BASE/api/sessions | python3 -c "import json,sys; print(json.load(sys.stdin)['sessions'][0]['session_id'])")
curl -s "$BASE/api/sessions/$SID/replay?start_ms=1200&end_ms=2600" | python3 -m json.tool

# 典型返回（真实实测数据，见 VERIFICATION.md）：
# start_state@0  : {remaining_a_ms:1500, current_side:null}      # 首次交麦在 1ms
# points@1      : mic A        -> state current_side=A
# points@1501   : zero A       -> remaining_a=0, current_side=null, zero_latched.A=true（无人查询也标出）
# points@1596   : refund +1500 -> remaining_a=1500, current_side=null（回补只在受理时点生效）
# points@2002   : mic A        -> current_side=A, latch 清除（必须重新交麦）
# points@2507   : stop         -> remaining_a=995
# intervals     : [1,1501) A 扣1500；[1501,1596) 停表0；[1596,2002) 回补后未交麦 0；
#                 [2002,2507) A 扣505；其余停表 0
```

在 <http://localhost:8000/docs> 打开 **“回看轨迹”** 分组，直接在
`GET /api/sessions/{session_id}/replay` 的 “Try it out” 里填 `start_ms/end_ms`
即可演示；<http://localhost:8000/console> 的 **⑤ 回看轨迹** 卡片还提供可拖动的
录像位置滑块，拖动时计时牌按轨迹区间实时积分跟随。

自动化的等价实测（含断言与独立重算）见 `scripts/verify_live.py`（实时记账 32 项）
与 `scripts/verify_replay.py`（回看轨迹 32 项，含跨回补时点、无人查询到零、
回补后重新交麦、同窗重复一致性与接缝核对），其最近一次运行结果记录在
[`VERIFICATION.md`](./VERIFICATION.md)。

---

## 4. 目录结构

```
app/
  main.py            # FastAPI 应用、路由、异常映射、CORS、/docs、/console
  engine.py          # 计时状态机、段账本、故障并集与退还算法、replay_window 只读复制（线程安全，时钟可注入）
  replay.py          # 回看轨迹纯重建器：记录副本 → 变化点分组/同毫秒最后状态/到零推断/扣时区间（无副作用）
  schemas.py         # Pydantic v2 请求/响应模型（OpenAPI 契约，含 ReplayTrajectory 等）
  store.py          # 内存场次注册表（当前单场 + 多场）
  clock.py          # SystemClock（单调毫秒）/ FakeClock（测试）
  static/console.html  # 单文件演示控制台（含⑤回看轨迹卡片与拖动跟随）
tests/
  test_engine.py    # 17 个引擎用例（含 3 个参数化）：虚拟时钟覆盖全部语义 + 300 步随机不变量
  test_api.py        # 6 个 HTTP 用例：TestClient + FakeClock、错误码、并发轮询一致性
  test_replay.py     # 14 个回看轨迹用例：起点状态/变化点/区间、跨回补+无人查询到零、
                     # 回补后重新交麦、同毫秒顺序、只读确定性、随机交叉核对、HTTP 契约/错误码
scripts/
  verify_live.py     # 真实服务/真实墙钟的 32 项实时记账端到端实测（标准库，零依赖）
  verify_replay.py   # 真实服务/真实墙钟的 32 项回看轨迹端到端实测（标准库，零依赖）
Dockerfile
docker-compose.yml   # debate-timer + verify / replay-verify / test 可选 profile
requirements.txt / requirements-dev.txt
pytest.ini
```

## 5. 已实现 / 未完成与边界

**已实现**：双方额度；交麦 A/B（幂等重复交同一方）；停表；按实际经过扣时；
到零精确自动停表 + 锁存；故障区间校验（过去时段）；跨多段/跨双方按实扣重叠分别退还；
区间并集去重（重叠补报只退一次、重复报告零退还）；回补只改余时；
到零回补后须重新交麦；一致快照供转播轮询；OpenAPI `/docs`；可视化控制台
（含回看轨迹拖动演示）；Docker Compose（含 healthcheck 与 verify / replay-verify /
test profile）；**按场次回看轨迹 API**（起点双方余时与发言方、窗口内四类变化点及
同毫秒最后状态、逐段扣时计划、回补按受理时点生效、无人查询到零精确标出、
回补后重新交麦规则、只读不改动现场账、短窗口可反复取）；
37 个自动化测试 + 32 项实时记账实测 + 32 项回看轨迹实测。

**已知限制 / 未完成项**：

- 状态为**进程内存**且要求单 worker：容器重启数据丢失，不支持多副本水平扩展；
  生产化需把 `SessionRegistry`/引擎账本持久化到 SQLite/Redis/Postgres（引擎已与存储解耦；
  回看重建器只依赖记录副本，换存储后同样适用）。
- 回看轨迹基于“请求时刻已生效的全部记录”重建：若回看之后又收到新的补报，
  同一历史窗口的轨迹会包含新补报（但其退时仍落在该补报的**受理时点**）；
  接口不提供“记录版本号 / 按某个历史快照版本回看”的版本化能力（`as_of_ms` 仅标示
  本次依据记录的服务端时点）。
- 无认证/鉴权与操作审计用户体系；CORS 全开放（便于转播端接入，公网部署前需收敛）。
- 时间基准为服务端单调时钟；补报偏移由计时员按“开场”对齐填写，
  未做客户端时钟同步/签名。若未来需要多终端对时，可增加 `GET /api/match` 返回
  `as_of_ms` 与服务端墙钟时间供客户端校准。
- 未做“整场结束/结算报告/导出”等赛事运营功能（当前 `stop` 即停止计时，无终场状态机）；
  回看窗口终点不得超过服务端当前已进行时长（不提供纯未来推演）。
- 本沙箱无 Docker 运行时（无 `docker` 命令、无 root、user namespace 被禁），
  因此 Compose 未在该环境实际 `up`；已做 YAML 语法/结构校验，并用与容器相同的
  Uvicorn 命令 + 锁定依赖在本机完成全部运行与两套实测（详见 VERIFICATION.md）。
