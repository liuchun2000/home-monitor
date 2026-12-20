#!/usr/bin/env bash
# 一键启动/停止视频推流（模拟监控摄像头），不影响 camwatch 应用与容器。
# 独立于 start_all.sh：即使 start_all.sh 默认不推流，本脚本仍可随时 start/stop 推流。
#
# 用法：
#   ./scripts/push_ctl.sh             # 无参数：toggle（在跑就停，没跑就启动）
#   ./scripts/push_ctl.sh start       # 启动推流
#   ./scripts/push_ctl.sh stop        # 停止推流
#   ./scripts/push_ctl.sh status      # 查看状态（含拉流实测）
#   ./scripts/push_ctl.sh restart     # 重启推流
#
# 可通过环境变量覆盖：PUSH_VIDEO / PUSH_PATH / PUSH_RTSP_PORT / PUSH_LOOP
#   PUSH_VIDEO=fall_mix_input.mp4 PUSH_PATH=cam2 ./scripts/push_ctl.sh start
#   PUSH_LOOP=1 ./scripts/push_ctl.sh restart    # 循环重播（默认只播一遍）
#   PUSH_VIDEO=/path/a.mp4 PUSH_PATH=cam2 ./scripts/push_ctl.sh start
# PUSH_VIDEO 支持纯文件名（在统一视频目录下查找）或含 / 的路径（原样使用）
#
# PID 文件与日志统一放在视频目录，便于管理。

set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# 视频目录：CAMWATCH_VIDEO_DIR（环境变量/.env）优先，默认 app/data/test_videos
if [ -z "${CAMWATCH_VIDEO_DIR:-}" ] && [ -f "$APP_DIR/.env" ]; then
  _vdir="$(grep -E '^CAMWATCH_VIDEO_DIR=' "$APP_DIR/.env" | tail -1 | cut -d= -f2- || true)"
  _vdir="${_vdir%\"}"; _vdir="${_vdir#\"}"; _vdir="${_vdir%\'}"; _vdir="${_vdir#\'}"
  [ -n "$_vdir" ] && CAMWATCH_VIDEO_DIR="$_vdir"
