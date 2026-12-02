#!/usr/bin/env bash
# 把 deploy/actions/monitor.yml 装到 .github/workflows/monitor.yml。
#
# 为什么需要这一步：推 `.github/workflows/` 下的文件，GitHub 强制要求 token
# 具备 `workflows: write`（响应头会写 `contents=write,workflows=write`）。
# 现有 token 没有这一项，直接推会 403。所以工作流先放在 `deploy/actions/`
# 下（同一份内容，不受该限制），等 token 补上权限后执行本脚本一次即可就位。
#
# 用法：
#   ./run.sh activate-actions
# 需要：.env 里的 GH_TOKEN 具备 workflows=write
set -uo pipefail
cd "$(dirname "$0")/.."

SRC="deploy/actions/monitor.yml"
DST=".github/workflows/monitor.yml"

if [ ! -f "$SRC" ]; then
  echo "✗ 找不到 $SRC"
  exit 1
fi

# 本地文件一致不代表仓库里也有：之前这里直接 exit 0，
# 结果首次执行时明明「内容一致」却什么都没推上去。
if [ -f "$DST" ] && cmp -s "$SRC" "$DST"; then
  echo "✓ $DST 本地已就位，内容一致（下面确认仓库里是否也有）"
else
  mkdir -p .github/workflows
  cp "$SRC" "$DST"
  echo "已复制到 $DST"
fi

echo
echo "推送到仓库…"
PYTHONPATH=src python3 scripts/push_code.py 2>&1 | tail -6
rc=${PIPESTATUS[0]}
if [ "$rc" -ne 0 ]; then
  echo
  echo "✗ 推送失败。若错误是 403 且响应头含 workflows=write，"
  echo "  说明 token 仍缺 Workflows 权限："
  echo "    GitHub → Settings → Developer settings → Personal access tokens"
  echo "    → 该 token → Permissions → Repository permissions → Workflows"
  echo "    → 改为 Read and write，然后重跑本脚本。"
  exit "$rc"
fi

echo
echo "✓ 已就位。到仓库 Actions 页面手动点一次 Run workflow 验证："
echo "  https://github.com/Gvilful/hn-tariff-monitor/actions/workflows/monitor.yml"
