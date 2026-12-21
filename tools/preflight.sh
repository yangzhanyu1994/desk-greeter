#!/usr/bin/env bash
set -euo pipefail

# DeskGreeter 松果 CAM 真机预检脚本（覆盖 PRD 8.2 三项核心冒烟核验 + 系统健康检查）
# 用法:
#   直接在松果 CAM 上运行: bash tools/preflight.sh
#   或通过 SSH 远程执行: ssh root@<CAM_IP> 'bash -s' < tools/preflight.sh
#
# 安全说明:
#   检查 o5_config.json 时严格脱敏，绝不打印 apiKey 或任何凭证全文。

O5_BIN="${O5_BIN:-/maixapp/modelbest/current/apps/map_omni_cam2/o5-harness-rs}"
O5_LOG="${O5_LOG:-/maixapp/modelbest/current/apps/map_omni_cam2/o5_harness_rs.log}"
O5_CONFIG="${O5_CONFIG:-/root/o5_config.json}"
MODELS_DIR="${MODELS_DIR:-/root/models}"
BUSY_LOCK="${BUSY_LOCK:-/maixapp/modelbest/run/busy}"
WEB_PORT="${WEB_PORT:-8088}"

PASS_COUNT=0
WARN_COUNT=0
FAIL_COUNT=0

section() {
  printf '\n=== %s ===\n' "$1"
}

ok() {
  PASS_COUNT=$((PASS_COUNT + 1))
  printf '[PASS] %s\n' "$1"
}

warn() {
  WARN_COUNT=$((WARN_COUNT + 1))
  printf '[WARN] %s\n' "$1"
}

fail() {
  FAIL_COUNT=$((FAIL_COUNT + 1))
  printf '[FAIL] %s\n' "$1"
}

printf 'DeskGreeter 真机预检开始 (%s)\n' "$(date '+%Y-%m-%d %H:%M:%S')"

# ---------------------------------------------------------------------------
# 1. o5-harness-rs 可执行文件、自检/帮助与日志路径
# ---------------------------------------------------------------------------
section "1. O5 Harness 核验"
if [[ -x "${O5_BIN}" ]]; then
  ok "找到可执行文件: ${O5_BIN}"
  if "${O5_BIN}" --selftest >/tmp/dg_o5_selftest.out 2>&1; then
    ok "o5-harness-rs --selftest 通过"
    head -n 5 /tmp/dg_o5_selftest.out | sed 's/^/       /'
  else
    warn "o5-harness-rs --selftest 未通过或不支持该参数，尝试 --help"
    if "${O5_BIN}" --help >/tmp/dg_o5_help.out 2>&1; then
      ok "o5-harness-rs --help 可正常输出"
      head -n 10 /tmp/dg_o5_help.out | sed 's/^/       /'
    else
      warn "o5-harness-rs --help 返回非零退出码"
    fi
  fi
  rm -f /tmp/dg_o5_selftest.out /tmp/dg_o5_help.out
else
  fail "未找到可执行的 o5-harness-rs: ${O5_BIN}"
fi

if [[ -f "${O5_LOG}" ]]; then
  LOG_SIZE="$(wc -c < "${O5_LOG}" | tr -d ' ')"
  ok "检测到日志文件: ${O5_LOG} (${LOG_SIZE} bytes)"
else
  warn "日志文件尚不存在: ${O5_LOG}（首次启动 O5 后生成）"
fi

# ---------------------------------------------------------------------------
# 2. /root/models/ 下 YOLO11n .mud 模型与 maix.nn 可用性
# ---------------------------------------------------------------------------
section "2. 视觉模型与 maix.nn 核验"
if [[ -d "${MODELS_DIR}" ]]; then
  MUD_FILES="$(find "${MODELS_DIR}" -maxdepth 2 -name '*.mud' 2>/dev/null | sort || true)"
  if [[ -n "${MUD_FILES}" ]]; then
    ok "发现 .mud 模型文件:"
    printf '%s\n' "${MUD_FILES}" | sed 's/^/       /'
    if printf '%s\n' "${MUD_FILES}" | grep -qi 'yolo11'; then
      ok "已包含 YOLO11 系列 .mud 模型"
    else
      warn "未发现名称含 yolo11 的 .mud 模型，请核对 detector_model 配置路径"
    fi
  else
    fail "${MODELS_DIR} 下未找到任何 .mud 模型文件"
  fi
