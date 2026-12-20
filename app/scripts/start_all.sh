#!/usr/bin/env bash
# camwatch 一键启动：拉起依赖容器 -> 视频推流 -> 应用服务，Ctrl+C 优雅收尾。
#
# 推流默认关闭；需要本地视频推流时显式加 --push（播一遍）或 --loop（循环推流，隐含 --push）。
# 用法：
#   ./scripts/start_all.sh                         # 默认真实模式，不推流（使用已配置摄像头/外部推流）
#   ./scripts/start_all.sh --push                  # 启用本地视频推流（fall_mix_input.mp4，只播一遍）
#   ./scripts/start_all.sh --loop                  # 启用推流并无限循环（隐含 --push）
#   ./scripts/start_all.sh --push --loop           # 等价 --loop（显式同时写 --push --loop 也支持）
#   ./scripts/start_all.sh --push --video fall_mix_input.mp4   # 按文件名指定推送视频（自动在统一视频目录下查找）
#   ./scripts/start_all.sh --push --video /path/to/a.mp4       # 按路径指定任意视频（相对路径按当前目录解析）
#   ./scripts/start_all.sh --stub                  # 演示模式：不推流、不开 MQTT，用合成源跑通链路
#   ./scripts/start_all.sh --path cam1        # 指定 mediamtx 推流路径（配合 --push / --loop）
#   ./scripts/start_all.sh --no-push          # 显式关闭推流（默认即关闭）
#   ./scripts/start_all.sh --no-broker        # 不检查/启动 emqx
#   ./scripts/start_all.sh --port 9000        # 覆盖应用端口（默认取 .env）
#   ./scripts/start_all.sh --check            # 只体检不启动
#
# 容器名自动探测（按镜像 mediamtx/emqx，其次按宿主端口），无需改名；也可显式指定：
#   CAMWATCH_MEDIAMTX_CONTAINER=xxx CAMWATCH_EMQX_CONTAINER=xxx CAMWATCH_RTSP_PORT=58554 ./scripts/start_all.sh
#
# 停止：应用进程 Ctrl+C 会自动清理它启动的推流进程。
# 若异常退出遗留推流：./scripts/stop_all.sh

set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"

# 视频目录：优先 CAMWATCH_VIDEO_DIR（环境变量或 .env），默认 app/data/test_videos。
# 不再写死个人绝对路径，便于分发/容器化部署。
if [ -z "${CAMWATCH_VIDEO_DIR:-}" ] && [ -f "$APP_DIR/.env" ]; then
  _vdir="$(grep -E '^CAMWATCH_VIDEO_DIR=' "$APP_DIR/.env" | tail -1 | cut -d= -f2- || true)"
  _vdir="${_vdir%\"}"; _vdir="${_vdir#\"}"; _vdir="${_vdir%\'}"; _vdir="${_vdir#\'}"
  [ -n "$_vdir" ] && CAMWATCH_VIDEO_DIR="$_vdir"
fi
VIDEO_DIR="${CAMWATCH_VIDEO_DIR:-$APP_DIR/data/test_videos}"
mkdir -p "$VIDEO_DIR" 2>/dev/null || true

# fall_mix_input.mp4：人物占画面足够大（person 置信 ~0.88），摔倒规则能真实触发。
# 不要改回 fall_mix_demo.mp4：那段 70s 混剪里倒地的人只占很小一块，yolov8n 在 720p 全幅上
# 只给出 0.06 置信（阈值 0.35），检测永远不命中，演示会"看起来很安静"。
DEFAULT_VIDEO="$VIDEO_DIR/fall_mix_input.mp4"

