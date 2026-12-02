#!/usr/bin/env bash
# =============================================================================
# 厂区换线 · 二层转发演练 —— 可直接试跑的 API 请求脚本
#
# 用法：
#   1) 启动服务：docker compose up --build        （或：uvicorn app.main:app --port 8000）
#   2) 另开终端：bash scripts/demo_cutover.sh
#   也可指定地址：BASE=http://127.0.0.1:8000 bash scripts/demo_cutover.sh
#
# 脚本按值班员换线核对顺序执行：
#   装载种子 -> 看初始树 -> 冷帧泛洪 -> 双向学习 -> 热帧命中
#   -> 尝试切断仓储唯一上联（预期 409 退回）-> 切断旧线 L-OLD-LINE
#   -> 切线后首帧（必须送达，新线端口泛洪、未变条目命中）
#   -> 切线后第二帧（新树纯单播）-> 恢复旧线 -> 查看 MAC 表
# 自动化断言见 scripts/self_test.py。
# =============================================================================
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
MAC_A="02:00:00:01:00:01"   # T-LINE1-A @ SW4:p10（一产线工位 A）
MAC_C="02:00:00:01:00:02"   # T-LINE1-B @ SW4:p11（同交换机另一工位）
MAC_B="02:00:00:02:00:01"   # T-LINE2-A @ SW5:p10（二产线工位 A）
MAC_WH="02:00:00:02:00:02"  # T-WH-A    @ SW7:p10（仓储）

LINE_OLD="L-OLD-LINE"       # 旧线 SW2:p2 <-> SW4:p1（切线对象）
LINE_NEW="L-NEW-LINE"       # 新线 SW3:p2 <-> SW4:p2（备用，初态阻塞）
LINE_WH="L-WH-UPLINK"       # 仓储唯一上联 SW5:p3 <-> SW7:p1（切断会失联）

section() { printf '\n\033[1;36m==================== %s ====================\033[0m\n' "$*"; }

# call <METHOD> <PATH> [JSON_BODY]
call() {
  local method="$1" path="$2" body="${3:-}"
  local tmp code
  tmp="$(mktemp)"
  printf '\n\033[1;33m$ %s %s\033[0m\n' "$method" "$path"
  if [ -n "$body" ]; then
    code="$(curl -sS -o "$tmp" -w '%{http_code}' -X "$method" \
      -H 'Content-Type: application/json' --data "$body" "$BASE$path")"
  else
    code="$(curl -sS -o "$tmp" -w '%{http_code}' -X "$method" "$BASE$path")"
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 -m json.tool "$tmp" 2>/dev/null || cat "$tmp"
  else
    cat "$tmp"
  fi
  printf '\033[1;32m[HTTP %s]\033[0m\n' "$code"
  rm -f "$tmp"
}

frame() { call POST /api/frames "{\"src_mac\":\"$1\",\"dst_mac\":\"$2\",\"note\":\"$3\"}"; }

section "0. 健康检查"
call GET /health

section "1. 装载厂区换线种子拓扑（根桥 SW1，7 台交换机 / 8 条链路 / 5 个终端）"
call POST /api/topology/load-seed

section "2. 查看初始生成树：旧线 L-OLD-LINE 入树（SW4 根端口 p1 经 SW2）；新线 L-NEW-LINE 阻塞"
call GET /api/topology

section "3. 第一帧（冷启动）T-LINE1-A -> T-LINE2-A：目的未知，沿旧树泛洪，仍须送达 SW5:p10"
frame "$MAC_A" "$MAC_B" "baseline-cold-flood"

section "4. 反向试帧 T-LINE2-A -> T-LINE1-A：逐跳学到 B，沿旧树单播命中 SW4:p10"
frame "$MAC_B" "$MAC_A" "baseline-reverse-learn"

section "5. 再次正向 T-LINE1-A -> T-LINE2-A：双向条目齐备，全程单播命中"
frame "$MAC_A" "$MAC_B" "baseline-warm-unicast"

section "6. 安全退回演示：切断仓储唯一上联 $LINE_WH（SW7 会失联）-> 预期 HTTP 409，状态不变"
call POST "/api/links/$LINE_WH/disconnect"

section "7. 核对退回后 $LINE_WH 仍连通且仍在树中（沿用原状态）"
call GET /api/topology

section "8. 正式切线：断开旧线 $LINE_OLD（图仍连通，允许；树重算并调和 MAC 表）"
call POST "/api/links/$LINE_OLD/disconnect"

section "9. 切线后首帧 A -> B：必须送达 SW5:p10；SW4 上 B 的旧下一跳已变 -> 泛洪从新线 SW4:p2 出去；"
section "    SW2/SW6/SW5 上未变的 B 条目继续命中（单播）；A 在 SW3/SW1/SW2 上按新路径重新学习"
frame "$MAC_A" "$MAC_B" "cutover-first-frame-must-deliver"

section "10. 切线后第二帧 B -> A：新树路径 SW5-SW6-SW2-SW1-SW3-SW4，全程单播、无泛洪"
frame "$MAC_B" "$MAC_A" "cutover-second-frame-unicast"

section "11. 恢复旧线 $LINE_OLD：树回到原形态，MAC 表再次按新规范下一跳调和"
call POST "/api/links/$LINE_OLD/restore"

section "12. 查看各交换机 MAC 学习表（含 hit_count，可核对命中情况）"
call GET /api/mac-table

printf '\n\033[1;36m==================== 试跑结束 ====================\033[0m\n'
echo "自动化断言（含本脚本同款场景与 tie-break 单测）："
echo "  python3 scripts/self_test.py"
echo "或在容器内："
echo "  docker compose run --rm app python scripts/self_test.py"