else
  fail "模型目录不存在: ${MODELS_DIR}"
fi

if command -v python3 >/dev/null 2>&1; then
  if python3 -c "import maix.nn; print('maix.nn ok')" >/dev/null 2>&1; then
    ok "python3 可正常导入 maix.nn"
  else
    warn "当前 python3 无法导入 maix.nn（若在非板端环境运行属正常）"
  fi
else
  fail "未找到 python3"
fi

# ---------------------------------------------------------------------------
# 3. MAP / o5_config.json 脱敏检查（严禁打印 apiKey 明文）
# ---------------------------------------------------------------------------
section "3. o5_config.json 脱敏核验"
if [[ -f "${O5_CONFIG}" ]]; then
  if command -v python3 >/dev/null 2>&1; then
    python3 - "${O5_CONFIG}" <<'PY'
import json
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
try:
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
except Exception as exc:
    print(f"[FAIL] 无法解析 JSON: {exc}")
    sys.exit(1)

def mask_presence(value):
    if value is None:
        return "MISSING"
    if isinstance(value, str):
        v = value.strip()
        if not v:
            return "EMPTY"
        return f"SET(len={len(v)})"
    return "SET"

print(f"[PASS] JSON 结构有效: {cfg_path}")
# 仅报告是否存在与长度，绝不打印凭证内容
api_key = data.get("apiKey") or data.get("api_key")
if api_key is None and isinstance(data.get("auth"), dict):
    api_key = data["auth"].get("apiKey") or data["auth"].get("api_key")
print(f"       apiKey 状态: {mask_presence(api_key)}")

fg = data.get("foreground") if isinstance(data.get("foreground"), dict) else {}
print(f"       foreground.mode={fg.get('mode', '-')}, omniMode={fg.get('omniMode', '-')}, protocolVersion={fg.get('protocolVersion', '-')}")

tools = data.get("tools") if isinstance(data.get("tools"), dict) else {}
custom = tools.get("custom") if isinstance(tools.get("custom"), dict) else {}
http_tools = custom.get("http") if isinstance(custom.get("http"), list) else []
mcp_tools = custom.get("mcp") if isinstance(custom.get("mcp"), list) else []
tool_names = [t.get("name", "?") for t in http_tools if isinstance(t, dict)]
print(f"       tools.custom.http 数量={len(http_tools)} 名称={tool_names}")
print(f"       tools.custom.mcp 数量={len(mcp_tools)}")
PY
    ok "o5_config.json 脱敏检查完成"
  else
    warn "缺少 python3，跳过 o5_config.json 结构检查"
  fi
else
  warn "未找到 ${O5_CONFIG}（首次绑定或运行配置同步后生成）"
fi

# ---------------------------------------------------------------------------
# 4. 系统资源与运行环境提示
# ---------------------------------------------------------------------------
section "4. 系统健康与环境状态"

if command -v free >/dev/null 2>&1; then
  printf '内存 (free -m):\n'
  free -m | sed 's/^/  /'
else
  warn "系统无 free 命令"
fi

if [[ -r /proc/ax_proc/mem_cmm_info ]]; then
  printf 'CMM (/proc/ax_proc/mem_cmm_info 前 12 行):\n'
  head -n 12 /proc/ax_proc/mem_cmm_info | sed 's/^/  /'
elif [[ -r /proc/media-mem ]]; then
  printf 'CMM (/proc/media-mem 前 8 行):\n'
  head -n 8 /proc/media-mem | sed 's/^/  /'
elif [[ -r /proc/cmm ]]; then
  printf 'CMM (/proc/cmm 前 8 行):\n'
  head -n 8 /proc/cmm | sed 's/^/  /'
else
  printf 'CMM: 未检测到 /proc/ax_proc/mem_cmm_info、/proc/media-mem 或 /proc/cmm\n'
fi

