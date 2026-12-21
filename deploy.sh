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

环境变量:
  CAM_HOST        目标设备地址（如 root@192.168.1.50）
EOF
}

TARGET_HOST="${CAM_HOST:-}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help)
      show_usage
      exit 0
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
for cmd in ssh scp; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "错误: 本地缺少命令 ${cmd}" >&2
    exit 1
  fi
done

echo "部署目标: ${TARGET_HOST}:${APP_DIR}"

ssh "${TARGET_HOST}" "mkdir -p '${APP_DIR}' '${APP_DIR}/data' '${APP_DIR}/greeter'"

scp "${SCRIPT_DIR}/main.py" "${SCRIPT_DIR}/app.yaml" "${TARGET_HOST}:${APP_DIR}/"
if [[ -f "${SCRIPT_DIR}/icon.png" ]]; then
  scp "${SCRIPT_DIR}/icon.png" "${TARGET_HOST}:${APP_DIR}/"
fi
scp "${SCRIPT_DIR}/greeter/"*.py "${TARGET_HOST}:${APP_DIR}/greeter/"
if [[ -f "${SCRIPT_DIR}/tools/preflight.sh" ]]; then
  ssh "${TARGET_HOST}" "mkdir -p '${APP_DIR}/tools'"
  scp "${SCRIPT_DIR}/tools/preflight.sh" "${TARGET_HOST}:${APP_DIR}/tools/"
fi

# 落盘并刷新 MaixPy 桌面应用列表
ssh "${TARGET_HOST}" "sync && python3 /maixapp/apps/gen_app_info.py"

echo "部署完成。请在设备桌面启动 DeskGreeter AI 接待员，或通过 SSH 执行:"
echo "  cd '${APP_DIR}' && python3 main.py"
