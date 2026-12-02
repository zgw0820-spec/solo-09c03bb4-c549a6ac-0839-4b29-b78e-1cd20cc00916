#!/usr/bin/env python3
"""交付前自测：以 FastAPI TestClient 走完整换线场景，并直接校验选树 tie-break。

运行（仓库根目录）：
    python3 scripts/self_test.py
依赖：fastapi、httpx（见 requirements.txt）。
退出码 0 表示全部断言通过。
"""
from __future__ import annotations

import json
import os
import sys
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app, engine  # noqa: E402
from app.schemas import TopologyIn  # noqa: E402
from app.seed import (  # noqa: E402
    MAC_LINE1_A as MAC_A,
    MAC_LINE1_B as MAC_C,
    MAC_LINE2_A as MAC_B,
    MAC_WH_A as MAC_WH,
    LINK_OLD,
    LINK_NEW,
    LINK_WH,
)

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        FAILURES.append(f"{name} :: {detail}")
        print(f"  FAIL  {name}  {detail}")


def jpost(client: TestClient, path: str, body=None):
    r = client.post(path, json=body if body is not None else {})
    return r


def find_hop(frame: dict, switch: int) -> dict:
    return next(h for h in frame["hops"] if h["switch"] == switch)


def flood_entries(frame: dict, switch: int) -> list[dict]:
    return [p for p in frame["flood_ports"] if p["switch"] == switch]


