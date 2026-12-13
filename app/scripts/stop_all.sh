#!/usr/bin/env bash
# 强制清理 camwatch 遗留进程：应用(uvicorn)、推流(ffmpeg->mediamtx)、演示监听。
# 正常停止请直接对 start_all.sh 按 Ctrl+C；此脚本仅用于异常退出后的兜底。
set -euo pipefail

echo "=== 停止 camwatch 相关进程 ==="

stopped=0
# 应用服务
if pkill -f "camwatch.cli" 2>/dev/null; then echo "[OK] 已停止应用 (camwatch.cli)"; stopped=$((stopped+1)); fi
if pkill -f "uvicorn camwatch.api.main" 2>/dev/null; then echo "[OK] 已停止 uvicorn"; stopped=$((stopped+1)); fi
# 推流 ffmpeg（仅匹配推到本应用 mediamtx 路径的，避免误杀其他 ffmpeg）
if pkill -f "rtsp://127.0.0.1:58554/cam_" 2>/dev/null; then echo "[OK] 已停止推流 (ffmpeg->mediamtx)"; stopped=$((stopped+1)); fi
if pkill -f "push_to_mediamtx.sh" 2>/dev/null; then echo "[OK] 已停止推流脚本"; stopped=$((stopped+1)); fi

if [ "$stopped" = "0" ]; then
  echo "[!] 没有发现运行中的 camwatch 进程"
else
  echo "[OK] 共清理 $stopped 类进程"
fi

echo ""
echo "提示：容器（mediamtx/emqx）未被停止。如需停止："
echo "  docker stop goofy_austin emqx10"
echo "如需连带停止容器，执行： ./scripts/stop_all.sh --containers"
if [ "${1:-}" = "--containers" ]; then
  docker stop goofy_austin emqx10 2>/dev/null && echo "[OK] 容器已停止" || true
fi
