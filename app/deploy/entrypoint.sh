#!/usr/bin/env bash
# camwatch 容器入口：准备数据目录 → 等待 Ollama（可关）→ 自检 → 启动应用。
# 以 root 启动时先 chown /app/data 再 gosu 降权到 camwatch（bind 挂载权限友好）。
set -euo pipefail

if [ "$(id -u)" = "0" ]; then
  mkdir -p /app/data/evidence /app/data/known_faces /app/data/clips \
           /app/data/models /app/data/test_videos /app/data/recordings
  chown -R camwatch:camwatch /app/data 2>/dev/null || true
  exec gosu camwatch "$0" "$@"
fi

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$APP_DIR"

# 等 Ollama 就绪（compose 首次启动 ollama/拉模型可能较慢）；未就绪也继续，应用会显示降级
if [ "${CAMWATCH_WAIT_OLLAMA:-1}" = "1" ]; then
  VLM_BASE="${CAMWATCH_VLM_BASE_URL:-http://ollama:11434/v1}"
  VLM_HOST="${VLM_BASE%/v1}"
  for i in $(seq 1 60); do
    if python - "$VLM_HOST" <<'PY' 2>/dev/null
import sys, urllib.request
url = sys.argv[1].rstrip("/") + "/api/tags"
urllib.request.urlopen(url, timeout=1.5)
PY
    then
      echo "[entrypoint] Ollama 已就绪: $VLM_HOST (等待 $((i * 2))s)"
      break
    fi
    sleep 2
  done
fi

# 配置/依赖自检：失败不阻塞启动（首启可能还没拉模型，界面里仍可看到告警）
if [ "${CAMWATCH_ENTRYPOINT_CHECK:-1}" = "1" ]; then
  python -m camwatch.cli --check || true
fi

exec python -m camwatch.cli "$@"