def run() -> int:
    print("== 0. 应用启动与种子装载 ==")
    with TestClient(app) as client:
        r = client.get("/health")
        check("GET /health 200", r.status_code == 200, f"status={r.status_code}")
        check("health 根桥=1", r.json().get("root") == 1, str(r.json()))
        r = client.post("/api/reset")
        check("POST /api/reset 200", r.status_code == 200, f"status={r.status_code} {r.text[:200]}")
        topo = client.get("/api/topology").json()
        check("种子 7 台交换机", len(topo["switches"]) == 7, str(len(topo["switches"])))
        check("种子 8 条链路", len(topo["links"]) == 8, str(len(topo["links"])))
        check("种子 5 个终端", len(topo["terminals"]) == 5, str(len(topo["terminals"])))

        print("== 1. 初始树：最低代价 + 自定义 tie-break 结果 ==")
        sw = topo["tree"]["switches"]
        check("SW4 根端口=1 经 SW2 走旧线",
              sw["4"]["root_port"] == 1 and sw["4"]["root_via"] == 2
              and sw["4"]["parent_link"] == LINK_OLD and sw["4"]["root_cost"] == 3,
              json.dumps(sw["4"], ensure_ascii=False))
        check("SW4 p2(新线) 为阻塞端口", 2 in sw["4"]["blocked_ports"], str(sw["4"]["blocked_ports"]))
        check("SW3 根端口=1 经根桥；p2/p3 阻塞",
              sw["3"]["root_port"] == 1 and sw["3"]["root_via"] == 1
              and sw["3"]["blocked_ports"] == [2, 3], str(sw["3"]))
        check("SW5 根端口=1 经 SW6；p3 用于 SW7 子树；p2 阻塞",
              sw["5"]["root_port"] == 1 and sw["5"]["root_via"] == 6
              and sw["5"]["tree_ports"] == [1, 3] and sw["5"]["blocked_ports"] == [2],
              str(sw["5"]))
        check("SW7 唯一上联根端口=1 经 SW5",
              sw["7"]["root_port"] == 1 and sw["7"]["root_via"] == 5
              and sw["7"]["parent_link"] == LINK_WH, str(sw["7"]))
        tree_ids = set(topo["tree"]["edges"] and [e["link_id"] for e in topo["tree"]["edges"]])
        check("树含 6 条边且为预期集合",
              tree_ids == {
                  "L-ROOT-A", "L-ROOT-B", LINK_OLD,
                  "L-AGG-B6", "L-B6-SW5", LINK_WH,
              }, str(sorted(tree_ids)))
        link_map = {l["id"]: l for l in topo["links"]}
        check("L-NEW-LINE 初态不在树中", link_map[LINK_NEW]["tree"] is False)
        check("L-SW3-SW5 初态不在树中", link_map["L-SW3-SW5"]["tree"] is False)

        print("== 2. tie-break 规则（自定义拓扑，API + 引擎直算） ==")
        tie_spec = {
            "name": "tie-break",
            "root": 1,
            "switches": [{"id": i} for i in range(1, 6)],
            "links": [
                {"id": "L1", "cost": 1, "a": {"switch": 1, "port": 1}, "b": {"switch": 2, "port": 1}},
                {"id": "L2", "cost": 1, "a": {"switch": 1, "port": 2}, "b": {"switch": 3, "port": 1}},
                # SW4 两条等代价候选：经 SW2(编号2, 本地p1) vs 经 SW3(编号3, 本地p2)
                {"id": "L3A", "cost": 2, "a": {"switch": 2, "port": 2}, "b": {"switch": 4, "port": 1}},
                {"id": "L3B", "cost": 2, "a": {"switch": 3, "port": 2}, "b": {"switch": 4, "port": 2}},
                # SW5 两条候选上游同为 SW2，比本地端口号：p1 胜 p2
                {"id": "L5A", "cost": 2, "a": {"switch": 2, "port": 3}, "b": {"switch": 5, "port": 1}},
                {"id": "L5B", "cost": 2, "a": {"switch": 2, "port": 4}, "b": {"switch": 5, "port": 2}},
            ],
            "terminals": [],
        }
        r = client.post("/api/topology", json=tie_spec)
        check("提交 tie-break 拓扑 200", r.status_code == 200, r.text[:300])
        if r.status_code == 200:
            tsw = r.json()["tree"]["switches"]
            check("同价比上游交换机编号：SW4 选 SW2/p1(L3A)",
                  tsw["4"]["root_via"] == 2 and tsw["4"]["root_port"] == 1
                  and tsw["4"]["parent_link"] == "L3A", json.dumps(tsw["4"]))
            check("上游相同比本地端口号：SW5 选 p1(L5A)",
                  tsw["5"]["root_via"] == 2 and tsw["5"]["root_port"] == 1
                  and tsw["5"]["parent_link"] == "L5A", json.dumps(tsw["5"]))
        # 引擎层再直接验证一次规则键
        eng_top = TopologyIn(**tie_spec)
        engine.load_topology(eng_top)
        check("引擎直算 SW4 父=2/口=1", engine.parent[4] == 2 and engine.root_port[4] == 1)
        check("引擎直算 SW5 父=2/口=1", engine.parent[5] == 2 and engine.root_port[5] == 1)
        client.post("/api/reset")  # 回到种子

        print("== 3. 拓扑校验 ==")
        bad_root = dict(tie_spec, root=99)
        r = client.post("/api/topology", json=bad_root)
        check("根桥不存在 -> 422", r.status_code == 422 and r.json()["error"]["code"] == "root_not_found",
              f"{r.status_code} {r.text[:160]}")
        conflict = {
            "root": 1,
            "switches": [{"id": 1}, {"id": 2}],
            "links": [
                {"id": "A", "cost": 1, "a": {"switch": 1, "port": 1}, "b": {"switch": 2, "port": 1}},
                {"id": "B", "cost": 1, "a": {"switch": 1, "port": 1}, "b": {"switch": 2, "port": 2}},
            ],
        }
        r = client.post("/api/topology", json=conflict)
        check("端口重复占用 -> 422 port_conflict",
              r.status_code == 422 and r.json()["error"]["code"] == "port_conflict",
              f"{r.status_code} {r.text[:160]}")
        disconnected = {
            "root": 1,
            "switches": [{"id": 1}, {"id": 2}],
            "links": [
                {"id": "A", "cost": 1, "a": {"switch": 1, "port": 1}, "b": {"switch": 1, "port": 2}},
            ],
        }
        # 自环会先被拒；改成两台不相连交换机（只有一台有链路）
        disconnected = {
            "root": 1,
            "switches": [{"id": 1}, {"id": 2}, {"id": 3}],
            "links": [
                {"id": "A", "cost": 1, "a": {"switch": 1, "port": 1}, "b": {"switch": 2, "port": 1}},
            ],
        }
        r = client.post("/api/topology", json=disconnected)
        check("初始拓扑不连通 -> 422 topology_disconnected",
              r.status_code == 422 and r.json()["error"]["code"] == "topology_disconnected",
              f"{r.status_code} {r.text[:160]}")
        client.post("/api/reset")

        print("== 4. 基线：冷帧泛洪 -> 反向学习 -> 热帧命中 ==")
        r = jpost(client, "/api/frames", {"src_mac": MAC_A, "dst_mac": MAC_B, "note": "cold"})
        check("冷帧 HTTP 200", r.status_code == 200, r.text[:200])
        f1 = r.json()
        check("冷帧送达（实收口 SW5:p10）",
              f1["delivered"] is True and f1["receive_port"] == {
                  "switch": 5, "switch_name": "LINE2-ACC-SW5-二产线接入",
                  "port": 10, "terminal_mac": MAC_B, "terminal_name": "T-LINE2-A-二产线工位A"},
              str(f1.get("receive_port")))
        check("冷帧遍历全部 7 台交换机", f1["summary"]["hops_processed"] == 7,
              str(f1["summary"]["hops_processed"]))
        h4 = find_hop(f1, 4)
        check("SW4 冷帧决策=flood 且学到 A@p10",
              h4["decision"] == "flood" and h4["learning"]["action"] == "learned"
              and h4["learning"]["port"] == 10, json.dumps(h4["learning"], ensure_ascii=False))
        f4ports = flood_entries(f1, 4)
        check("SW4 泛洪出口含旧线 p1(L-OLD) 与同机工位B p11",
              any(p["port"] == 1 and p["link_id"] == LINK_OLD and p["method"] == "flood" for p in f4ports)
              and any(p["port"] == 11 and p["terminal_mac"] == MAC_C for p in f4ports),
              json.dumps(f4ports, ensure_ascii=False))
        h3 = find_hop(f1, 3)
        check("SW3 从 p1 入、唯一树口即入端口 -> 泛洪无出口（阻塞口 p2/p3 不泛洪）",
              h3["decision"] == "flood" and h3["egress"] == [], json.dumps(h3["egress"], ensure_ascii=False))
        check("目的 B 经 SW5:p10 泛洪交付",
              any(p["switch"] == 5 and p["port"] == 10 and p["terminal_mac"] == MAC_B
                  for p in f1["flood_ports"]), "未找到 B 交付泛洪口")
        check("SW7 也被泛洪到达并从仓储口 p10 送出（非目的终端）",
              any(p["switch"] == 7 and p["port"] == 10 and p["terminal_mac"] == MAC_WH
                  for p in f1["flood_ports"]), "未找到 SW7 泛洪口")
        check("阻塞链路 L-NEW / L-SW3-SW5 的端口从未出现在泛洪口",
              not any(p.get("link_id") in (LINK_NEW, "L-SW3-SW5") for p in f1["flood_ports"]),
              json.dumps(f1["flood_ports"], ensure_ascii=False))

        r = jpost(client, "/api/frames", {"src_mac": MAC_B, "dst_mac": MAC_A, "note": "reverse"})
        check("反向帧 HTTP 200", r.status_code == 200, r.text[:200])
        f2 = r.json()
        check("反向帧送达 SW4:p10",
              f2["delivered"] and f2["receive_port"]["switch"] == 4
              and f2["receive_port"]["port"] == 10, str(f2.get("receive_port")))
        check("反向帧沿旧树 [5,6,2,4] 全程单播、无泛洪",
              f2["delivery_path"]["switch_path"] == [5, 6, 2, 4]
              and f2["summary"]["flood_hops"] == []
              and f2["summary"]["unicast_hops"] == [1, 2, 3, 4],
              json.dumps(f2["summary"], ensure_ascii=False))

        r = jpost(client, "/api/frames", {"src_mac": MAC_A, "dst_mac": MAC_B, "note": "warm"})
        f3 = r.json()
        check("热帧 A->B 全程单播命中",
              f3["delivered"] and f3["summary"]["flood_hops"] == []
              and len(f3["summary"]["unicast_hops"]) == 4, json.dumps(f3["summary"]))
        mt = client.get("/api/mac-table").json()["tables"]
        check("基线后关键条目：SW2-A@p2 / SW2-B@p3 / SW4-B@p1 / SW1-A@p1 / SW3-A@p1",
              any(e["mac"] == MAC_A and e["port"] == 2 for e in mt["2"])
              and any(e["mac"] == MAC_B and e["port"] == 3 for e in mt["2"])
              and any(e["mac"] == MAC_B and e["port"] == 1 for e in mt["4"])
              and any(e["mac"] == MAC_A and e["port"] == 1 for e in mt["1"])
              and any(e["mac"] == MAC_A and e["port"] == 1 for e in mt["3"]),
              json.dumps(mt, ensure_ascii=False))

        print("== 5. 失联保护：切断仓储唯一上联必须 409 且状态不变 ==")
        r = client.post(f"/api/links/{LINK_WH}/disconnect")
        check("切断 L-WH-UPLINK -> 409", r.status_code == 409, f"status={r.status_code} body={r.text[:200]}")
        body = r.json().get("error", {})
        check("错误码 would_disconnect 且受影响交换机=[7]",
              body.get("code") == "would_disconnect" and body.get("details", {}).get("affected_switches") == [7],
              json.dumps(body, ensure_ascii=False))
        topo2 = client.get("/api/topology").json()
        lwh = {l["id"]: l for l in topo2["links"]}[LINK_WH]
        check("退回后 L-WH 仍 up 且仍在树中", lwh["up"] is True and lwh["tree"] is True, str(lwh))
        mt2 = client.get("/api/mac-table").json()["tables"]
        check("退回后 MAC 表未变（SW7 仍有 A@p1）",
              any(e["mac"] == MAC_A and e["port"] == 1 for e in mt2["7"]), json.dumps(mt2.get("7")))
        r = client.post("/api/links/NO-SUCH-LINK/disconnect")
        check("断开不存在的链路 -> 404", r.status_code == 404, f"status={r.status_code}")

        print("== 6. 正式切线：断开旧线，树切换 + MAC 条目定向调和 ==")
        r = client.post(f"/api/links/{LINK_OLD}/disconnect")
        check("切断 L-OLD-LINE -> 200 changed", r.status_code == 200 and r.json().get("changed") is True,
              f"status={r.status_code} {r.text[:200]}")
        cut = r.json()
        rec = cut["reconciliation"]
        removed_pairs = {(x["switch"], x["mac"]): (x["old_port"], x["expected_port"])
                         for x in rec["removed"]}
        kept_pairs = {(x["switch"], x["mac"]): x["port"] for x in rec["kept"]}
        check("调和删除 4 条下一跳已变条目", rec["removed_count"] == 4,
              json.dumps(rec["removed"], ensure_ascii=False))
        check("SW4-B: 旧 p1 -> 新规范 p2（已变，须重学）",
              removed_pairs.get((4, MAC_B)) == (1, 2), str(removed_pairs.get((4, MAC_B))))
        check("SW1-A: 旧 p1 -> 新 p2；SW2-A: 旧 p2 -> 新 p1；SW3-A: 旧 p1 -> 新 p2",
              removed_pairs.get((1, MAC_A)) == (1, 2)
              and removed_pairs.get((2, MAC_A)) == (2, 1)
              and removed_pairs.get((3, MAC_A)) == (1, 2), str(removed_pairs))
        check("7 条下一跳未变条目保留（SW2-B@p3/SW6-B@p2/SW5-B@p10/SW6-A@p1/SW5-A@p1/SW7-A@p1/SW4-A@p10）",
              rec["kept_count"] == 7
              and kept_pairs.get((2, MAC_B)) == 3 and kept_pairs.get((6, MAC_B)) == 2
              and kept_pairs.get((5, MAC_B)) == 10 and kept_pairs.get((6, MAC_A)) == 1
              and kept_pairs.get((5, MAC_A)) == 1 and kept_pairs.get((7, MAC_A)) == 1
              and kept_pairs.get((4, MAC_A)) == 10,
              f"kept={json.dumps(rec['kept'], ensure_ascii=False)}")
        nsw = cut["tree"]["switches"]
        check("新树 SW4 根端口=p2 经 SW3 走新线（root_cost=5）",
              nsw["4"]["root_port"] == 2 and nsw["4"]["root_via"] == 3
              and nsw["4"]["parent_link"] == LINK_NEW and nsw["4"]["root_cost"] == 5,
              json.dumps(nsw["4"], ensure_ascii=False))
        check("新树 L-NEW 入树、L-OLD 已 down 且不在树",
              {l["id"]: l for l in cut["tree"]["edges"] and [{"id": e["link_id"]} for e in cut["tree"]["edges"]]}.get(LINK_NEW) is not None
              and cut["link"]["up"] is False and cut["link"]["tree"] is False)
        check("SW3 树端口变为 [1,2]，仅 p3 阻塞",
              nsw["3"]["tree_ports"] == [1, 2] and nsw["3"]["blocked_ports"] == [3],
              json.dumps(nsw["3"], ensure_ascii=False))
        check("新树路径 A<->B 为 [4,3,1,2,6,5]",
              engine.tree_path_switches(4, 5) == [4, 3, 1, 2, 6, 5],
              str(engine.tree_path_switches(4, 5)))

        print("== 7. 切线后首帧：必须送达；泛洪与命中混合 ==")
        r = jpost(client, "/api/frames", {"src_mac": MAC_A, "dst_mac": MAC_B,
                                           "note": "cutover-first"})
        check("切线首帧 HTTP 200", r.status_code == 200, r.text[:200])
        f4 = r.json()
        check("★切线后首帧送达★ 实收口 SW5:p10",
              f4["delivered"] is True and f4["receive_port"]["switch"] == 5
              and f4["receive_port"]["port"] == 10, str(f4.get("receive_port")))
        decisions = [h["decision"] for h in f4["hops"]]
        check("处理顺序与决策 = SW4 flood / SW3 flood / SW1 flood / SW2 uni / SW6 uni / SW5 uni",
              [h["switch"] for h in f4["hops"]] == [4, 3, 1, 2, 6, 5]
              and decisions == ["flood", "flood", "flood", "unicast", "unicast", "unicast"],
              f"order={[(h['switch'], h['decision']) for h in f4['hops']]}")
        dp = f4["delivery_path"]["hops"]
        check("交付路径逐跳端口标注正确（含父端本地端口）",
              [(h["switch"], h["ingress_port"], h["egress_port"], h.get("link_id"), h.get("next_switch"))
               for h in dp] == [
                  (4, 10, 2, LINK_NEW, 3),
                  (3, 2, 1, "L-ROOT-B", 1),
                  (1, 2, 1, "L-ROOT-A", 2),
                  (2, 1, 3, "L-AGG-B6", 6),
                  (6, 1, 2, "L-B6-SW5", 5),
                  (5, 1, 10, None, None),
              ], json.dumps(dp, ensure_ascii=False))
        f4_sw4 = find_hop(f4, 4)
        check("SW4 目的 B 查表未命中（旧条目已调和删除）-> 泛洪",
              f4_sw4["destination_lookup"]["found"] is False and f4_sw4["decision"] == "flood",
              json.dumps(f4_sw4["destination_lookup"], ensure_ascii=False))
        fp4 = flood_entries(f4, 4)
        check("★泛洪从新线 SW4:p2(L-NEW-LINE) 出去，并从 p11 送到同机工位B",
              any(p["port"] == 2 and p["link_id"] == LINK_NEW and p["peer_switch"] == 3
                  and p["method"] == "flood" for p in fp4)
              and any(p["port"] == 11 and p["terminal_mac"] == MAC_C for p in fp4),
              json.dumps(fp4, ensure_ascii=False))
        check("SW3/SW1 泛洪出口分别为朝根的 p1(L-ROOT-B) / p1(L-ROOT-A)",
              any(p["switch"] == 3 and p["port"] == 1 and p["link_id"] == "L-ROOT-B"
                  for p in f4["flood_ports"])
              and any(p["switch"] == 1 and p["port"] == 1 and p["link_id"] == "L-ROOT-A"
                  for p in f4["flood_ports"]), "缺泛洪口")
        h2 = find_hop(f4, 2)
        check("SW2 上未变的 B@p3 条目继续命中 -> 单播 p3",
              h2["destination_lookup"]["found"] is True
              and h2["destination_lookup"]["port"] == 3 and h2["decision"] == "unicast"
              and h2["egress"][0]["port"] == 3 and h2["egress"][0]["method"] == "unicast",
              json.dumps(h2["destination_lookup"], ensure_ascii=False))
        h6 = find_hop(f4, 6)
        check("SW6 上 B@p2 继续命中 -> 单播 p2",
              h6["destination_lookup"]["found"] is True and h6["egress"][0]["port"] == 2,
              json.dumps(h6["destination_lookup"], ensure_ascii=False))
        h5 = find_hop(f4, 5)
        check("SW5 上 B@p10 本地条目命中 -> 交付 p10",
              h5["destination_lookup"]["found"] is True and h5["egress"][0]["port"] == 10
              and h5["egress"][0].get("terminal_mac") == MAC_B, json.dumps(h5))
        check("已变条目重新学习：SW3-A learned@p2、SW1-A learned@p2、SW2-A learned@p1（调和时已删除旧条目）",
              find_hop(f4, 3)["learning"]["action"] == "learned"
              and find_hop(f4, 3)["learning"]["port"] == 2
              and find_hop(f4, 1)["learning"]["action"] == "learned"
              and find_hop(f4, 1)["learning"]["port"] == 2
              and find_hop(f4, 2)["learning"]["action"] == "learned"
              and find_hop(f4, 2)["learning"]["port"] == 1,
              "学习事件不符")
        check("未变条目学习动作仅 refreshed（SW6-A@p1 / SW5-A@p1 / SW4-A@p10）",
              find_hop(f4, 6)["learning"]["action"] == "refreshed"
              and find_hop(f4, 5)["learning"]["action"] == "refreshed"
              and find_hop(f4, 4)["learning"]["action"] == "refreshed",
              "刷新动作不符")
        check("切线首帧泛洪口不包含任何 down/阻塞链路端口",
              all(p.get("link_id") != LINK_OLD and p.get("link_id") != "L-SW3-SW5"
                  for p in f4["flood_ports"]), json.dumps(f4["flood_ports"], ensure_ascii=False))

        print("== 8. 切线后第二帧 B->A：新树全程单播 ==")
        r = jpost(client, "/api/frames", {"src_mac": MAC_B, "dst_mac": MAC_A, "note": "cutover-2"})
        f5 = r.json()
        check("第二帧送达 SW4:p10",
              f5["delivered"] and f5["receive_port"]["switch"] == 4
              and f5["receive_port"]["port"] == 10, str(f5.get("receive_port")))
        check("新树路径 [5,6,2,1,3,4] 且 6 跳全部 unicast、零泛洪",
              f5["delivery_path"]["switch_path"] == [5, 6, 2, 1, 3, 4]
              and f5["summary"]["flood_hops"] == []
              and len(f5["summary"]["unicast_hops"]) == 6
              and f5["flood_ports"] == [], json.dumps(f5["summary"], ensure_ascii=False))
        check("SW4 重新学到 B@p2（新线侧）",
              find_hop(f5, 4)["learning"]["action"] == "learned"
              and find_hop(f5, 4)["learning"]["port"] == 2,
              json.dumps(find_hop(f5, 4)["learning"], ensure_ascii=False))

        print("== 9. 恢复旧线：树归位，调和后帧仍送达 ==")
        r = client.post(f"/api/links/{LINK_OLD}/restore")
        check("恢复旧线 -> 200 changed", r.status_code == 200 and r.json().get("changed") is True,
              f"{r.status_code} {r.text[:200]}")
        rest = r.json()
        rest_ids = {e["link_id"] for e in rest["tree"]["edges"]}
        check("恢复后树边集合回到初始 6 条", rest_ids == tree_ids, str(sorted(rest_ids)))
        check("恢复后 SW4 根端口回到 p1 经 SW2/L-OLD",
              rest["tree"]["switches"]["4"]["root_port"] == 1
              and rest["tree"]["switches"]["4"]["parent_link"] == LINK_OLD)
        check("恢复调和再次处理已变条目（removed_count>=1）",
              rest["reconciliation"]["removed_count"] >= 1,
              json.dumps(rest["reconciliation"]["removed"], ensure_ascii=False))
        r = jpost(client, "/api/frames", {"src_mac": MAC_A, "dst_mac": MAC_B, "note": "after-restore"})
        f6 = r.json()
        check("恢复后首帧仍送达 SW5:p10",
              f6["delivered"] and f6["receive_port"]["switch"] == 5, str(f6.get("receive_port")))

        print("== 10. 帧输入校验 ==")
        r = jpost(client, "/api/frames", {"src_mac": "aa:bb:cc:dd:ee:ff", "dst_mac": MAC_B})
        check("未登记源 MAC -> 404 unknown_mac",
              r.status_code == 404 and r.json()["error"]["code"] == "unknown_mac", f"{r.status_code}")
        r = jpost(client, "/api/frames", {"src_mac": MAC_A, "dst_mac": MAC_A})
        check("源目相同 -> 422 same_mac", r.status_code == 422, f"{r.status_code}")
        r = jpost(client, "/api/frames", {"src_mac": "bad-mac", "dst_mac": MAC_B})
        check("非法 MAC -> 422 invalid_mac", r.status_code == 422, f"{r.status_code}")

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    if FAIL:
        print("失败项：")
        for f in FAILURES:
            print(" -", f)
        return 1
    print("全部自测断言通过 ✅")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(run())
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        sys.exit(2)
