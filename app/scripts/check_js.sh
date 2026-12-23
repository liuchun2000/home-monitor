#!/usr/bin/env bash
# 前端 ES module 语法校验（零依赖，CI 与本地共用）。
# 前端保持原生 ES module、不引入打包器；这里只做语法级把关，防止模块级拼写/括号错误漏进主分支。
# 用法：bash scripts/check_js.sh（需要 node；vendor 下第三方库跳过）
set -euo pipefail
cd "$(dirname "$0")/.."

if ! command -v node >/dev/null 2>&1; then
  echo "未找到 node，跳过前端语法检查" >&2
  exit 0
fi

count=0
failed=0
while IFS= read -r f; do
  count=$((count + 1))
  # 以 stdin + --input-type=module 方式校验：不依赖文件扩展名与 package.json 的 type 字段
  if ! node --input-type=module --check < "$f"; then
    echo "JS 语法错误: $f" >&2
    failed=$((failed + 1))
  fi
done < <(find camwatch/web/static -name '*.js' -not -path '*/vendor/*' | sort)

if [ "$failed" -gt 0 ]; then
  echo "前端语法检查失败: $failed/$count 个文件" >&2
  exit 1
fi
echo "前端语法检查通过: $count 个文件"
