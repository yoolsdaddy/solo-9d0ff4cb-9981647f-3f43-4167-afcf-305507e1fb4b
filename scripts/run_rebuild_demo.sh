#!/usr/bin/env bash
# 注册表重建的真实 HTTP 实测编排（题目要求的两个自测场景）：
#
#   阶段 1（扫描卡住时取盘）：
#     起服务 -> 生成 3 份副本 -> 停服并损坏 registry.json（并留一个半成品 .tmp）
#     -> 带 REBUILD_SCAN_DELAY 重启，制造“扫描卡住”窗口
#     -> tests/e2e_rebuild.py 验证：列表/批量 503、单盘详情/区间/下载 200、
#        重建完成后清单恢复、编号接续、名额按完整清单计算
#
#   阶段 2（重建中断后再启动）：
#     再次损坏注册表 -> 重启 -> 扫描进行中直接杀进程（模拟重建中断）
#     -> 再启动：仍可先取单盘、整库操作 503、扫到一半的清单不会被当注册表
#     -> 完整重建后编号按完整清单接续
#
# 用法：bash scripts/run_rebuild_demo.sh
set -u

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="${WORKDIR:-/tmp/gpt-dr-rebuild}"
PY="${PYTHON:-python3}"
PORT=18090
BASE="http://127.0.0.1:$PORT"
COPIES=3
MAX_TOTAL=5
SCAN_DELAY=2

SITE="/tmp/pyhome"
if [ -d "/tmp/pyhome/.local/lib/python3.11/site-packages" ]; then
  SITE="/tmp/pyhome/.local/lib/python3.11/site-packages"
fi
if [ -d "$SITE" ]; then
  export PYTHONPATH="$SITE${PYTHONPATH:+:$PYTHONPATH}"
  export HOME="${HOME:-/tmp/pyhome}"
fi

mkdir -p "$WORK"
STORE="$WORK/store"
rm -rf "$STORE"
mkdir -p "$STORE"

start_server () {
  local name="$1"
  echo "== 启动 server[$name] =="
  (
    cd "$REPO_ROOT"
    export MASTER_RAW_PATH="$REPO_ROOT/data/sample-master.raw" \
           COPY_STORE_DIR="$STORE" \
           MAX_RANGE_BYTES=67108864 MAX_BATCH=16 MAX_TOTAL_COPIES="$MAX_TOTAL" \
           REBUILD_SCAN_DELAY="$SCAN_DELAY"
    exec "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" \
      >"$WORK/server-$name.log" 2>&1
  ) &
  SRV_PID=$!
}

stop_server () {
  [ -n "${SRV_PID:-}" ] && kill "$SRV_PID" 2>/dev/null || true
  sleep 1
  [ -n "${SRV_PID:-}" ] && kill -9 "$SRV_PID" 2>/dev/null || true
  SRV_PID=""
}

# 模拟进程崩溃/断电：SIGKILL 立即终止，不给优雅关停期间继续扫盘的机会
crash_server () {
  [ -n "${SRV_PID:-}" ] && kill -9 "$SRV_PID" 2>/dev/null || true
  SRV_PID=""
}
trap stop_server EXIT

wait_healthy () {
  local tries=80
  for _ in $(seq 1 "$tries"); do
    if "$PY" -c "import urllib.request; urllib.request.urlopen('$BASE/healthz', timeout=2)" 2>/dev/null; then
      return 0
    fi
    sleep 0.5
  done
  echo "ERROR: 服务未就绪，日志末尾："; tail -n 30 "$WORK"/server-*.log; return 1
}