fi
VIDEO_DIR="${CAMWATCH_VIDEO_DIR:-$APP_DIR/data/test_videos}"
mkdir -p "$VIDEO_DIR" 2>/dev/null || true
resolve_video() {
  case "$1" in
    */*) printf '%s' "$1" ;;
    *)   printf '%s/%s' "$VIDEO_DIR" "$1" ;;
  esac
}
# 默认用 fall_mix_input.mp4：人物占画面够大，摔倒规则能真触发。
# fall_mix_demo.mp4 里倒地的人置信只有 0.06（阈值 0.35），推它等于"演示永远安静"。
VIDEO="$(resolve_video "${PUSH_VIDEO:-fall_mix_input.mp4}")"
# 循环开关：PUSH_LOOP / CAMWATCH_PUSH_LOOP，默认 0（只播一遍）；1/true/yes/on 打开循环
PUSH_LOOP="${PUSH_LOOP:-${CAMWATCH_PUSH_LOOP:-0}}"
case "$(printf '%s' "$PUSH_LOOP" | tr '[:upper:]' '[:lower:]')" in
  0|false|no|off) PUSH_LOOP=0 ;;
  *)              PUSH_LOOP=1 ;;
esac
PATH_NAME="${PUSH_PATH:-cam_front_door}"
RTSP_PORT="${PUSH_RTSP_PORT:-58554}"
RTSP_URL="rtsp://127.0.0.1:${RTSP_PORT}/${PATH_NAME}"
PID_FILE="${VIDEO_DIR}/push.pid"
LOG_FILE="${VIDEO_DIR}/push.log"

C_OK=$'\033[32m'; C_WARN=$'\033[33m'; C_ERR=$'\033[31m'; C_OFF=$'\033[0m'
ok()   { echo "${C_OK}[OK]${C_OFF} $*"; }
warn() { echo "${C_WARN}[!]${C_OFF} $*"; }
err()  { echo "${C_ERR}[ERR]${C_OFF} $*" >&2; }

# 找到所有推流 ffmpeg 的 PID。
# 本环境 ps 被禁用，故方案：PID 文件为主（精确，绝不误杀用户其它 ffmpeg）；
# 仅当 PID 文件缺失/失效时，才用 pgrep -x ffmpeg 兜底（用于手动启动 push_to_mediamtx.sh 的场景）。
# 输出：每行一个 PID；无匹配时返回 1。
find_pids() {
  local out=""
  # 1) PID 文件记录的本脚本启动的推流（push_to_mediamtx.sh exec ffmpeg，PID 不变）
  if [ -f "$PID_FILE" ]; then
    local fp
    fp="$(cat "$PID_FILE" 2>/dev/null | tr -d '[:space:]' || true)"
    if [ -n "$fp" ] && kill -0 "$fp" 2>/dev/null; then
      out="${out}${fp}"$'\n'
      printf '%s' "$out" | sed '/^$/d'
      return 0
    fi
  fi
  # 2) 兜底：仅当没有有效 PID 文件时，才按精确进程名 ffmpeg 查找
  local p
  for p in $(pgrep -x ffmpeg 2>/dev/null || true); do
    out="${out}${p}"$'\n'
  done
  [ -n "$out" ] || return 1
  printf '%s' "$out" | sed '/^$/d'
}

# 取第一个推流 PID（供 status/start 判断用）
find_pid() {
  local pids
  pids="$(find_pids)" || return 1
  echo "$pids" | head -1
}

do_start() {
  if PID="$(find_pid)"; then
    ok "推流已在运行 (PID $PID)，无需重复启动"
    return 0
  fi
  [ -f "$VIDEO" ] || { err "视频不存在: $VIDEO"; exit 1; }
  command -v ffmpeg >/dev/null 2>&1 || { err "缺少 ffmpeg"; exit 1; }

  CAMWATCH_PUSH_LOOP="$PUSH_LOOP" \
  nohup "$APP_DIR/scripts/push_to_mediamtx.sh" "$VIDEO" "$PATH_NAME" "$RTSP_PORT" \
    > "$LOG_FILE" 2>&1 &
  local pid=$!
  echo "$pid" > "$PID_FILE"
  sleep 3
  if kill -0 "$pid" 2>/dev/null; then
    ok "推流已启动 (PID $pid)"
    echo "  源视频: $VIDEO (循环: $([ "$PUSH_LOOP" = "1" ] && echo 是 || echo 否))"
    echo "  目标:   $RTSP_URL"
    echo "  日志:   $LOG_FILE"
    # 拉流验证（非致命）
    if "$APP_DIR/scripts/probe_stream.sh" "$RTSP_URL" >/dev/null 2>&1; then
      ok "拉流验证通过"
    else
      warn "拉流暂未成功（流可能仍在建立），稍后可 ./scripts/push_ctl.sh status 复查"
    fi
  else
    err "推流启动失败，查看日志: $LOG_FILE"
    tail -8 "$LOG_FILE" >&2 || true
    rm -f "$PID_FILE"
    exit 1
  fi
}

do_stop() {
  local pids
  if ! pids="$(find_pids)"; then
    warn "没有发现运行中的推流进程"
    rm -f "$PID_FILE"
    return 0
  fi
  # 停掉所有匹配的推流 ffmpeg，以及可能残留的推流脚本进程
  pkill -f "push_to_mediamtx.sh" 2>/dev/null || true
  echo "$pids" | while read -r p; do
    [ -n "$p" ] && kill "$p" 2>/dev/null || true
  done
  sleep 1
  # 二次确认，仍未退出的强杀
  local remain
  remain="$(find_pids || true)"
  if [ -n "$remain" ]; then
    echo "$remain" | while read -r p; do
      [ -n "$p" ] && kill -9 "$p" 2>/dev/null || true
    done
  fi
  rm -f "$PID_FILE"
  ok "推流已停止（清理 PID: $(echo $pids | tr '\n' ' '))"
}

do_status() {
  local pids
  if pids="$(find_pids)"; then
    local n
    n="$(echo "$pids" | wc -l | xargs)"
    ok "推流运行中：共 ${n} 个进程（PID: $(echo $pids | tr '\n' ' ')）"
    echo "  目标: $RTSP_URL"
    echo "--- 拉流实测 ---"
    "$APP_DIR/scripts/probe_stream.sh" "$RTSP_URL" 2>&1 | tail -3 || warn "拉流失败"
  else
    warn "推流未运行"
  fi
}

ACTION="${1:-toggle}"
case "$ACTION" in
  start)   do_start ;;
  stop)    do_stop ;;
  status)  do_status ;;
  restart) do_stop; do_start ;;
  toggle)
    if find_pid >/dev/null; then
      warn "检测到推流正在运行，执行停止"
      do_stop
    else
      do_start
    fi
    ;;
  -h|--help)
    sed -n '2,/^set -euo/p' "$0" | sed 's/^# \{0,1\}//' | sed '$d'
    ;;
  *)
    err "未知操作: ${ACTION}（可用: start|stop|status|restart|toggle）"; exit 1 ;;
esac
