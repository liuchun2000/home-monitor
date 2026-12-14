#!/usr/bin/env bash
# 强制清理 camwatch 遗留进程：应用(uvicorn)、推流(ffmpeg->mediamtx)、演示监听。
# 正常停止请直接对 start_all.sh 按 Ctrl+C；此脚本仅用于异常退出后的兜底。
set -euo pipefail

RTSP_PORT="${CAMWATCH_RTSP_PORT:-58554}"
MQTT_PORT="${CAMWATCH_MQTT_PORT:-60102}"

# 与 start_all.sh 一致：按「镜像关键字 + 宿主机端口」探测容器名，不写死随机名。
detect_container() {
  local img="$1" port="$2" lines
  lines="$(docker ps -a --format '{{.Names}}|{{.Image}}|{{.Ports}}' 2>/dev/null || true)"
  [ -n "$lines" ] || return 0
  printf '%s\n' "$lines" | awk -F'|' -v k="$img" -v p=":$port->" '
    {
      im = index(tolower($2), tolower(k)); pt = index($3, p)
      if (im && pt) { print $1; found = 1; exit }
      if (im && !img_only) img_only = $1
      if (pt && !port_only) port_only = $1
    }
    END { if (!found) { if (img_only) print img_only; else if (port_only) print port_only } }'
}

echo "=== 停止 camwatch 相关进程 ==="

stopped=0
# 应用服务
if pkill -f "camwatch.cli" 2>/dev/null; then echo "[OK] 已停止应用 (camwatch.cli)"; stopped=$((stopped+1)); fi
if pkill -f "uvicorn camwatch.api.main" 2>/dev/null; then echo "[OK] 已停止 uvicorn"; stopped=$((stopped+1)); fi
# 推流 ffmpeg（仅匹配推到本应用 mediamtx 路径的，避免误杀其他 ffmpeg）
if pkill -f "rtsp://127.0.0.1:${RTSP_PORT}/cam_" 2>/dev/null; then echo "[OK] 已停止推流 (ffmpeg->mediamtx)"; stopped=$((stopped+1)); fi
if pkill -f "push_to_mediamtx.sh" 2>/dev/null; then echo "[OK] 已停止推流脚本"; stopped=$((stopped+1)); fi

if [ "$stopped" = "0" ]; then
  echo "[!] 没有发现运行中的 camwatch 进程"
else
  echo "[OK] 共清理 $stopped 类进程"
fi

MEDIAMTX_CONTAINER="${CAMWATCH_MEDIAMTX_CONTAINER:-$(detect_container mediamtx "$RTSP_PORT")}"
EMQX_CONTAINER="${CAMWATCH_EMQX_CONTAINER:-$(detect_container emqx "$MQTT_PORT")}"
CONTAINERS="$MEDIAMTX_CONTAINER $EMQX_CONTAINER"
CONTAINERS="$(echo "$CONTAINERS" | xargs)"

echo ""
echo "提示：容器（mediamtx/emqx）未被停止。如需停止："
if [ -n "$CONTAINERS" ]; then
  echo "  docker stop ${CONTAINERS}"
else
  echo "  （未探测到 mediamtx/emqx 容器，用 docker ps -a 自查）"
fi
echo "如需连带停止容器，执行： ./scripts/stop_all.sh --containers"
if [ "${1:-}" = "--containers" ]; then
  if [ -n "$CONTAINERS" ]; then
    docker stop $CONTAINERS 2>/dev/null && echo "[OK] 容器已停止" || true
  else
    echo "[!] 没有可停止的容器"
  fi
fi
