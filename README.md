# 厂区换线 · 二层转发演练（FastAPI）

换线前值班员用的 L2 转发演练台：输入**根桥、链路两端端口与正整数代价、终端 MAC 接入口**，
按“到根桥最低总代价”选树（同价先比**上游交换机编号**、再比**本地端口号**）；
终端互发试帧时逐跳学习源 MAC，未知目的**沿树泛洪**；接口返回**实收口**以及每一跳的
**转发端口与方式**。支持链路断开/恢复，会导致交换机失联的改动一律 **409 退回、沿用原状态**；
切线后首帧保证送达，并对 MAC 表做“下一跳是否变化”的定向调和——未变条目继续命中，已变条目重新学习。

- 技术栈：FastAPI + Pydantic v2 + Uvicorn；状态为进程内内存态（线程锁保护）。
- 一键启动：`docker compose up --build`（访问 http://127.0.0.1:8000 ，交互文档 `/docs`）。
- 可试跑换线：`bash scripts/demo_cutover.sh`（对运行中的服务顺序发 curl 请求）。
- 自动化自测：`python3 scripts/self_test.py`（74 条断言，TestClient 全流程）。

---

## 1. 目录结构

```
/workspace
├── app/
│   ├── main.py          # FastAPI 路由、异常处理、CORS、启动自动装载种子
│   ├── schemas.py       # 请求/响应 Pydantic 模型（拓扑、链路、终端、试帧）
│   ├── engine.py        # 核心引擎：校验、Dijkstra 选树+tie-break、
│   │                    #   帧逐跳学习/查表/单播/泛洪、断链安全校验、MAC 调和
│   └── seed.py          # 内置“厂区换线”7 交换机 / 8 链路 / 5 终端种子拓扑
├── scripts/
│   ├── demo_cutover.sh  # 可直接试跑的换线 curl 脚本（12 步，含 409 退回演示）
│   └── self_test.py     # 交付自测：74 条断言覆盖全部关键规则
├── examples/
│   └── cutover.http     # VS Code / JetBrains REST Client 请求集
├── docs/
│   ├── self-test-output.txt   # 自测完整输出（74 通过 / 0 失败）
│   └── demo-live-output.txt   # 对真实 uvicorn 跑 demo_cutover.sh 的完整响应记录
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── .dockerignore
```

## 2. 快速开始

### 方式 A：Docker Compose（任务要求的启动方式）

```bash
docker compose up --build        # 构建并后台启动，映射 8000 端口
# 健康检查
curl http://127.0.0.1:8000/health
# 另开终端跑换线脚本
bash scripts/demo_cutover.sh
# 容器内跑自动化自测（TestClient，不需要额外端口）
docker compose run --rm app python scripts/self_test.py
docker compose down
```

### 方式 B：本地 Python（已在交付环境实测）

```bash
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
bash scripts/demo_cutover.sh
python3 scripts/self_test.py
```

启动时若未显式提交拓扑，会自动装载 `app/seed.py` 的厂区换线种子，开箱即可演练。

## 3. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查与当前状态计数 |
| GET | `/` | 服务信息与端点清单 |
| GET | `/docs` | Swagger 交互文档 |
| GET | `/api/topology` | 当前拓扑 + 计算出的生成树（每台交换机的根代价/根端口/上游/树端口/阻塞端口） |
| POST | `/api/topology` | 提交自定义拓扑并选树（同时清空学习表）；非法输入返回 422 |
| POST | `/api/topology/load-seed` | 重新装载种子拓扑 |
| POST | `/api/reset` | 等价于重新装载种子（完整复位） |
| GET | `/api/mac-table` | 各交换机 MAC 学习表（端口、下一跳、学习帧、命中次数） |
| POST | `/api/frames` | 发送一帧 `{"src_mac","dst_mac","note"?}`，返回完整逐跳 trace |
| POST | `/api/links/{link_id}/disconnect` | 断开链路；会导致交换机失联时返回 **409 `would_disconnect`** 且状态不变 |
| POST | `/api/links/{link_id}/restore` | 恢复链路，重算树并调和 MAC 表 |

错误响应统一为 `{"error":{"code","message","details"}}`。

### 3.1 提交拓扑的请求体

```json
{
  "root": 1,
  "switches": [{"id": 1, "name": "根桥"}, {"id": 2}],
  "links": [
    {"id": "L1", "cost": 2,
     "a": {"switch": 1, "port": 1}, "b": {"switch": 2, "port": 1}}
  ],
  "terminals": [
    {"mac": "02:00:00:01:00:01", "name": "工位A", "switch": 4, "port": 10}
  ]
}
```

