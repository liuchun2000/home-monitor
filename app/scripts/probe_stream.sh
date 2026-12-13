#!/usr/bin/env bash
# 验证 camwatch 能否从 mediamtx 拉到流：用项目 venv 里的 OpenCV 读 5 帧。
# 用法： ./scripts/probe_stream.sh [rtsp_url] [路径]
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
RTSP_PORT="${2:-58554}"
PATH_NAME="${3:-cam_front_door}"
URL="${1:-rtsp://127.0.0.1:${RTSP_PORT}/${PATH_NAME}}"

"$APP_DIR/.venv/bin/python" - "$URL" <<'PY'
import sys, time
import cv2
url = sys.argv[1]
print("拉流:", url)
cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
if not cap.isOpened():
    print("FAIL: 无法打开流"); sys.exit(1)
w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)); h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
print(f"已连接: {w}x{h}")
ok_count = 0
t0 = time.time()
for _ in range(5):
    ok, frame = cap.read()
    if ok and frame is not None:
        ok_count += 1
print(f"5 次取帧成功 {ok_count} 次, 耗时 {time.time()-t0:.2f}s")
cap.release()
sys.exit(0 if ok_count >= 3 else 1)
PY
