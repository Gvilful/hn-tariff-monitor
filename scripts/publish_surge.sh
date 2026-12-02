#!/usr/bin/env bash
# 发布 site/ 到 surge.sh —— 得到一个**永久不变**的地址
#
# 为什么把它和 Cloudflare Pages 并列：surge 的账号**全部在命令行里创建**，
# 没有网页端注册表单，登录即注册（email+password，或浏览器一键）。
# 代价是地址形式固定为 <名字>.surge.sh，不能自定义域名（免费版）。
#
# 用法：
#   ./run.sh surge                      # 自动用 hn-tariff-monitor-<短哈希>.surge.sh
#   ./run.sh surge my-name              # 指定域名前缀
#
# 前置：先完成一次认证（二选一，只有这一步需要本人）
#   npx surge login --browser           # 浏览器点一下，无需设密码
#   SURGE_LOGIN=you@x.com SURGE_TOKEN=xxx ./run.sh surge    # 或有 token 时
#
# 成功后自动把 https://<域名>.surge.sh 写入 deploy/site_url.txt 并重建站点数据。
set -uo pipefail
cd "$(dirname "$0")/.."

SITE_DIR="site"
URL_FILE="deploy/site_url.txt"

# bash 不自动读 .env
if [ -f .env ]; then
  while IFS= read -r line; do
    case "$line" in \#*|"") continue ;; esac
    key=${line%%=*}; val=${line#*=}; val=${val%%\#*}
    val=$(printf '%s' "$val" | sed -e 's/^["'"'"']//' -e 's/["'"'"']$//' -e 's/[[:space:]]*$//')
    [ -n "$key" ] && [ -z "${!key:-}" ] && export "$key=$val"
  done < .env
fi

[ -d "$SITE_DIR" ] || { echo "找不到 $SITE_DIR" >&2; exit 1; }

# 域名：未指定就用项目名 + 短哈希，避免与别人重名（surge 域名先到先得）
NAME="${1:-${SURGE_PROJECT:-}}"
if [ -z "$NAME" ]; then
  HASH=$(printf '%s' "$(hostname)$(date +%s)" | md5sum | cut -c1-6)
  NAME="hn-tariff-${HASH}"
fi
NAME=${NAME%.surge.sh}
DOMAIN="${NAME}.surge.sh"
URL="https://${DOMAIN}"

echo "=================================================="
echo "发布站点到 surge.sh"
echo "  域名 : $DOMAIN"
echo "  目录 : $SITE_DIR"
echo "=================================================="

# 未认证就给出最短路径
if ! npx surge whoami 2>/dev/null | grep -qi "@"; then
  cat >&2 <<'EOF'

尚未登录 surge。这一步需要本人操作（会创建账号并接受服务条款）。

最快的方式（无需设密码，浏览器点一下即可）：
    npx surge login --browser

它会打印一个链接和一个四位码，打开链接确认码一致并授权即可。
完成后重新执行：./run.sh surge

若你已经有 surge 账号，也可以直接用 token（无需交互）：
    SURGE_LOGIN=你的邮箱 SURGE_TOKEN=你的token ./run.sh surge
EOF
  exit 2
fi

echo "→ 上传 $SITE_DIR …"
# --project 指向站点目录；-d 指定域名。首次发布会上该域名即归你。
if ! npx surge "$SITE_DIR" "$DOMAIN" 2>&1 | tail -20; then
  echo "" >&2
  echo "发布失败。常见原因：" >&2
  echo "  · 域名已被占用 → 换一个：./run.sh surge 别的名字" >&2
  echo "  · 未认证       → npx surge login --browser" >&2
  exit 3
fi

# 等待生效并核对
echo "→ 等待地址生效：$URL"
ok=0
for i in $(seq 1 20); do
  code=$(python3 - "$URL/data/latest.json" <<'PY' 2>/dev/null || echo 000
import sys, urllib.request
try:
    with urllib.request.urlopen(sys.argv[1], timeout=8) as r:
        print(r.status)
except Exception:
    print("000")
PY
)
  [ "$code" = "200" ] && { ok=1; break; }
  sleep 2
done

if [ "$ok" = "1" ]; then
  echo "✓ 已发布并可访问"
else
  echo "! 已上传，但 40 秒内没探到 200（surge 首次分发可能要稍等）"
fi

cat > "$URL_FILE.tmp" <<EOF
# 站点公网地址（单一真相源）
# 优先级：环境变量 SITE_URL > 本文件 > config.json 的 site_url
# 部署脚本成功后会自动改写本文件；也可手动编辑。
# 只写地址本身，一行，# 开头为注释。
$URL
EOF
mv "$URL_FILE.tmp" "$URL_FILE"
echo "✓ 已写入 $URL_FILE"

PYTHONPATH=src python3 -m hntariff.main --build >/dev/null 2>&1 \
  && echo "✓ 站点数据已按新地址重建" \
  || echo "! 站点数据重建失败，请手动 ./run.sh build"

cat <<EOF

==================================================
永久地址：$URL
==================================================

域名 $DOMAIN 一旦发布就固定不变，重启设备/重启监控都不影响。
今后每次资费变化后重新执行 ./run.sh surge 即可更新内容，地址不变。

确认：
  ./run.sh checksite
  ./run.sh test
EOF