约束（违反返回 422 并带 `code`）：根桥必须存在；链路代价为 ≥1 整数；同一
`(交换机, 端口)` 不能被两条链路端点或终端接入口重复占用；MAC 唯一且可识别
（支持 `aa:bb:..`、`aa-bb-..`、`aabb.ccdd.eeff`、12 位十六进制）；初始拓扑必须
从根桥可达全部交换机。

### 3.2 试帧响应关键字段

```json
{
  "frame_id": "F0004-xxxx", "frame_seq": 4,
  "delivered": true,
  "receive_port": {"switch": 5, "port": 10, "terminal_mac": "02:..:01", "terminal_name": "..."},
  "delivery_path": {"switch_path": [4,3,1,2,6,5], "hops": [ {"switch":4,"ingress_port":10,"egress_port":2,"link_id":"L-NEW-LINE","next_switch":3}, ... ]},
  "hops": [
    {"seq":1,"switch":4,"ingress":{"kind":"terminal","port":10,"terminal_mac":"..."},
     "learning":{"mac":"<源>","port":10,"action":"learned|updated|refreshed","previous_port":null},
     "destination_lookup":{"mac":"<目的>","found":false,"port":null},
     "decision":"flood",
     "egress":[{"port":2,"method":"flood","kind":"switch_link","link_id":"L-NEW-LINE","peer_switch":3,"peer_port":1}]}
  ],
  "flood_ports": [ {"switch":4,"port":2,"method":"flood","link_id":"L-NEW-LINE","peer_switch":3, ...} ],
  "summary": {"hops_processed":6,"unicast_hops":[4,5,6],"flood_hops":[1,2,3],"flood_port_count":4},
  "mac_tables": {"tables": {"4": [ ... ]}}
}
```

- `hops` 按帧在树中的处理顺序（BFS、出口端口号升序，确定性）给出**每一跳**：
  入端口、源 MAC 学习动作、目的查表结果、决策（`unicast`/`flood`）、每个转发出口及方式。
- `receive_port` 是目的终端实际收到帧的接入口；`delivered=false` 仅可能出现在
  拓扑异常时（正常连通树 + 泛洪保证可达）。
- `flood_ports` 是所有“泛洪出口”的扁平清单，直接回答“哪些端口会泛洪”。

## 4. 核心语义（实现约定）

### 4.1 选树与 tie-break（`app/engine.py::_recompute_tree`）

1. 仅对 `up=true` 的链路建无向带权图，Dijkstra 求每台交换机到根的最低总代价 `dist`。
2. 每个非根交换机 `s` 在所有满足 `dist[peer] + cost(link) == dist[s]` 的候选上联端口中，
   按 `(上游交换机编号 peer, 本地端口号 local_port)` **升序取最小**作为根端口/父链路。
   这正是题述“同价时先比上游交换机编号，再比本地端口号”。
3. 因代价为正，被选父节点的 `dist` 严格更小，父指针不可能成环；N 台交换机恰选 N−1 条
   链路构成一棵根树。未入选的 up 链路端点记入 `blocked_ports`（阻塞，不转发、不泛洪）。
4. 种子中专门构造了 tie 用例的等价场景在自测里：SW4 两条等代价候选
   `经 SW2(p1)` 与 `经 SW3(p2)` → 选上游编号更小的 SW2；SW5 两条候选上游同为 SW2、
   本地口 p1/p2 → 选 p1。

### 4.2 逐跳学习与转发（`send_frame`）

- 帧从源终端接入口进入其接入交换机；用队列在当前树上逐跳处理，每台交换机每帧处理一次。
- 每跳先把**源 MAC 学习到入端口**：新条目 `learned`、同口刷新 `refreshed`、异口迁移 `updated`。
- 再查**目的 MAC**：命中且学习端口仍在当前树转发集合内 → 单播，`egress` 仅一个端口、
  方式 `unicast`，并累加 `hit_count`；未命中（或条目已被调和删除/端口失效）→
  泛洪：向该交换机**除入端口外的全部转发端口**（树链路端口 + 本机电终端接入口）各发一份，
  每个出口方式 `flood`。
- 泛洪在无环树上自然终止；到达目的终端接入口时置 `delivered=true` 与 `receive_port`。
  阻塞链路端口与已断开链路绝不参与转发。

### 4.3 链路变更的失联保护（`disconnect_link`）

- 断开前先在“移除该链路”的候选图上从根 BFS；若有交换机不可达根桥，抛出
  `409 would_disconnect`（`details.affected_switches`），**不修改任何状态**，
  链路仍 up、树与 MAC 表原样保留（自测验证了 L-WH-UPLINK 切断被拒后 SW7 条目仍在）。
- 连通才置 `down`、重算树。恢复链路总是允许（只会增加连通性），同样重算并调和。
- 对已处于目标状态的链路重复调用为幂等 no-op（`changed:false`）。

### 4.4 树变化后的 MAC 条目定向调和（`_reconcile_mac_tables`）

