#!/usr/bin/env bash
# 把本地视频推流到 mediamtx，供 camwatch 拉流测试（无真实摄像头时的替代方案）。
# 本脚本可独立运行，不依赖 start_all.sh 是否启用 --push / --loop（默认只播一遍，--loop 循环）。
#
# 用法：
#   ./scripts/push_to_mediamtx.sh                          # 默认：推一遍 fall_mix_input.mp4 -> cam_front_door
#   ./scripts/push_to_mediamtx.sh fall_mix_input.mp4        # 按文件名指定（在统一视频目录下查找）
#   ./scripts/push_to_mediamtx.sh /path/a.mp4 cam2 58554    # 按路径指定任意视频 + 路径 + 端口
#   ./scripts/push_to_mediamtx.sh fall_mix_input.mp4 cam_front_door 58554 --loop   # 循环重播
#
# 循环开关（默认不循环）：
#   --loop             无限循环重播，ffmpeg 一直推下去（演示要反复触发告警时用）
#   --no-loop          只推一遍，播完 ffmpeg 退出、流随即断开（默认行为，可省略）
#   也可用环境变量：CAMWATCH_PUSH_LOOP=1 等价于 --loop
#
# 本机 mediamtx 容器：RTSP 宿主端口 58554（容器内 8554）。容器名是随机生成的，
# 重启/重建后会变，start_all.sh 会按镜像名与端口自动探测，这里无需关心名字。
# 推流后可在另一终端用拉流脚本验证：
#   ./scripts/probe_stream.sh

set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# 视频目录：CAMWATCH_VIDEO_DIR（环境变量/.env）优先，默认 app/data/test_videos
if [ -z "${CAMWATCH_VIDEO_DIR:-}" ] && [ -f "$APP_DIR/.env" ]; then
  _vdir="$(grep -E '^CAMWATCH_VIDEO_DIR=' "$APP_DIR/.env" | tail -1 | cut -d= -f2- || true)"
  _vdir="${_vdir%\"}"; _vdir="${_vdir#\"}"; _vdir="${_vdir%\'}"; _vdir="${_vdir#\'}"
  [ -n "$_vdir" ] && CAMWATCH_VIDEO_DIR="$_vdir"
fi
VIDEO_DIR="${CAMWATCH_VIDEO_DIR:-$APP_DIR/data/test_videos}"
# 参数 1 支持纯文件名（自动在 VIDEO_DIR 下查找）或含 / 的路径（原样使用）
resolve_video() {
  case "$1" in
    */*) printf '%s' "$1" ;;
    *)   printf '%s/%s' "$VIDEO_DIR" "$1" ;;
  esac
}

# 默认不循环；CAMWATCH_PUSH_LOOP=1/true/yes/on 可打开循环
LOOP="${CAMWATCH_PUSH_LOOP:-0}"
case "$(printf '%s' "$LOOP" | tr '[:upper:]' '[:lower:]')" in
  0|false|no|off) LOOP=0 ;;
  *)              LOOP=1 ;;
esac

# 解析参数：前 3 个位置参数是 视频/路径/端口，--loop / --no-loop 可在任意位置。
# 注意 macOS 自带 bash 3.2 在 set -u 下展开空数组会报 unbound variable，
# 所以这里不用数组收集位置参数，改用普通拼接。
POS_COUNT=0
ARG_VIDEO=""; ARG_PATH=""; ARG_PORT=""
for arg in "$@"; do
  case "$arg" in
    --no-loop) LOOP=0 ;;
    --loop)    LOOP=1 ;;
    -h|--help)
      sed -n '2,/^set -euo/p' "$0" | sed 's/^# \{0,1\}//' | sed '$d'
      exit 0 ;;
    -*) echo "未知参数: $arg（可用：--loop / --no-loop）" >&2; exit 2 ;;
    *)
      POS_COUNT=$((POS_COUNT + 1))
      case "$POS_COUNT" in
        1) ARG_VIDEO="$arg" ;;
        2) ARG_PATH="$arg" ;;
        3) ARG_PORT="$arg" ;;
        *) echo "多余参数: $arg（最多 3 个位置参数：视频 路径 端口）" >&2; exit 2 ;;
      esac
      ;;
  esac
done

VIDEO="$(resolve_video "${ARG_VIDEO:-fall_mix_input.mp4}")"
PATH_NAME="${ARG_PATH:-cam_front_door}"
RTSP_PORT="${ARG_PORT:-58554}"
RTSP_URL="rtsp://127.0.0.1:${RTSP_PORT}/${PATH_NAME}"

if [ ! -f "$VIDEO" ]; then
  echo "视频不存在: $VIDEO" >&2
  exit 1
fi

echo "推流 -> $RTSP_URL  (源: $VIDEO, 循环: $([ "$LOOP" = "1" ] && echo 是 || echo 否))"
echo "Ctrl+C 停止"
# -g 25：每 25 帧（约 0.8s）插入一个关键帧。默认 GOP 很长（250 帧），一旦拉流端丢包，
# 坏帧要等下一个 I 帧才能恢复，表现为"跑一会儿画质越来越糊/灰块"。缩短 GOP 让恢复更快，
# 代价是码率略高（本地演示可忽略）。
#
# 循环：-stream_loop -1 让 ffmpeg 无限重播同一文件；不循环时不加该参数，播完即退出。
# 注意 -stream_loop 必须放在 -i 之前，放在后面会被当成输出选项而失效。
if [ "$LOOP" = "1" ]; then
  exec ffmpeg -re -stream_loop -1 -i "$VIDEO" \
    -c:v libx264 -preset ultrafast -tune zerolatency -pix_fmt yuv420p -g 25 \
    -f rtsp -rtsp_transport tcp "$RTSP_URL"
else
  exec ffmpeg -re -i "$VIDEO" \
    -c:v libx264 -preset ultrafast -tune zerolatency -pix_fmt yuv420p -g 25 \
    -f rtsp -rtsp_transport tcp "$RTSP_URL"
fi
