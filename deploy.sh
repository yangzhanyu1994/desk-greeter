#!/usr/bin/env bash
set -euo pipefail

# DeskGreeter 一键部署脚本（部署到松果 CAM / MaixCAM）
# 用法:
#   ./deploy.sh <CAM_IP_OR_HOST>
#   CAM_HOST=root@192.168.1.100 ./deploy.sh
#
# 安全说明:
#   本脚本不硬编码任何密码或 API Key，请提前配置 SSH 公钥或在交互提示中输入密码。

APP_DIR="/maixapp/apps/desk_greeter"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

show_usage() {
  cat <<'EOF'
用法: ./deploy.sh [选项] [USER@HOST 或 HOST]

选项:
  -h, --help      显示本帮助信息
  --dir <PATH>    自定义目标目录（默认 /maixapp/apps/desk_greeter）
  --with-data     一并同步本地 data/greeter.db 与 data/catalog_images/（默认关闭，保护板上现有数据）

环境变量:
  CAM_HOST        目标设备地址（如 root@192.168.1.50）
EOF
}

TARGET_HOST="${CAM_HOST:-}"
WITH_DATA=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help)
      show_usage
      exit 0
      ;;
    --with-data)
      WITH_DATA=1
      shift
      ;;
    --dir)
      if [[ $# -lt 2 ]]; then
        echo "错误: --dir 需要提供路径参数" >&2
        exit 1
      fi
      APP_DIR="$2"
      shift 2
      ;;
    -*)
      echo "错误: 未知参数 $1" >&2
      show_usage >&2
      exit 1
      ;;
    *)
      TARGET_HOST="$1"
      shift
      ;;
  esac
done

if [[ -z "${TARGET_HOST}" ]]; then
  echo "错误: 未指定目标设备地址，请传入参数或设置 CAM_HOST 环境变量。" >&2
  show_usage >&2
  exit 1
fi

# 若未包含用户名，默认使用 root
if [[ "${TARGET_HOST}" != *"@"* ]]; then
  TARGET_HOST="root@${TARGET_HOST}"
fi

# 检查必需文件是否存在
for required in "main.py" "app.yaml" "greeter"; do
  if [[ ! -e "${SCRIPT_DIR}/${required}" ]]; then
    echo "错误: 缺少必需文件或目录 ${SCRIPT_DIR}/${required}" >&2
    exit 1
  fi
done

# 检查本地部署依赖命令
for cmd in ssh tar; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "错误: 本地缺少命令 ${cmd}" >&2
    exit 1
  fi
done

# 组装待打包文件清单（相对于 SCRIPT_DIR，避免绝对路径或 CWD 不一致）
PACK_ITEMS=("main.py" "app.yaml")
if [[ -f "${SCRIPT_DIR}/icon.png" ]]; then
  PACK_ITEMS+=("icon.png")
fi
while IFS= read -r pyfile; do
  PACK_ITEMS+=("greeter/$(basename "${pyfile}")")
done < <(find "${SCRIPT_DIR}/greeter" -maxdepth 1 -name '*.py' | sort)
if [[ -f "${SCRIPT_DIR}/tools/preflight.sh" ]]; then
  PACK_ITEMS+=("tools/preflight.sh")
fi

# 可选一并同步离线知识库与商品图片（不打包 WAL/SHM 临时文件）
if [[ "${WITH_DATA}" -eq 1 ]]; then
  if [[ ! -f "${SCRIPT_DIR}/data/greeter.db" ]]; then
    echo "错误: 已指定 --with-data，但未找到 ${SCRIPT_DIR}/data/greeter.db" >&2
    exit 1
  fi
  if [[ -f "${SCRIPT_DIR}/data/greeter.db-wal" || -f "${SCRIPT_DIR}/data/greeter.db-shm" ]]; then
    if command -v python3 >/dev/null 2>&1; then
      python3 - "${SCRIPT_DIR}/data/greeter.db" <<'PY' || true
import sqlite3, sys
try:
    conn = sqlite3.connect(sys.argv[1], timeout=3.0)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
except Exception:
    pass
PY
    else
      echo "提示: 检测到 data/greeter.db-wal/-shm，建议先停止本地 run_local.py 后再部署。" >&2
    fi
  fi
  PACK_ITEMS+=("data/greeter.db")
  if [[ -f "${SCRIPT_DIR}/data/owner_qr.png" ]]; then
    PACK_ITEMS+=("data/owner_qr.png")
  fi
  if [[ -d "${SCRIPT_DIR}/data/catalog_images" ]]; then
    PACK_ITEMS+=("data/catalog_images")
  fi
  echo "已启用 --with-data：将一并同步 data/greeter.db、owner_qr.png（如有）与 data/catalog_images/"
fi

echo "部署目标: ${TARGET_HOST}:${APP_DIR}"

# 单次 SSH 连接打包上传、停止旧进程、解压、落盘并刷新桌面（仅需输一次密码）
COPYFILE_DISABLE=1 tar -C "${SCRIPT_DIR}" --exclude='*.db-wal' --exclude='*.db-shm' -czf - "${PACK_ITEMS[@]}" | ssh "${TARGET_HOST}" "
  set -e
  if command -v pkill >/dev/null 2>&1; then
    pkill -TERM -f '${APP_DIR}/[m]ain.py' 2>/dev/null || true
    sleep 0.5
  fi
  mkdir -p '${APP_DIR}' '${APP_DIR}/data' '${APP_DIR}/greeter' '${APP_DIR}/tools'
  tar -xzf - -C '${APP_DIR}'
  chmod +x '${APP_DIR}/tools/preflight.sh' 2>/dev/null || true
  sync
  python3 /maixapp/apps/gen_app_info.py
"

echo "部署完成。请在设备桌面启动 DeskGreeter AI 接待员，或通过 SSH 执行:"
echo "  cd '${APP_DIR}' && python3 main.py"