以登记的“MAC → 终端接入口（交换机+端口）”为权威归属，用新树计算每个交换机到该 MAC 的
**规范出端口** `canonical_egress`：

- 学习端口 == 规范出端口 → 下一跳未变，**保留**，后续帧继续命中；
- 不一致 → 下一跳已变，**删除该条目**（等价于 STP 拓扑变更时的定向清除），
  下一帧对该目的查表 miss → 泛洪并在沿途重新学习。

变更响应的 `reconciliation.kept / removed` 逐条给出 `switch/mac/old_port/expected_port/
新旧 next_hop`，可直接核对“继续命中”与“须重新学习”的条目。

## 5. 种子换线场景与试跑预期

种子拓扑（`app/seed.py`）的准确连接如下（端口为“本端端口”，代价为正整数）：

| 链路 ID | 端点 A | 端点 B | 代价 | 初态是否入树 |
| --- | --- | --- | --- | --- |
| L-ROOT-A | SW1:p1（根） | SW2:p1 | 2 | ✅ |
| L-ROOT-B | SW1:p2（根） | SW3:p1 | 2 | ✅ |
| **L-OLD-LINE（旧线/切线对象）** | SW2:p2 | SW4:p1 | 1 | ✅（SW4 根端口 p1，经 SW2） |
| **L-NEW-LINE（新线/备用）** | SW3:p2 | SW4:p2 | 3 | ❌ 阻塞（切线后入树，SW4 根端口变 p2 经 SW3） |
| L-AGG-B6 | SW2:p3 | SW6:p1 | 1 | ✅ |
| L-B6-SW5 | SW6:p2 | SW5:p1 | 1 | ✅（SW5 根端口 p1 经 SW6） |
| L-SW3-SW5 | SW3:p3 | SW5:p2 | 5 | ❌ 阻塞（高代价冗余） |
| L-WH-UPLINK（仓储唯一上联） | SW5:p3 | SW7:p1 | 1 | ✅（切断会使 SW7 失联 → 409 退回） |

| 终端 MAC | 名称 | 接入口 |
| --- | --- | --- |
| `02:00:00:01:00:01` | T-LINE1-A 一产线工位 A（试帧源/目的之一） | SW4:p10 |
| `02:00:00:01:00:02` | T-LINE1-B 一产线工位 B（同交换机，泛洪可见） | SW4:p11 |
| `02:00:00:02:00:01` | T-LINE2-A 二产线工位 A（试帧另一端） | SW5:p10 |
| `02:00:00:02:00:02` | T-WH-A 仓储终端 | SW7:p10 |
| `02:00:00:00:00:04` | T-DUTY 值班机 | SW2:p10 |

关键路径：初态 A(SW4:p10)→B(SW5:p10) 走 **SW4–SW2–SW6–SW5（旧线 L-OLD）**；
切断 L-OLD 后新树路径为 **SW4–SW3–SW1–SW2–SW6–SW5（新线 L-NEW + 根桥绕行）**。

`demo_cutover.sh` 的 12 步与**实测预期**（已在本环境真实运行，记录见
`docs/demo-live-output.txt`）：

| 步骤 | 请求 | 预期 | 实测 |
| --- | --- | --- | --- |
| 0–2 | health / load-seed / topology | 200；初始树含 L-OLD、不含 L-NEW | ✅ |
| 3 | A→B 冷帧 | `delivered=true`，实收 SW5:p10；7 台交换机全经过；SW4 从旧线 p1 与 p11 泛洪；SW3 泛洪无出口（p2/p3 阻塞） | ✅ |
| 4 | B→A 反向帧 | 路径 [5,6,2,4]，4 跳全 `unicast`，无泛洪 | ✅ |
| 5 | A→B 热帧 | 4 跳全单播命中 | ✅ |
| 6 | 断开 L-WH-UPLINK | **HTTP 409 `would_disconnect`，affected=[7]** | ✅ 实测 409 |
| 7 | 再查 topology | L-WH 仍 `up=true,tree=true`，MAC 表未变 | ✅ |
| 8 | 断开 L-OLD-LINE | 200；新树 SW4 根口 p2 经 SW3/L-NEW（代价 5）；调和 **删除 4 条、保留 7 条** | ✅ removed=4 kept=7 |
| 9 | **切线后首帧 A→B** | **送达 SW5:p10**；决策序 `SW4 flood → SW3 flood → SW1 flood → SW2 uni → SW6 uni → SW5 uni`；泛洪口含 **SW4:p2(L-NEW-LINE)**；SW2-B@p3、SW6-B@p2、SW5-B@p10 未变条目命中；A 在 SW3/SW1/SW2 重新学到新端口 | ✅ 与断言一致 |
| 10 | 切线后第二帧 B→A | 新路径 [5,6,2,1,3,4]，6 跳全单播、`flood_ports=[]` | ✅ |
| 11 | 恢复 L-OLD | 树边集合回到初始 6 条；SW4 根口回到 p1/L-OLD；调和再次清理 | ✅ |
| 12 | GET mac-table | 各表含 `hit_count` 等，可核对命中 | ✅ |

