#!/usr/bin/env bash
# 把本地视频循环推流到 mediamtx，供 camwatch 拉流测试（无真实摄像头时的替代方案）。
#
# 用法：
#   ./scripts/push_to_mediamtx.sh                      # 默认：people_small.mp4 -> cam_front_door
#   ./scripts/push_to_mediamtx.sh <视频> <路径> <端口>   # 自定义
#
# 本机 mediamtx 容器 goofy_austin：RTSP 宿主端口 58554（容器内 8554）。
# 推流后可在另一终端用拉流脚本验证：
#   ./scripts/probe_stream.sh

set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
VIDEO_DIR="/Users/chunliu/work/github/video"
VIDEO="${1:-$VIDEO_DIR/people_small.mp4}"
PATH_NAME="${2:-cam_front_door}"
RTSP_PORT="${3:-58554}"
RTSP_URL="rtsp://127.0.0.1:${RTSP_PORT}/${PATH_NAME}"

if [ ! -f "$VIDEO" ]; then
  echo "视频不存在: $VIDEO" >&2
  exit 1
fi

echo "推流 -> $RTSP_URL  (源: $VIDEO)"
echo "Ctrl+C 停止"
exec ffmpeg -re -stream_loop -1 -i "$VIDEO" \
  -c:v libx264 -preset ultrafast -tune zerolatency -pix_fmt yuv420p \
  -f rtsp -rtsp_transport tcp "$RTSP_URL"
