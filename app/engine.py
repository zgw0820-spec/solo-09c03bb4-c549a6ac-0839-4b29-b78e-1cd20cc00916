"""二层转发演练核心引擎。

职责：
1. 持有拓扑（根桥、交换机、链路两端端口 + 正整数代价、终端 MAC 接入口）。
2. 按“到根桥最低总代价”选树；同价时依次比较 (上游交换机编号, 本地端口号)。
3. 逐帧模拟：逐跳学习源 MAC；目的已知则单播命中，未知则沿树泛洪；
   返回实收口以及每跳的入端口、学习动作、查表结果、转发端口与方式。
4. 链路断开/恢复：断开后若有交换机无法到达根桥则拒绝改动并原样回退；
   变更后重算树，并对 MAC 表做“下一跳是否仍一致”的定向调和：
   下一跳未变的条目保留（继续命中），下一跳已变的条目删除（须重新学习）。

本模块不依赖 FastAPI，可被 HTTP 层与自测脚本直接调用。
"""
from __future__ import annotations

import heapq
import re
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional

from .schemas import TopologyIn

MAC_RE = re.compile(r"^[0-9a-f]{12}$")


# ---------------------------------------------------------------------------
# 错误类型
# ---------------------------------------------------------------------------


class DrillError(Exception):
    """业务/校验错误；status 为建议的 HTTP 状态码。"""

    def __init__(self, message: str, *, status: int = 400, code: str = "drill_error",
                 details: Optional[dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.details = details or {}


class LinkWouldDisconnect(DrillError):
    def __init__(self, link_id: str, affected: list[int]):
        super().__init__(
            f"断开链路 {link_id} 会使交换机 {affected} 无法到达根桥，"
            "该改动已退回，拓扑与 MAC 学习状态保持不变。",
            status=409,
            code="would_disconnect",
            details={"link_id": link_id, "affected_switches": affected},
        )


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def normalize_mac(raw: str) -> str:
    """把多种 MAC 写法规范化为小写冒号形式。

    接受 ``aa:bb:cc:dd:ee:ff``、``aa-bb-cc-dd-ee-ff``、
    ``aabb.ccdd.eeff``、``aabbccddeeff``（大小写不敏感）。
    """
    if not isinstance(raw, str):
        raise DrillError("MAC 地址必须是字符串", status=422, code="invalid_mac")
    s = raw.strip().lower()
    compact = re.sub(r"[:\-.]", "", s)
    if not MAC_RE.match(compact):
        raise DrillError(
            f"MAC 地址格式无法识别：{raw!r}（应为 6 字节十六进制）",
            status=422, code="invalid_mac",
        )
    return ":".join(compact[i:i + 2] for i in range(0, 12, 2))


def mac_compact(mac: str) -> str:
    return mac.replace(":", "")


def _reachable(root: int, links: dict[str, "Link"], down: set[str]) -> set[int]:
    """从根桥沿未断开链路 BFS，返回可达交换机集合（纯函数，便于装载前校验）。"""
    seen = {root}
    q: deque[int] = deque([root])
    while q:
        s = q.popleft()
        for lid, lk in links.items():
            if lid in down:
                continue
            if lk.a_switch == s:
                nxt = lk.b_switch
            elif lk.b_switch == s:
                nxt = lk.a_switch
            else:
                continue
            if nxt not in seen:
                seen.add(nxt)
                q.append(nxt)
    return seen


# ---------------------------------------------------------------------------
# 领域数据结构
# ---------------------------------------------------------------------------


@dataclass
class Link:
    id: str
    a_switch: int
    a_port: int
    b_switch: int
    b_port: int
    cost: int
    up: bool = True

    def endpoint_port(self, switch_id: int) -> int:
        if switch_id == self.a_switch:
            return self.a_port
        if switch_id == self.b_switch:
            return self.b_port
        raise KeyError(f"交换机 {switch_id} 不是链路 {self.id} 的端点")

    def peer(self, switch_id: int) -> tuple[int, int]:
        """返回 (对端交换机, 对端在本链路上的端口)。"""
        if switch_id == self.a_switch:
            return self.b_switch, self.b_port
        return self.a_switch, self.a_port


@dataclass
class Terminal:
    mac: str
    name: Optional[str]
    switch: int
    port: int


@dataclass
class MacEntry:
    mac: str
    port: int                       # 该交换机上学习到的本地入端口
    kind: str                      # "terminal" | "switch_link"
    peer_switch: Optional[int] = None
    link_id: Optional[str] = None
    terminal_mac: Optional[str] = None
    learned_frame: int = 0
    hit_count: int = 0

    def descriptor(self) -> dict[str, Any]:
        return {
            "mac": self.mac,
            "port": self.port,
            "kind": self.kind,
            "peer_switch": self.peer_switch,
            "link_id": self.link_id,
            "terminal_mac": self.terminal_mac,
            "learned_frame": self.learned_frame,
            "hit_count": self.hit_count,
        }


@dataclass
class _Adj:
    peer: int
    local_port: int
    peer_port: int
    link_id: str
    cost: int


@dataclass
class FrameTask:
    switch: int
    ingress_port: int
    depth: int = 0


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------


class DrillEngine:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.topology_name: Optional[str] = None
        self.root: int = 0
        self.switch_names: dict[int, str] = {}
        self.links: dict[str, Link] = {}
        self.terminals: dict[str, Terminal] = {}
        # mac_tables[switch_id][mac] = MacEntry
        self.mac_tables: dict[int, dict[str, MacEntry]] = {}
        self.frame_seq: int = 0
        # 树计算结果
        self.dist: dict[int, int] = {}
        self.parent: dict[int, int] = {}          # 交换机 -> 上游（父）交换机
        self.root_port: dict[int, int] = {}       # 交换机 -> 朝根的本地端口
        self.parent_link: dict[int, str] = {}     # 交换机 -> 选中的上联链路
        self.tree_link_ids: set[str] = set()
        self.tree_ports: dict[int, set[int]] = {}
        self.blocked_ports: dict[int, set[int]] = {}
        self.children: dict[int, list[int]] = {}
        self._loaded: bool = False

    # ------------------------------------------------------------------
    # 拓扑装载与校验
    # ------------------------------------------------------------------

    def load_topology(self, spec: TopologyIn) -> dict[str, Any]:
        with self.lock:
            self._reset_state()
            self.topology_name = spec.name
            self.root = spec.root

            switch_ids: set[int] = {sw.id for sw in spec.switches}
            names = {sw.id: (sw.name or f"SW{sw.id}") for sw in spec.switches}

            links: dict[str, Link] = {}
            for li in spec.links:
                if li.id in links:
                    raise DrillError(f"链路 id 重复：{li.id}", status=422, code="duplicate_link")
                if li.a.switch == li.b.switch:
                    raise DrillError(
                        f"链路 {li.id} 的两端不能在同一台交换机上（自环不支持）",
                        status=422, code="invalid_link",
                    )
                links[li.id] = Link(
                    id=li.id,
                    a_switch=li.a.switch, a_port=li.a.port,
                    b_switch=li.b.switch, b_port=li.b.port,
                    cost=li.cost, up=True,
                )
                switch_ids.add(li.a.switch)
                switch_ids.add(li.b.switch)
                names.setdefault(li.a.switch, f"SW{li.a.switch}")
                names.setdefault(li.b.switch, f"SW{li.b.switch}")

            terminals: dict[str, Terminal] = {}
            for ti in spec.terminals:
                mac = normalize_mac(ti.mac)
                if mac in terminals:
                    raise DrillError(f"终端 MAC 重复：{mac}", status=422, code="duplicate_mac")
                terminals[mac] = Terminal(mac=mac, name=ti.name, switch=ti.switch, port=ti.port)
                switch_ids.add(ti.switch)
                names.setdefault(ti.switch, f"SW{ti.switch}")

            if self.root not in switch_ids:
                raise DrillError(
                    f"根桥编号 {self.root} 不在交换机清单中",
                    status=422, code="root_not_found",
                    details={"root": self.root, "switches": sorted(switch_ids)},
                )

            # 端口占用唯一性：一个 (交换机, 端口) 只能属于一条链路端点或一个终端接入口
            owners: dict[tuple[int, int], str] = {}
            for lid, lk in links.items():
                for sid, p in ((lk.a_switch, lk.a_port), (lk.b_switch, lk.b_port)):
                    key = (sid, p)
                    if key in owners:
                        raise DrillError(
                            f"端口 SW{sid}:{p} 被重复占用：{owners[key]} 与链路 {lid}",
                            status=422, code="port_conflict",
                        )
                    owners[key] = f"link:{lid}"
            for mac, t in terminals.items():
                key = (t.switch, t.port)
                if key in owners:
                    raise DrillError(
                        f"终端 {mac} 的接入口 SW{t.switch}:{t.port} 与 {owners[key]} 冲突",
                        status=422, code="port_conflict",
                    )
                owners[key] = f"terminal:{mac}"

            for mac, t in terminals.items():
                if t.switch not in switch_ids:
                    raise DrillError(
                        f"终端 {mac} 接入的交换机 {t.switch} 不存在",
                        status=422, code="terminal_switch_missing",
                    )

            # 初始拓扑要求全连通（根桥可达所有交换机）。
            # 在提交状态前用候选链路校验，失败时引擎仍保留上一份可用拓扑。
            reachable = _reachable(self.root, links, set())
            missing = sorted(switch_ids - reachable)
            if missing:
                raise DrillError(
                    f"初始拓扑中交换机 {missing} 无法从根桥 {self.root} 到达，请检查链路",
                    status=422, code="topology_disconnected",
                    details={"unreachable": missing},
                )

            self.switch_names = names
            self.links = links
            self.terminals = terminals
            self.mac_tables = {sid: {} for sid in switch_ids}

            self._recompute_tree()
            self._loaded = True
            return self.topology_view()

    def load_seed(self) -> dict[str, Any]:
        from .seed import build_seed_topology

        return self.load_topology(build_seed_topology())

    def reset_learning(self) -> None:
        with self.lock:
            self.mac_tables = {sid: {} for sid in self.switch_names}
            self.frame_seq = 0

    def _reset_state(self) -> None:
        self.topology_name = None
        self.root = 0
        self.switch_names = {}
        self.links = {}
        self.terminals = {}
        self.mac_tables = {}
        self.frame_seq = 0
        self.dist = {}
        self.parent = {}
        self.root_port = {}
        self.parent_link = {}
        self.tree_link_ids = set()
        self.tree_ports = {}
        self.blocked_ports = {}
        self.children = {}
        self._loaded = False

    # ------------------------------------------------------------------
    # 图与树
    # ------------------------------------------------------------------

    def _adjacency(self, *, only_up: bool = True) -> dict[int, list[_Adj]]:
        adj: dict[int, list[_Adj]] = {sid: [] for sid in self.switch_names}
        for lid, lk in self.links.items():
            if only_up and not lk.up:
                continue
            adj[lk.a_switch].append(_Adj(
                peer=lk.b_switch, local_port=lk.a_port,
                peer_port=lk.b_port, link_id=lid, cost=lk.cost,
            ))
            adj[lk.b_switch].append(_Adj(
                peer=lk.a_switch, local_port=lk.b_port,
                peer_port=lk.a_port, link_id=lid, cost=lk.cost,
            ))
        return adj

    def _reachable_switches(self, *, ignore_link_id: Optional[str] = None,
                            extra_down: Optional[str] = None) -> set[int]:
        """从根桥 BFS；ignore_link_id 用于试断一条链路，extra_down 同理（显式）。"""
        down = {lid for lid, lk in self.links.items() if not lk.up}
        if ignore_link_id:
            down.add(ignore_link_id)
        if extra_down:
            down.add(extra_down)
        return _reachable(self.root, self.links, down)

    def _recompute_tree(self) -> None:
        """Dijkstra 求最低总代价；父端口选择严格按 (总代价, 上游交换机编号, 本地端口号)。"""
        adj = self._adjacency(only_up=True)
        sids = list(self.switch_names)
        inf = 10**18
        dist = {s: inf for s in sids}
        dist[self.root] = 0
        heap: list[tuple[int, int]] = [(0, self.root)]
        while heap:
            d, u = heapq.heappop(heap)
            if d != dist[u]:
                continue
            for e in adj[u]:
                nd = d + e.cost
                if nd < dist[e.peer]:
                    dist[e.peer] = nd
                    heapq.heappush(heap, (nd, e.peer))

        parent: dict[int, int] = {}
        root_port: dict[int, int] = {}
        parent_link: dict[int, str] = {}
        for s in sids:
            if s == self.root:
                continue
            if dist[s] == inf:
                raise DrillError(
                    f"交换机 SW{s} 无法从根桥到达，无法选树",
                    status=409, code="tree_unreachable",
                )
            # 所有能以最短总代价到达 s 的候选端口；tie-break：
            # 1) 上游（对端）交换机编号小；2) 本地端口号小
            candidates = [
                e for e in adj[s]
                if dist[e.peer] + e.cost == dist[s]
            ]
            if not candidates:
                raise DrillError(f"SW{s} 找不到满足最短代价的上联端口",
                                 status=500, code="tree_internal")
            best = min(candidates, key=lambda e: (e.peer, e.local_port))
            parent[s] = best.peer
            root_port[s] = best.local_port
            parent_link[s] = best.link_id

        tree_link_ids = set(parent_link.values())
        tree_ports: dict[int, set[int]] = {s: set() for s in sids}
        for lid in tree_link_ids:
            lk = self.links[lid]
            tree_ports[lk.a_switch].add(lk.a_port)
            tree_ports[lk.b_switch].add(lk.b_port)

        blocked_ports: dict[int, set[int]] = {s: set() for s in sids}
        for lid, lk in self.links.items():
            if not lk.up:
                continue
            if lid not in tree_link_ids:
                blocked_ports[lk.a_switch].add(lk.a_port)
                blocked_ports[lk.b_switch].add(lk.b_port)

        children: dict[int, list[int]] = {s: [] for s in sids}
        for s, p in parent.items():
            children[p].append(s)
        for p in children:
            children[p].sort()

        self.dist = dist
        self.parent = parent
        self.root_port = root_port
        self.parent_link = parent_link
        self.tree_link_ids = tree_link_ids
        self.tree_ports = tree_ports
        self.blocked_ports = blocked_ports
        self.children = children

    def tree_path_switches(self, src: int, dst: int) -> list[int]:
        """返回根树上 src -> dst 的交换机序列（含两端）。"""
        def ancestors(x: int) -> list[int]:
            chain = [x]
            while x in self.parent:
                x = self.parent[x]
                chain.append(x)
            return chain

        cs = ancestors(src)          # [src, ..., root]
        cd = ancestors(dst)
        cd_set = set(cd)
        lca = next(x for x in cs if x in cd_set)
        i = cs.index(lca)
        j = cd.index(lca)
        return cs[:i + 1] + list(reversed(cd[:j]))

    def _port_between(self, s: int, nxt: int) -> tuple[int, str]:
        """树中相邻交换机 s -> nxt，返回 **s 侧**本地端口与链路 id。"""
        if self.parent.get(s) == nxt:
            lid = self.parent_link[s]
        elif self.parent.get(nxt) == s:
            lid = self.parent_link[nxt]
        else:
            raise DrillError(f"树中 SW{s} 与 SW{nxt} 不相邻", status=500, code="tree_path_error")
        # 注意：无论 s 是父端还是子端，都要取链路上属于 s 的那个端点端口，
        # 不能直接用 root_port[nxt]（那是对端的端口）。
        return self.links[lid].endpoint_port(s), lid

    def canonical_egress(self, switch_id: int, mac: str) -> dict[str, Any]:
        """当前树下，交换机 switch_id 发往 MAC 终端的规范出端口。

        这是判断“已学条目下一跳是否改变”的基准：学习端口若等于规范出端口，
        说明下一跳未变，条目可继续命中；否则必须重新学习。
        """
        term = self.terminals[mac]
        home = term.switch
        if switch_id == home:
            return {
                "port": term.port, "kind": "terminal",
                "terminal_mac": mac, "peer_switch": None, "link_id": None,
            }
        path = self.tree_path_switches(switch_id, home)
        nxt = path[1]
        port, lid = self._port_between(switch_id, nxt)
        lk = self.links[lid]
        peer, peer_port = lk.peer(switch_id)
        return {
            "port": port, "kind": "switch_link",
            "terminal_mac": None, "peer_switch": peer,
            "link_id": lid, "peer_port": peer_port,
        }

    # ------------------------------------------------------------------
    # 链路断开 / 恢复 + MAC 表调和
    # ------------------------------------------------------------------

    def disconnect_link(self, link_id: str) -> dict[str, Any]:
        with self.lock:
            lk = self.links.get(link_id)
            if lk is None:
                raise DrillError(f"链路 {link_id} 不存在", status=404, code="link_not_found")
            if not lk.up:
                return {
                    "action": "disconnect", "link_id": link_id, "changed": False,
                    "link": self.link_view(lk), "tree": self.tree_view(),
                    "reconciliation": {"kept": [], "removed": [], "note": "链路本就处于断开状态"},
                }
            # 安全校验：试断后根桥是否仍可达所有交换机
            reachable = self._reachable_switches(ignore_link_id=link_id)
            affected = sorted(set(self.switch_names) - reachable)
            if affected:
                # 不做任何修改，直接退回（沿用原状态）
                raise LinkWouldDisconnect(link_id, affected)

            lk.up = False
            self._recompute_tree()
            recon = self._reconcile_mac_tables()
            return {
                "action": "disconnect", "link_id": link_id, "changed": True,
                "link": self.link_view(lk), "tree": self.tree_view(),
                "reconciliation": recon, "mac_table": self.mac_table_view(),
            }

    def restore_link(self, link_id: str) -> dict[str, Any]:
        with self.lock:
            lk = self.links.get(link_id)
            if lk is None:
                raise DrillError(f"链路 {link_id} 不存在", status=404, code="link_not_found")
            if lk.up:
                return {
                    "action": "restore", "link_id": link_id, "changed": False,
                    "link": self.link_view(lk), "tree": self.tree_view(),
                    "reconciliation": {"kept": [], "removed": [], "note": "链路本就处于连通状态"},
                }
            lk.up = True
            self._recompute_tree()
            recon = self._reconcile_mac_tables()
            return {
                "action": "restore", "link_id": link_id, "changed": True,
                "link": self.link_view(lk), "tree": self.tree_view(),
                "reconciliation": recon, "mac_table": self.mac_table_view(),
            }

    def _reconcile_mac_tables(self) -> dict[str, Any]:
        """树变化后，逐条核对已学 MAC 条目对应的规范下一跳。"""
        kept: list[dict[str, Any]] = []
        removed: list[dict[str, Any]] = []
        for sid, table in self.mac_tables.items():
            for mac, entry in list(table.items()):
                if mac not in self.terminals:
                    # 理论上不会出现（所有帧都来自登记终端）；保守清除
                    removed.append({
                        "switch": sid, "mac": mac, "old_port": entry.port,
                        "reason": "unknown_terminal",
                    })
                    del table[mac]
                    continue
                expect = self.canonical_egress(sid, mac)
                if entry.port == expect["port"]:
                    kept.append({
                        "switch": sid, "mac": mac, "port": entry.port,
                        "next_hop": self._next_hop_desc(expect),
                    })
                else:
                    removed.append({
                        "switch": sid, "mac": mac,
                        "old_port": entry.port,
                        "old_next_hop": self._entry_next_hop(entry),
                        "expected_port": expect["port"],
                        "new_next_hop": self._next_hop_desc(expect),
                        "reason": "next_hop_changed",
                    })
                    del table[mac]
        return {"kept": kept, "removed": removed,
                "kept_count": len(kept), "removed_count": len(removed)}

    @staticmethod
    def _next_hop_desc(eg: dict[str, Any]) -> dict[str, Any]:
        if eg["kind"] == "terminal":
            return {"type": "terminal", "port": eg["port"], "mac": eg["terminal_mac"]}
        return {"type": "switch", "port": eg["port"],
                "peer_switch": eg["peer_switch"], "link_id": eg["link_id"]}

    @staticmethod
    def _entry_next_hop(e: MacEntry) -> dict[str, Any]:
        if e.kind == "terminal":
            return {"type": "terminal", "port": e.port, "mac": e.terminal_mac}
        return {"type": "switch", "port": e.port,
                "peer_switch": e.peer_switch, "link_id": e.link_id}

    # ------------------------------------------------------------------
    # 端口描述
    # ------------------------------------------------------------------

    def describe_port(self, switch_id: int, port: int) -> dict[str, Any]:
        for mac, t in self.terminals.items():
            if t.switch == switch_id and t.port == port:
                return {"kind": "terminal", "switch": switch_id, "port": port,
                        "terminal_mac": mac, "terminal_name": t.name}
        for lid, lk in self.links.items():
            if not lk.up:
                continue
            if lk.a_switch == switch_id and lk.a_port == port:
                peer, peer_port = lk.peer(switch_id)
                return {"kind": "switch_link", "switch": switch_id, "port": port,
                        "link_id": lid, "peer_switch": peer, "peer_port": peer_port}
            if lk.b_switch == switch_id and lk.b_port == port:
                peer, peer_port = lk.peer(switch_id)
                return {"kind": "switch_link", "switch": switch_id, "port": port,
                        "link_id": lid, "peer_switch": peer, "peer_port": peer_port}
        return {"kind": "unknown", "switch": switch_id, "port": port}

    def _forwarding_ports(self, switch_id: int) -> list[int]:
        """当前树中该交换机参与转发的全部本地端口：树链路端口 + 终端接入口。

        注意：状态为 up 但未被选入树的链路端口属于阻塞端口，不参与转发/泛洪。
        """
        ports = set(self.tree_ports.get(switch_id, set()))
        for t in self.terminals.values():
            if t.switch == switch_id:
                ports.add(t.port)
        return sorted(ports)

    def _egress_record(self, switch_id: int, port: int, method: str) -> dict[str, Any]:
        desc = self.describe_port(switch_id, port)
        rec: dict[str, Any] = {"port": port, "method": method, "kind": desc["kind"]}
        if desc["kind"] == "switch_link":
            rec.update({"link_id": desc["link_id"],
                        "peer_switch": desc["peer_switch"],
                        "peer_port": desc["peer_port"]})
        elif desc["kind"] == "terminal":
            rec.update({"terminal_mac": desc["terminal_mac"],
                        "terminal_name": desc.get("terminal_name")})
        return rec

    # ------------------------------------------------------------------
    # 试帧模拟
    # ------------------------------------------------------------------

    def send_frame(self, src_mac_raw: str, dst_mac_raw: str,
                   note: Optional[str] = None) -> dict[str, Any]:
        with self.lock:
            if not self._loaded:
                raise DrillError("尚未装载拓扑，请先加载种子拓扑或提交拓扑",
                                 status=409, code="topology_not_loaded")
            src_mac = normalize_mac(src_mac_raw)
            dst_mac = normalize_mac(dst_mac_raw)
            if src_mac == dst_mac:
                raise DrillError("源 MAC 与目的 MAC 不能相同", status=422, code="same_mac")
            src_t = self.terminals.get(src_mac)
            dst_t = self.terminals.get(dst_mac)
            if src_t is None:
                raise DrillError(f"源终端 MAC {src_mac} 未在拓扑中登记",
                                 status=404, code="unknown_mac", details={"mac": src_mac})
            if dst_t is None:
                raise DrillError(f"目的终端 MAC {dst_mac} 未在拓扑中登记",
                                 status=404, code="unknown_mac", details={"mac": dst_mac})

            self.frame_seq += 1
            frame_id = f"F{self.frame_seq:04d}-{uuid.uuid4().hex[:8]}"

            hops: list[dict[str, Any]] = []
            flood_ports: list[dict[str, Any]] = []
            learn_events: list[dict[str, Any]] = []
            delivered = False
            receive_port: Optional[dict[str, Any]] = None

            queue: deque[FrameTask] = deque([
                FrameTask(switch=src_t.switch, ingress_port=src_t.port, depth=0)
            ])
            processed: set[int] = set()

            while queue:
                task = queue.popleft()
                s = task.switch
                if s in processed:
                    # 树无环，正常不会重复；兜底防止任何意外环路
                    continue
                processed.add(s)
                table = self.mac_tables.setdefault(s, {})
                ingress = self.describe_port(s, task.ingress_port)

                # ---- 逐跳学习源 MAC ----
                old = table.get(src_mac)
                if old is None:
                    entry = MacEntry(
                        mac=src_mac, port=task.ingress_port,
                        kind=ingress["kind"],
                        peer_switch=ingress.get("peer_switch"),
                        link_id=ingress.get("link_id"),
                        terminal_mac=ingress.get("terminal_mac"),
                        learned_frame=self.frame_seq,
                    )
                    table[src_mac] = entry
                    learn_action = "learned"
                    previous_port = None
                elif old.port == task.ingress_port:
                    old.learned_frame = self.frame_seq
                    learn_action = "refreshed"
                    previous_port = old.port
                else:
                    previous_port = old.port
                    old.port = task.ingress_port
                    old.kind = ingress["kind"]
                    old.peer_switch = ingress.get("peer_switch")
                    old.link_id = ingress.get("link_id")
                    old.terminal_mac = ingress.get("terminal_mac")
                    old.learned_frame = self.frame_seq
                    learn_action = "updated"
                learn_events.append({
                    "switch": s, "mac": src_mac, "port": task.ingress_port,
                    "action": learn_action, "previous_port": previous_port,
                })

                # ---- 目的 MAC 查表 ----
                dst_entry = table.get(dst_mac)
                lookup_found = dst_entry is not None
                lookup = {
                    "mac": dst_mac,
                    "found": lookup_found,
                    "port": dst_entry.port if dst_entry else None,
                    "next_hop": self._entry_next_hop(dst_entry) if dst_entry else None,
                }

                hop: dict[str, Any] = {
                    "seq": len(hops) + 1,
                    "depth": task.depth,
                    "switch": s,
                    "switch_name": self.switch_names.get(s, f"SW{s}"),
                    "ingress": ingress,
                    "learning": {
                        "mac": src_mac,
                        "port": task.ingress_port,
                        "action": learn_action,
                        "previous_port": previous_port,
                    },
                    "destination_lookup": lookup,
                    "decision": None,
                    "egress": [],
                }

                # 已学条目且端口仍在当前转发集合内 -> 单播命中
                can_unicast = (
                    dst_entry is not None
                    and dst_entry.port in self._forwarding_ports(s)
                )

                if can_unicast:
                    assert dst_entry is not None
                    dst_entry.hit_count += 1
                    port = dst_entry.port
                    rec = self._egress_record(s, port, method="unicast")
                    hop["decision"] = "unicast"
                    hop["egress"] = [rec]
                    if rec["kind"] == "terminal":
                        if rec.get("terminal_mac") == dst_mac:
                            delivered = True
                            receive_port = {
                                "switch": s,
                                "switch_name": self.switch_names.get(s, f"SW{s}"),
                                "port": port,
                                "terminal_mac": dst_mac,
                                "terminal_name": dst_t.name,
                            }
                    else:
                        queue.append(FrameTask(
                            switch=rec["peer_switch"],
                            ingress_port=rec["peer_port"],
                            depth=task.depth + 1,
                        ))
                else:
                    # 未知目的（或条目失效）-> 沿树泛洪：除入端口外的所有转发端口
                    hop["decision"] = "flood"
                    for port in self._forwarding_ports(s):
                        if port == task.ingress_port:
                            continue
                        rec = self._egress_record(s, port, method="flood")
                        hop["egress"].append(rec)
                        flood_ports.append({
                            "switch": s,
                            "switch_name": self.switch_names.get(s, f"SW{s}"),
                            **rec,
                            "hop_seq": hop["seq"],
                        })
                        if rec["kind"] == "terminal":
                            if rec.get("terminal_mac") == dst_mac:
                                delivered = True
                                receive_port = {
                                    "switch": s,
                                    "switch_name": self.switch_names.get(s, f"SW{s}"),
                                    "port": port,
                                    "terminal_mac": dst_mac,
                                    "terminal_name": dst_t.name,
                                }
                        else:
                            queue.append(FrameTask(
                                switch=rec["peer_switch"],
                                ingress_port=rec["peer_port"],
                                depth=task.depth + 1,
                            ))

                hops.append(hop)

            delivery_path = self._delivery_path(src_t, dst_t)

            return {
                "frame_id": frame_id,
                "frame_seq": self.frame_seq,
                "note": note,
                "src_mac": src_mac,
                "dst_mac": dst_mac,
                "src_terminal": self.terminal_view(src_mac),
                "dst_terminal": self.terminal_view(dst_mac),
                "delivered": delivered,
                "receive_port": receive_port,
                "delivery_path": delivery_path,
                "hops": hops,
                "flood_ports": flood_ports,
                "summary": {
                    "hops_processed": len(hops),
                    "unicast_hops": [h["seq"] for h in hops if h["decision"] == "unicast"],
                    "flood_hops": [h["seq"] for h in hops if h["decision"] == "flood"],
                    "flood_port_count": len(flood_ports),
                    "learn_events": learn_events,
                },
                "mac_tables": self.mac_table_view(),
                "tree_epoch": {
                    "root": self.root,
                    "tree_link_ids": sorted(self.tree_link_ids),
                    "links_down": sorted(lid for lid, lk in self.links.items() if not lk.up),
                },
            }

    def _delivery_path(self, src_t: Terminal, dst_t: Terminal) -> dict[str, Any]:
        """规范的终端到终端树路径（用于快速阅读“这一帧沿哪些跳到达”）。"""
        sw_path = self.tree_path_switches(src_t.switch, dst_t.switch)
        path_hops: list[dict[str, Any]] = []
        # 源终端 -> 源交换机接入端口
        cur_s = src_t.switch
        ingress_port = src_t.port
        path_hops.append({
            "switch": cur_s, "switch_name": self.switch_names.get(cur_s, f"SW{cur_s}"),
            "ingress_port": ingress_port,
            "egress_port": None, "egress_kind": "terminal",
            "link_id": None, "next_switch": None,
        })
        for nxt in sw_path[1:]:
            port, lid = self._port_between(cur_s, nxt)
            lk = self.links[lid]
            path_hops[-1]["egress_port"] = port
            path_hops[-1]["egress_kind"] = "switch_link"
            path_hops[-1]["link_id"] = lid
            path_hops[-1]["next_switch"] = nxt
            peer, peer_port = lk.peer(cur_s)
            path_hops.append({
                "switch": nxt, "switch_name": self.switch_names.get(nxt, f"SW{nxt}"),
                "ingress_port": peer_port,
                "egress_port": None, "egress_kind": "terminal",
                "link_id": None, "next_switch": None,
            })
            cur_s = nxt
        # 目的交换机 -> 目的终端接入口
        path_hops[-1]["egress_port"] = dst_t.port
        path_hops[-1]["egress_kind"] = "terminal"
        path_hops[-1]["terminal_mac"] = dst_t.mac
        return {
            "switch_path": sw_path,
            "hops": path_hops,
        }

    # ------------------------------------------------------------------
    # 视图序列化
    # ------------------------------------------------------------------

    def terminal_view(self, mac: str) -> dict[str, Any]:
        t = self.terminals[mac]
        return {"mac": t.mac, "name": t.name, "switch": t.switch,
                "switch_name": self.switch_names.get(t.switch, f"SW{t.switch}"),
                "port": t.port}

    def link_view(self, lk: Link) -> dict[str, Any]:
        return {
            "id": lk.id,
            "cost": lk.cost,
            "up": lk.up,
            "tree": lk.id in self.tree_link_ids,
            "a": {"switch": lk.a_switch, "switch_name": self.switch_names.get(lk.a_switch),
                  "port": lk.a_port},
            "b": {"switch": lk.b_switch, "switch_name": self.switch_names.get(lk.b_switch),
                  "port": lk.b_port},
        }

    def tree_view(self) -> dict[str, Any]:
        edges = []
        for lid in sorted(self.tree_link_ids):
            lk = self.links[lid]
            edges.append({
                "link_id": lid, "cost": lk.cost,
                "a": {"switch": lk.a_switch, "port": lk.a_port},
                "b": {"switch": lk.b_switch, "port": lk.b_port},
            })
        per_switch = {}
        for sid in sorted(self.switch_names):
            per_switch[str(sid)] = {
                "id": sid,
                "name": self.switch_names.get(sid, f"SW{sid}"),
                "root_cost": self.dist.get(sid),
                "root_port": self.root_port.get(sid),
                "root_via": self.parent.get(sid),
                "parent_link": self.parent_link.get(sid),
                "tree_ports": sorted(self.tree_ports.get(sid, set())),
                "blocked_ports": sorted(self.blocked_ports.get(sid, set())),
                "children": sorted(self.children.get(sid, [])),
            }
        return {
            "root": self.root,
            "rule": "min(total_cost_to_root); tie -> (upstream_switch_id asc, local_port asc)",
            "edge_count": len(edges),
            "edges": edges,
            "switches": per_switch,
        }

    def topology_view(self) -> dict[str, Any]:
        return {
            "name": self.topology_name,
            "root": self.root,
            "loaded": self._loaded,
            "switches": [
                {"id": sid, "name": self.switch_names.get(sid, f"SW{sid}")}
                for sid in sorted(self.switch_names)
            ],
            "links": [self.link_view(lk) for _, lk in sorted(self.links.items())],
            "terminals": [self.terminal_view(m) for m in sorted(self.terminals)],
            "tree": self.tree_view(),
        }

    def mac_table_view(self) -> dict[str, Any]:
        return {
            "frame_seq": self.frame_seq,
            "tables": {
                str(sid): [e.descriptor() for e in sorted(
                    table.values(), key=lambda e: (e.port, e.mac))]
                for sid, table in sorted(self.mac_tables.items())
            },
        }