## 6. 自测与实测记录

- `scripts/self_test.py`（基于 FastAPI TestClient，不依赖外部端口）共 **74 条断言全部通过**，
  覆盖：种子树与全部关键根端口/阻塞端口；两级 tie-break（上游编号 → 本地端口）；
  拓扑校验 422（根缺失/端口冲突/不连通）；冷帧泛洪拓扑与阻塞口不泛洪；双向学习与热帧命中；
  失联切断 409 且状态/MAC 表不变、未知链路 404；切线后的调和计数与逐条 old→expected；
  **切线首帧送达 + 混合 flood/unicast 决策序 + 新线泛洪口 + 未变条目命中 + 已变条目重学**；
  切线后第二帧全新树纯单播；恢复归位；帧输入校验 404/422。
  完整输出：`docs/self-test-output.txt`（`结果：74 通过 / 0 失败`）。
- 另用 `uvicorn app.main:app` 启动真实 HTTP 服务，执行 `scripts/demo_cutover.sh`
  （curl + python json.tool），完整响应留存 `docs/demo-live-output.txt`（4978 行，
  各步 HTTP 状态码：除第 6 步预期 409 外均 200）。
- 并用标准库 `urllib` 对在跑的服务复跑精简序列，关键实测输出：

```text
unsafe cut L-WH -> 409 would_disconnect {'link_id': 'L-WH-UPLINK', 'affected_switches': [7]}
cut L-OLD -> 200 removed= 4 kept= 7
first post-cut frame: 200 delivered= True recv= 5 10
hop order/decision: [(4,'flood'),(3,'flood'),(1,'flood'),(2,'unicast'),(6,'unicast'),(5,'unicast')]
flood ports: [(4,2,'L-NEW-LINE'),(4,11,'02:00:00:01:00:02'),(3,1,'L-ROOT-B'),(1,1,'L-ROOT-A')]
lookup hits at SW2/SW6/SW5 for B: [(2,True,3),(6,True,2),(5,True,10)]
second post-cut frame: 200 delivered= True path= [5,6,2,1,3,4] floods= 0
restore -> 200 tree edges= ['L-AGG-B6','L-B6-SW5','L-OLD-LINE','L-ROOT-A','L-ROOT-B','L-WH-UPLINK']
LIVE HTTP CHECK OK
```

- 交付前核对：`python3 -m compileall app scripts` 通过；`bash -n scripts/demo_cutover.sh` 通过；
  `docker-compose.yml` YAML 解析通过；按 `requirements.txt` 在干净目标目录安装依赖
  （FastAPI 0.165.0 / Pydantic 2.14.4 / Uvicorn / httpx）后，以禁用用户站点的干净
  环境运行自测仍 74/74 通过；`/docs` 与 `/openapi.json` 正常（10 个业务路径）。

## 7. 未完成项与限制（如实说明）

1. **Docker Compose 未在本沙箱实际构建运行**：该环境没有 docker 二进制与守护进程
   （无 `/var/run/docker.sock`，且当前用户无 sudo/root，无法安装 dockerd）。
   已完成的等价验证：依赖按 `requirements.txt` 干净安装、Uvicorn 真实启动、curl 全脚本与
   74 条断言通过、compose YAML 与 Dockerfile 按 `python:3.12-slim` 编写并做了语法/配置核对。
   在具备 Docker 的评审环境执行 `docker compose up --build` 即可复现；若构建有问题请反馈。
2. 本项目是**协议行为演练模拟器**，不是真实交换机/STP 实现：未模拟 BPDU 分布式收敛、
   端口角色状态机（Listening/Learning）、MAC 老化定时器、VLAN/广播域隔离、链路聚合、
   多实例与持久化；状态仅存内存，重启或 `POST /api/reset` 回到种子。
3. 选树采用**集中式确定性计算**，但选择规则与题述 tie-break 完全一致，且结果可逐端口核对。
4. MAC 调和以输入登记的“MAC→接入口”为权威归属；未登记 MAC 的试帧返回 404
   （如需允许任意 MAC 试帧，可扩展为“未知终端也可指定接入位置”）。
5. 未提供图形化 Web 控制台（接口与 `/docs`、curl/HTTP 脚本已覆盖值班核对流程）；
   如需可视化拓扑与帧动画，可在现有 JSON 契约上加一个静态页面。
6. 未配置 CI/测试框架（自测为零额外依赖的纯断言脚本，可直接接入任意 CI 或
   `docker compose run --rm app python scripts/self_test.py`）。