TEMP_FOUND=0
for tz in /sys/class/thermal/thermal_zone*/temp; do
  if [[ -r "${tz}" ]]; then
    RAW_TEMP="$(cat "${tz}" 2>/dev/null || echo '')"
    if [[ "${RAW_TEMP}" =~ ^[0-9]+$ ]]; then
      TEMP_C="$(awk -v t="${RAW_TEMP}" 'BEGIN { printf "%.1f", t/1000.0 }')"
      printf 'SoC 温度 (%s): %s C\n' "$(basename "$(dirname "${tz}")")" "${TEMP_C}"
      TEMP_FOUND=1
    fi
  fi
done
if [[ "${TEMP_FOUND}" -eq 0 ]]; then
  printf 'SoC 温度: 未检测到 /sys/class/thermal/thermal_zone*/temp\n'
fi

if command -v df >/dev/null 2>&1; then
  printf '磁盘空间 (df -h):\n'
  DF_TARGETS=("/")
  if [[ -d /maixapp/apps ]]; then
    DF_TARGETS+=("/maixapp/apps")
  fi
  df -h "${DF_TARGETS[@]}" 2>/dev/null | sed 's/^/  /' || true
  for target in "${DF_TARGETS[@]}"; do
    AVAIL_KB="$(df -Pk "${target}" 2>/dev/null | awk 'NR==2 { print $4 }' || echo '')"
    if [[ "${AVAIL_KB}" =~ ^[0-9]+$ ]]; then
      AVAIL_MB=$((AVAIL_KB / 1024))
      if [[ "${AVAIL_MB}" -lt 1024 ]]; then
        warn "磁盘路径 ${target} 剩余空间偏低 (${AVAIL_MB} MB < 1024 MB)，请留意商品照片占用"
      else
        ok "磁盘路径 ${target} 剩余空间充足 (${AVAIL_MB} MB)"
      fi
    fi
  done
else
  warn "系统无 df 命令"
fi

if [[ -f "${BUSY_LOCK}" ]]; then
  LOCK_PID="$(tr -d '[:space:]' < "${BUSY_LOCK}" || true)"
  if [[ "${LOCK_PID}" =~ ^[0-9]+$ ]]; then
    if kill -0 "${LOCK_PID}" 2>/dev/null; then
      warn "发现活跃进程 busy 锁 ${BUSY_LOCK} (pid=${LOCK_PID}，进程仍在运行)"
    else
      warn "发现疑似残留死锁 ${BUSY_LOCK} (pid=${LOCK_PID} 已不存在，请确认无任务后手动清理)"
    fi
  else
    warn "发现格式异常的 busy 锁文件 ${BUSY_LOCK} (内容: ${LOCK_PID:-空})"
  fi
else
  ok "未发现残留 busy 锁 (${BUSY_LOCK})"
fi

if command -v ss >/dev/null 2>&1; then
  if ss -ltn 2>/dev/null | grep -q ":${WEB_PORT} "; then
    warn "端口 ${WEB_PORT} 当前已被占用"
  else
    ok "端口 ${WEB_PORT} 当前空闲"
  fi
elif command -v netstat >/dev/null 2>&1; then
  if netstat -ltn 2>/dev/null | grep -q ":${WEB_PORT} "; then
    warn "端口 ${WEB_PORT} 当前已被占用"
  else
    ok "端口 ${WEB_PORT} 当前空闲"
  fi
else
  printf '端口检查: 未找到 ss/netstat 命令\n'
fi

if command -v systemctl >/dev/null 2>&1; then
  BT_STATE="$(systemctl is-active bluetooth 2>/dev/null || echo 'unknown')"
  printf 'bluetooth 服务状态: %s\n' "${BT_STATE}"
elif command -v service >/dev/null 2>&1; then
  BT_STATE="$(service bluetooth status 2>/dev/null | head -n 1 || echo 'unknown')"
  printf 'bluetooth 服务状态: %s\n' "${BT_STATE}"
else
  printf 'bluetooth 服务状态: 系统无 systemctl/service\n'
fi

section "预检汇总"
printf '通过: %d | 警告: %d | 失败: %d\n' "${PASS_COUNT}" "${WARN_COUNT}" "${FAIL_COUNT}"
if [[ "${FAIL_COUNT}" -gt 0 ]]; then
  exit 1
fi
exit 0