# --video / PUSH_VIDEO 支持两种写法：
#   1) 纯文件名（如 fall_mix_input.mp4）→ 自动到 VIDEO_DIR 下查找
#   2) 含 / 的路径（绝对或相对）→ 原样使用
resolve_video() {
  case "$1" in
    */*) printf '%s' "$1" ;;
    *)   printf '%s/%s' "$VIDEO_DIR" "$1" ;;
  esac
}
# 容器名不再写死：docker run 不带 --name 时名字是随机生成的（goofy_austin / amazing_sutherland …），
# 容器重建或 Docker 重启后名字就会变，只剩镜像和端口映射不变。
# 因此按「镜像名 → 宿主机端口」两级自动探测；也可用环境变量显式指定：
#   CAMWATCH_MEDIAMTX_CONTAINER=xxx  CAMWATCH_EMQX_CONTAINER=xxx  CAMWATCH_RTSP_PORT=58554
RTSP_PORT="${CAMWATCH_RTSP_PORT:-58554}"    # mediamtx 宿主端口（容器内 8554）
MQTT_PORT="${CAMWATCH_MQTT_PORT:-60102}"    # emqx 宿主端口（容器内 1883）
MEDIAMTX_CONTAINER="${CAMWATCH_MEDIAMTX_CONTAINER:-}"
EMQX_CONTAINER="${CAMWATCH_EMQX_CONTAINER:-}"

# ---------- 参数解析 ----------
MODE="real"
VIDEO="$DEFAULT_VIDEO"
PATH_NAME="cam_front_door"
DO_PUSH=0
DO_BROKER=1
CHECK_ONLY=0
PORT_OVERRIDE=""
PUSH_OPT_SEEN=0
# 推流是否循环播放。默认不循环（只播一遍，播完流断开）；--loop 打开循环并同时启用推流。
PUSH_LOOP="${CAMWATCH_PUSH_LOOP:-0}"
case "$(printf '%s' "$PUSH_LOOP" | tr '[:upper:]' '[:lower:]')" in
  0|false|no|off) PUSH_LOOP=0 ;;
  *)              PUSH_LOOP=1 ;;
esac

usage() {
  sed -n '2,/^set -euo/p' "$0" | sed 's/^# \{0,1\}//' | sed '$d'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --stub)      MODE="stub"; DO_PUSH=0; shift ;;
    --push)      DO_PUSH=1; shift ;;
    --video)     VIDEO="$(resolve_video "${2:?--video 需要路径或文件名}")"; PUSH_OPT_SEEN=1; shift 2 ;;
    --path)      PATH_NAME="${2:?--path 需要路径名}"; PUSH_OPT_SEEN=1; shift 2 ;;
    --no-push)   DO_PUSH=0; shift ;;
    --no-loop)   PUSH_LOOP=0; shift ;;
    --loop)      DO_PUSH=1; PUSH_LOOP=1; shift ;;
    --no-broker) DO_BROKER=0; shift ;;
    --port)      PORT_OVERRIDE="${2:?--port 需要端口}"; shift 2 ;;
    --check)     CHECK_ONLY=1; shift ;;
    -h|--help)   usage; exit 0 ;;
    *) echo "未知参数: $1"; usage; exit 1 ;;
  esac
done
if [ "$DO_PUSH" != "1" ] && [ "$PUSH_OPT_SEEN" = "1" ]; then
  echo "[!] 已指定 --video/--path 但未带 --push 或 --loop，本次不推流（加 --push 启用，--loop 循环推流）"
fi

# ---------- 工具函数 ----------
C_OK=$'\033[32m'; C_WARN=$'\033[33m'; C_ERR=$'\033[31m'; C_OFF=$'\033[0m'
ok()   { echo "${C_OK}[OK]${C_OFF} $*"; }
warn() { echo "${C_WARN}[!]${C_OFF} $*"; }
err()  { echo "${C_ERR}[ERR]${C_OFF} $*" >&2; }
section(){ echo ""; echo "=== $* ==="; }

docker_running() {
  docker inspect "$1" --format '{{.State.Running}}' 2>/dev/null | grep -q true
}
docker_exists() {
  docker inspect "$1" >/dev/null 2>&1
}
# 按「镜像关键字 + 宿主机端口」探测容器名，找不到输出空串。
# 优先级：镜像与端口都匹配 > 仅镜像匹配 > 仅端口匹配
# （避免 emqx 关键字误命中 emqx/neuron 这类其它容器）。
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
# 打印当前容器清单，便于报错时自查
list_containers() {
  docker ps -a --format 'table {{.Names}}\t{{.Image}}\t{{.Ports}}' 2>/dev/null || true
}
port_open() {
  nc -z -w 2 127.0.0.1 "$1" 2>/dev/null
}

PUSH_PID=""
APP_PID=""
cleanup() {
  echo ""
  warn "收到停止信号，清理子进程…"
  # 停掉应用进程（若还活着）
  if [ -n "$APP_PID" ] && kill -0 "$APP_PID" 2>/dev/null; then
    kill "$APP_PID" 2>/dev/null || true
  fi
  # 停掉本脚本启动的推流进程
  if [ -n "$PUSH_PID" ] && kill -0 "$PUSH_PID" 2>/dev/null; then
    kill "$PUSH_PID" 2>/dev/null || true
    ok "已停止推流进程 ($PUSH_PID)"
  fi
  ok "camwatch 已关闭"
}
trap cleanup EXIT INT TERM

# ---------- 1. 依赖体检 ----------
section "1/4 依赖体检"
need_fail=0
command -v docker >/dev/null 2>&1 && ok "docker 已安装" || { err "缺少 docker"; need_fail=1; }
if command -v ffmpeg >/dev/null 2>&1; then
  ok "ffmpeg 已安装"
elif [ "$MODE" = "real" ] && [ "$DO_PUSH" = "1" ]; then
  err "缺少 ffmpeg（启用推流时必需）"; need_fail=1
else
  warn "缺少 ffmpeg（未启用推流，可忽略）"
fi
command -v nc >/dev/null 2>&1 && ok "nc 已安装" || warn "缺少 nc，端口探测将跳过"
[ -x "$APP_DIR/.venv/bin/python" ] && ok "Python venv 就绪 ($APP_DIR/.venv)" || { err "缺少 .venv，请先：python3.11 -m venv .venv && .venv/bin/pip install -r requirements.txt"; need_fail=1; }
[ -f "$APP_DIR/.env" ] && ok ".env 已存在" || { err "缺少 .env，请先：cp .env.example .env"; need_fail=1; }
if [ "$MODE" = "real" ] && [ "$DO_PUSH" = "1" ]; then
  [ -f "$VIDEO" ] && ok "推流视频存在: $VIDEO ($(du -h "$VIDEO" | cut -f1))，循环: $([ "$PUSH_LOOP" = "1" ] && echo 是 || echo 否)" || { err "推流视频不存在: ${VIDEO}（已启用推流；用 --video 指定视频，或去掉 --push/--loop 跳过推流）"; need_fail=1; }
fi
if [ "$need_fail" != "0" ]; then
  err "依赖体检未通过，请按提示修复后重试"
  exit 1
fi
if [ "$CHECK_ONLY" = "1" ]; then
  ok "体检完成（--check 模式，不启动任何服务）"
  trap - EXIT INT TERM
  exit 0
fi

# ---------- 2. 依赖容器 ----------
section "2/4 媒体与消息容器"
if [ "$DO_BROKER" = "1" ]; then
  [ -n "$EMQX_CONTAINER" ] || EMQX_CONTAINER="$(detect_container emqx "$MQTT_PORT")"
  if [ -n "$EMQX_CONTAINER" ] && docker_exists "$EMQX_CONTAINER"; then
    if docker_running "$EMQX_CONTAINER"; then
      ok "emqx 容器运行中 ($EMQX_CONTAINER)"
    else
      warn "启动 emqx 容器…"
      docker start "$EMQX_CONTAINER" >/dev/null && ok "emqx 已启动"
    fi
  else
    warn "未找到 emqx 容器（镜像含 emqx，或把宿主机 $MQTT_PORT 映射到 1883），跳过（MQTT 通知将连不上，可用 --no-broker 关闭提示）"
  fi
  port_open "$MQTT_PORT" && ok "MQTT 端口 $MQTT_PORT 可连接" || warn "MQTT 端口 $MQTT_PORT 未监听（emqx 可能仍在启动，稍等）"
else
  warn "--no-broker：跳过 emqx"
fi

if [ "$MODE" = "real" ] && [ "$DO_PUSH" = "1" ]; then
  [ -n "$MEDIAMTX_CONTAINER" ] || MEDIAMTX_CONTAINER="$(detect_container mediamtx "$RTSP_PORT")"
  if [ -n "$MEDIAMTX_CONTAINER" ] && docker_exists "$MEDIAMTX_CONTAINER"; then
    if docker_running "$MEDIAMTX_CONTAINER"; then
      ok "mediamtx 容器运行中 (${MEDIAMTX_CONTAINER}，RTSP 宿主端口 $RTSP_PORT)"
    else
      warn "启动 mediamtx 容器 ${MEDIAMTX_CONTAINER}…"
      docker start "$MEDIAMTX_CONTAINER" >/dev/null && ok "mediamtx 已启动"
    fi
  else
    err "未找到 mediamtx 容器：当前没有镜像含 mediamtx 的容器，也没有容器把宿主机 $RTSP_PORT 映射到 8554。"
    err "现有容器："
    list_containers >&2
    err "可选处理："
    err "  1) 显式指定容器名：CAMWATCH_MEDIAMTX_CONTAINER=<名字> $0"
    err "  2) 若容器映射端口不是 ${RTSP_PORT}：CAMWATCH_RTSP_PORT=<端口> $0"
    err "  3) 不用推流中转：$0 --no-push + 摄像头 source_type=direct"
    exit 1
  fi
  sleep 1
  port_open "$RTSP_PORT" && ok "RTSP 端口 $RTSP_PORT 可连接" || warn "RTSP 端口 $RTSP_PORT 未监听（容器可能仍在启动）"
elif [ "$MODE" = "real" ]; then
  if [ -z "$MEDIAMTX_CONTAINER" ]; then
    MEDIAMTX_CONTAINER="$(detect_container mediamtx "$RTSP_PORT")"
  fi
  if [ -n "$MEDIAMTX_CONTAINER" ] && docker_exists "$MEDIAMTX_CONTAINER"; then
    if docker_running "$MEDIAMTX_CONTAINER"; then
      ok "mediamtx 容器运行中 (${MEDIAMTX_CONTAINER})"
    else
      warn "mediamtx 容器未运行（未启用推流，不自动启动；需要时加 --push）"
    fi
  else
    warn "未启用推流（未指定 --push / --loop），跳过 mediamtx 检查"
  fi
fi

# ---------- 3. 视频推流 ----------
section "3/4 视频推流"
if [ "$DO_PUSH" = "1" ]; then
  RTSP_URL="rtsp://127.0.0.1:${RTSP_PORT}/${PATH_NAME}"
  ok "后台推流: $VIDEO -> $RTSP_URL (循环: $([ "$PUSH_LOOP" = "1" ] && echo 是 || echo 否))"
  # 循环开关通过环境变量传给推流脚本（也支持它自己的 --loop/--no-loop）
  CAMWATCH_PUSH_LOOP="$PUSH_LOOP" \
  "$APP_DIR/scripts/push_to_mediamtx.sh" "$VIDEO" "$PATH_NAME" "$RTSP_PORT" \
    > "$VIDEO_DIR/push.log" 2>&1 &
  PUSH_PID=$!
  if kill -0 "$PUSH_PID" 2>/dev/null; then
    ok "推流进程已启动 (PID $PUSH_PID)，日志: $VIDEO_DIR/push.log"
    # 等流真正可读再启动应用：mediamtx 在 ffmpeg 发布 path 之前会对 DESCRIBE 返回 404，
    # 应用 worker 这时候拉流会刷 "[rtsp @ ...] method DESCRIBE failed: 404"。
    # 探针探测期间的 ffmpeg 报错属正常重试，重定向掉，只在最终失败时输出。
    READY=0
    for i in $(seq 1 15); do
      if "$APP_DIR/scripts/probe_stream.sh" "$RTSP_URL" >/dev/null 2>&1; then
        ok "拉流验证通过：${RTSP_URL}（等待 ${i}s）"
        READY=1
        break
      fi
      kill -0 "$PUSH_PID" 2>/dev/null || break
      sleep 1
    done
    if [ "$READY" != "1" ]; then
      warn "拉流在 15s 内未就绪（应用仍会启动，worker 会自动重连）；可查看 $VIDEO_DIR/push.log"
      tail -6 "$VIDEO_DIR/push.log" >&2 || true
    fi
  else
    err "推流进程启动失败，查看日志: $VIDEO_DIR/push.log"
    tail -10 "$VIDEO_DIR/push.log" >&2 || true
    exit 1
  fi
elif [ "$MODE" = "stub" ]; then
  warn "跳过推流（演示模式）"
else
  warn "跳过推流（未指定 --push / --loop）"
fi

# ---------- 4. 应用服务 ----------
section "4/4 启动 camwatch 应用"
# D11：不再强制 --host 0.0.0.0，监听地址交给 .env 的 CAMWATCH_HOST
#（默认 127.0.0.1）。需要局域网访问时显式设置 CAMWATCH_HOST 并配置 CAMWATCH_API_TOKEN。
# 不用空数组传参：macOS 自带 bash 3.2 在 set -u 下展开 "${ARR[@]}" 会报 unbound variable。
if [ "$MODE" = "stub" ]; then
  export CAMWATCH_STUB=1
  export CAMWATCH_MQTT_ENABLED=0
  ok "演示模式：CAMWATCH_STUB=1，MQTT 关闭"
else
  unset CAMWATCH_STUB
  ok "真实模式：读取 .env 配置"
fi
PORT_DISPLAY="${PORT_OVERRIDE:-8080}"
echo ""
# 提示用 127.0.0.1 而非 localhost：本机 localhost 常优先解析到 IPv6 ::1，
# 而服务默认只监听 IPv4 127.0.0.1，浏览器连 ::1 失败且不回退时会显示"无法访问"。
# 必须用 http://（纯 HTTP 服务），用 https:// 会触发 uvicorn "Invalid HTTP request received"。
ok "一切就绪，打开管理界面： http://127.0.0.1:${PORT_DISPLAY}"
echo "  按 Ctrl+C 停止（会自动关闭推流）"
echo ""

# 前台运行应用；子进程方式以便 trap 在退出时清理推流
cd "$APP_DIR"
if [ -n "$PORT_OVERRIDE" ]; then
  "$APP_DIR/.venv/bin/python" -m camwatch.cli --port "$PORT_OVERRIDE" &
else
  "$APP_DIR/.venv/bin/python" -m camwatch.cli &
fi
APP_PID=$!
wait "$APP_PID" || true
