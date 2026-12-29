#!/usr/bin/env bash
# 依赖锁文件生成与漂移校验（D4.1）
#
# 唯一声明源：pyproject.toml（声明兼容范围 >=x,<y，不精确钉版，便于第三方插件共享依赖环境）
# 锁文件把解析结果固定为精确版本并带 hash，保证部署与 CI 的确定性（升级依赖用 --upgrade 重跑并提交锁）：
#   - requirements-dev.lock：核心依赖 + [dev] extras（开发/测试/CI，带 hash，跨平台 universal）
#   - requirements-runtime.lock：仅核心运行时依赖（不含 torch/ultralytics/insightface，带 hash）
#
# 用法（在 app/ 下）：
#   bash scripts/update_locks.sh            # 与 pyproject.toml 对齐并重新生成两份锁文件（已锁版本保持不变）
#   bash scripts/update_locks.sh --upgrade  # 同上，但忽略已锁版本，全部重新解析到最新兼容版本
#   bash scripts/update_locks.sh --check    # 校验已提交锁文件与 pyproject.toml 一致（CI 用）
set -euo pipefail
cd "$(dirname "$0")/.."

UV="${UV:-uv}"
PY_VERSION="${PY_VERSION:-3.11}"
CHECK=0
UPGRADE=0
if [ "${1:-}" = "--check" ]; then
  CHECK=1
elif [ "${1:-}" = "--upgrade" ]; then
  UPGRADE=1
elif [ $# -gt 0 ]; then
  echo "用法: $0 [--check|--upgrade]" >&2
  exit 2
fi

OUT_DIR="$(mktemp -d)"
trap 'rm -rf "$OUT_DIR"' EXIT

# 已提交的锁文件先拷到输出位置：uv pip compile 会把已存在的输出文件当作版本偏好，
# 未声明变更的包沿用已锁版本，避免上游发新版本就导致 --check 漂移（仅 --upgrade 才整体刷新）
seed_lock() {
  local name="$1"
  if [ "$UPGRADE" = "0" ] && [ -f "$name" ]; then
    cp "$name" "$OUT_DIR/$name"
  fi
}

compile_lock() {
  local name="$1"
  shift
  seed_lock "$name"
  local flags=()
  [ "$UPGRADE" = "1" ] && flags+=(--upgrade)
  "$UV" pip compile pyproject.toml "$@" \
    --universal \
    --python-version "$PY_VERSION" \
    --generate-hashes \
    --custom-compile-command "bash scripts/update_locks.sh" \
    ${flags[@]+"${flags[@]}"} \
    --quiet \
    --output-file "$OUT_DIR/$name"
}

compile_lock requirements-dev.lock --extra dev
compile_lock requirements-runtime.lock

if [ "$CHECK" = "1" ]; then
  status=0
  for name in requirements-dev.lock requirements-runtime.lock; do
    if ! diff -u "$name" "$OUT_DIR/$name"; then
      echo "锁文件 $name 与 pyproject.toml 不一致：请运行 bash scripts/update_locks.sh 后提交" >&2
      status=1
    fi
  done
  [ "$status" = "0" ] && echo "依赖锁文件与 pyproject.toml 一致"
  exit "$status"
fi

for name in requirements-dev.lock requirements-runtime.lock; do
  cp "$OUT_DIR/$name" "$name"
  echo "已更新 $name"
done
