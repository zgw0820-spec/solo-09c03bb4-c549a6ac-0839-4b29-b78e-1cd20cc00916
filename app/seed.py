"""内置“厂区换线演练”种子拓扑。

场景设定（与 scripts/demo_cutover.sh 的脚本一一对应）：

- 根桥：SW1（厂级核心机柜）。
- 一产线接入 SW4 原先经旧线 L-OLD-LINE（SW2:p2 <-> SW4:p1，代价 1）上联；
  新线 L-NEW-LINE（SW3:p2 <-> SW4:p2，代价 3）已敷设但因总代价较高，
  初态被生成树阻塞（不转发）。
- 二产线接入 SW5 经 SW6 走 SW2 方向（L-AGG-B6 + L-B6-SW5），
  另有高代价冗余 L-SW3-SW5（代价 5）阻塞。
- 仓储接入 SW7 只有唯一上联 L-WH-UPLINK（SW5:p3 <-> SW7:p1）；
  尝试断开它会让 SW7 失联，API 必须退回、沿用原状态。

关键验证链路：终端 T-LINE1-A（02:00:00:01:00:01，SW4:p10）
              与 T-LINE2-A（02:00:00:02:00:01，SW5:p10）互发试帧。

初态树路径 A -> B：SW4 - SW2 - SW6 - SW5（旧线）。
切断 L-OLD-LINE 后新树路径：SW4 - SW3 - SW1 - SW2 - SW6 - SW5（新线 + 根桥绕行）。
"""
from __future__ import annotations

from .schemas import LinkIn, PortRefIn, SwitchIn, TerminalIn, TopologyIn


def build_seed_topology() -> TopologyIn:
    return TopologyIn(
        name="厂区换线演练-种子拓扑",
        root=1,
        switches=[
            SwitchIn(id=1, name="ROOT-SW1-厂核心根桥"),
            SwitchIn(id=2, name="LINE1-AGG-SW2-一产线汇聚"),
            SwitchIn(id=3, name="LINE2-AGG-SW3-二产线汇聚"),
            SwitchIn(id=4, name="LINE1-ACC-SW4-一产线接入"),
            SwitchIn(id=5, name="LINE2-ACC-SW5-二产线接入"),
            SwitchIn(id=6, name="BACKUP-AGG-SW6-备用汇聚"),
            SwitchIn(id=7, name="WH-ACC-SW7-仓储接入"),
        ],
        links=[
            LinkIn(id="L-ROOT-A", cost=2,
                   a=PortRefIn(switch=1, port=1), b=PortRefIn(switch=2, port=1)),
            LinkIn(id="L-ROOT-B", cost=2,
                   a=PortRefIn(switch=1, port=2), b=PortRefIn(switch=3, port=1)),
            # —— 换线主角：旧线（主用，切线对象）与新线（备用，初态阻塞）——
            LinkIn(id="L-OLD-LINE", cost=1,
                   a=PortRefIn(switch=2, port=2), b=PortRefIn(switch=4, port=1)),
            LinkIn(id="L-NEW-LINE", cost=3,
                   a=PortRefIn(switch=3, port=2), b=PortRefIn(switch=4, port=2)),
            # —— 二产线方向链路 ——
            LinkIn(id="L-AGG-B6", cost=1,
                   a=PortRefIn(switch=2, port=3), b=PortRefIn(switch=6, port=1)),
            LinkIn(id="L-B6-SW5", cost=1,
                   a=PortRefIn(switch=6, port=2), b=PortRefIn(switch=5, port=1)),
            LinkIn(id="L-SW3-SW5", cost=5,
                   a=PortRefIn(switch=3, port=3), b=PortRefIn(switch=5, port=2)),
            # —— 仓储唯一上联（切断即失联，用于安全退回演示）——
            LinkIn(id="L-WH-UPLINK", cost=1,
                   a=PortRefIn(switch=5, port=3), b=PortRefIn(switch=7, port=1)),
        ],
        terminals=[
            TerminalIn(mac="02:00:00:01:00:01", name="T-LINE1-A-一产线工位A",
                       switch=4, port=10),
            TerminalIn(mac="02:00:00:01:00:02", name="T-LINE1-B-一产线工位B",
                       switch=4, port=11),
            TerminalIn(mac="02:00:00:02:00:01", name="T-LINE2-A-二产线工位A",
                       switch=5, port=10),
            TerminalIn(mac="02:00:00:02:00:02", name="T-WH-A-仓储终端",
                       switch=7, port=10),
            TerminalIn(mac="02:00:00:00:00:04", name="T-DUTY-值班机",
                       switch=2, port=10),
        ],
    )


# 换线脚本常用的 MAC 常量
MAC_LINE1_A = "02:00:00:01:00:01"
MAC_LINE1_B = "02:00:00:01:00:02"
MAC_LINE2_A = "02:00:00:02:00:01"
MAC_WH_A = "02:00:00:02:00:02"
MAC_DUTY = "02:00:00:00:00:04"

LINK_OLD = "L-OLD-LINE"
LINK_NEW = "L-NEW-LINE"
LINK_WH = "L-WH-UPLINK"