wait_registry_state () {
  local want="$1"
  for _ in $(seq 1 60); do
    local state
    state=$("$PY" -c "
import json,urllib.request
print(json.load(urllib.request.urlopen('$BASE/healthz', timeout=2))['registry']['state'])
" 2>/dev/null) || true
    if [ "$state" = "$want" ]; then return 0; fi
    sleep 0.3
  done
  echo "ERROR: registry 未进入 $want"; return 1
}

corrupt_registry () {
  printf '{ broken json on purpose' > "$STORE/registry.json"
  # 模拟上次写入中断残留的半成品：绝不能被当成完整注册表
  printf '{"schema":"half-scan-fake","copies":[{"copy_no":1}]}' > "$STORE/registry.json.tmp"
}

# ---------------------------------------------------------------- 阶段 0：造副本
echo "== [0/3] 首次启动（空库）并生成 $COPIES 份副本 =="
start_server fresh
wait_healthy
"$PY" - <<PY
import json, urllib.request
req = urllib.request.Request("$BASE/api/v1/copies",
    data=json.dumps({"count": $COPIES}).encode(), headers={"Content-Type": "application/json"}, method="POST")
with urllib.request.urlopen(req, timeout=60) as r:
    body = json.load(r)
assert [c["copy_no"] for c in body["copies"]] == list(range(1, $COPIES + 1)), body
print("空库直接生成 OK：", [c["copy_no"] for c in body["copies"]])
PY
stop_server
[ -f "$STORE/registry.json" ] || { echo "ERROR: 注册表未生成"; exit 1; }

# ---------------------------------------------------------------- 阶段 1：卡住取盘
echo "== [1/3] 损坏注册表并带扫描延时重启（制造扫描卡住窗口） =="
corrupt_registry
start_server rebuild
wait_healthy
wait_registry_state rebuilding
echo "重建窗口已建立：$("$PY" -c "
import json,urllib.request
print(json.dumps(json.load(urllib.request.urlopen('$BASE/healthz',timeout=2))['registry'],ensure_ascii=False))")"
[ ! -e "$STORE/registry.json.tmp" ] && echo "半成品 registry.json.tmp 已被清理 ✓"

"$PY" "$REPO_ROOT/tests/e2e_rebuild.py" --base "$BASE" --copies "$COPIES" --max-total "$MAX_TOTAL"
RC1=$?
[ "$RC1" -ne 0 ] && { echo "阶段 1 实测失败"; exit "$RC1"; }

# ---------------------------------------------------------------- 阶段 2：中断重启
echo "== [2/3] 再次损坏注册表，扫描进行中杀进程（模拟重建中断） =="
stop_server
wait_registry_dead () {
  for _ in $(seq 1 40); do
    if ! "$PY" -c "import urllib.request; urllib.request.urlopen('$BASE/healthz', timeout=1)" 2>/dev/null; then
      return 0
    fi
    sleep 0.25
  done
  echo "ERROR: 旧服务未停止"; return 1
}
wait_registry_dead
corrupt_registry
start_server interrupted
wait_healthy
wait_registry_state rebuilding
# 每盘扫描前有 SCAN_DELAY 秒等待：状态刚进入 rebuilding 时第一块盘还没扫完，
# 用 SIGKILL 模拟断电/崩溃，确保中断发生在扫描途中、且无注册表落盘
crash_server
wait_registry_dead
# 损坏的 registry.json 仍在（它就是重建触发因），但必须仍是损坏内容、不能被完整清单替换；
# 重建成功前也不应写出任何 .tmp 半成品
"$PY" - <<PY
import json, sys
from pathlib import Path
p = Path("$STORE/registry.json")
try:
    json.loads(p.read_text(encoding="utf-8"))
    print("ERROR: 中断后 registry.json 竟可被解析为完整注册表"); sys.exit(1)
except json.JSONDecodeError:
    print("中断确认：registry.json 仍是损坏文本，完整清单未落盘 ✓")
if Path("$STORE/registry.json.tmp").exists():
    print("ERROR: 中断后残留半成品 registry.json.tmp"); sys.exit(1)
print("半份扫描清单仅存在于已退出进程的内存中 ✓")
PY

echo "== [3/3] 中断后再启动：先取单盘，完整重建后编号接续 =="
start_server restarted
wait_healthy
wait_registry_state rebuilding

"$PY" - <<PY
import json, urllib.request, urllib.error

def call(path, method="GET", body=None):
    req = urllib.request.Request("$BASE" + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)

code, body = call("/api/v1/copies")
assert code == 503 and body["detail"]["code"] == "REGISTRY_REBUILDING", (code, body)
print("重启后重建中：GET /copies -> 503 ✓", body["detail"]["rebuild_scanned"], "/", body["detail"]["rebuild_total"])

code, body = call("/api/v1/copies", "POST", {"count": 1})
assert code == 503 and body["detail"]["code"] == "REGISTRY_REBUILDING", (code, body)
print("重启后重建中：POST /copies -> 503 ✓")

# 上一轮可能扫过、也可能没扫过的盘：按需都能立即取
code, meta = call("/api/v1/copies/1")
assert code == 200, (code, meta)
print("重启后重建中：按需取副本 #1 -> 200 ✓ disk_guid=", meta["disk_guid"])
code, meta3 = call("/api/v1/copies/$COPIES")
assert code == 200, (code, meta3)
print(f"重启后重建中：按需取副本 #$COPIES -> 200 ✓")

code, missing = call("/api/v1/copies/999")
assert code == 404, (code, missing)
print("不存在副本号 -> 404 ✓")
PY
RC2=$?
[ "$RC2" -ne 0 ] && { echo "阶段 2 中断重启取盘断言失败"; exit "$RC2"; }

wait_registry_state ready
"$PY" - <<PY
import json, urllib.request

def get(path):
    with urllib.request.urlopen("$BASE" + path, timeout=20) as r:
        return json.load(r)

reg = json.load(open("$STORE/registry.json", encoding="utf-8"))
# 阶段 1 的 F3 已多生成 1 份，故完整清单应为 4 份，下一号 = 5
assert reg["next_copy_no"] == $COPIES + 2, reg
assert len(reg["copies"]) == $COPIES + 1, reg
print("完整注册表恢复：copies=", len(reg["copies"]), " next_copy_no=", reg["next_copy_no"])

req = urllib.request.Request("$BASE/api/v1/copies",
    data=json.dumps({"count": 1}).encode(),
    headers={"Content-Type": "application/json"}, method="POST")
with urllib.request.urlopen(req, timeout=60) as r:
    body = json.load(r)
no = body["copies"][0]["copy_no"]
assert no == $COPIES + 2, body
print("重建后新副本编号按完整清单接续：#", no)
listing = get("/api/v1/copies")
assert listing["count"] == $COPIES + 2, listing
print("整库列表恢复，总数=", listing["count"])
PY
RC3=$?

echo
if [ "$RC1" -eq 0 ] && [ "$RC2" -eq 0 ] && [ "$RC3" -eq 0 ]; then
  echo "================ 重建实测全部通过 ✅ ================"
  exit 0
fi
echo "================ 重建实测存在失败 ================"
exit 1
