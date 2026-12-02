#!/usr/bin/env bash
# 发布 site/ 到 Cloudflare Pages —— 得到一个**永久不变**的地址
#
# 为什么选 Cloudflare Pages：
#   - pages.dev 子域名一旦创建就永久固定，重启/重装都不变（这是本项目要解决的问题）
#   - 免费额度：无限带宽、每月 500 次部署，本项目一天最多几次，够用
#   - 纯静态、无需构建，直接上传 site/ 目录即可，和现有架构零冲突
#   - wrangler 已能通过 npx 运行，不需要额外安装
#
# 需要的两个凭据（只有你能提供，获取步骤见 README「需要你提供的」）：
#   CLOUDFLARE_API_TOKEN   权限：Account.Cloudflare Pages:Edit
#   CLOUDFLARE_ACCOUNT_ID  账号 ID（dashboard 右侧栏）
#
# 用法：
#   ./run.sh publish                      # 用环境变量里的凭据
#   ./run.sh publish my-project-name      # 指定项目名（默认 hn-tariff-monitor）
#
# 成功后自动把 https://<项目名>.pages.dev 写入 deploy/site_url.txt 并重建站点数据。
set -uo pipefail
cd "$(dirname "$0")/.."

PROJECT="${1:-${CF_PAGES_PROJECT:-hn-tariff-monitor}}"
BRANCH="${CF_PAGES_BRANCH:-main}"
SITE_DIR="site"
URL_FILE="deploy/site_url.txt"

# bash 不会自动读 .env，这里显式加载（只取 KEY=VALUE，忽略注释与行内注释）
if [ -f .env ]; then
  while IFS= read -r line; do
    case "$line" in
      \#*|"") continue ;;
    esac
    key=${line%%=*}
    val=${line#*=}
    # 去掉可能的引号与行尾注释
    val=${val%%\#*}
    val=$(printf '%s' "$val" | sed -e 's/^["'"'"']//' -e 's/["'"'"']$//' -e 's/[[:space:]]*$//')
    [ -n "$key" ] && [ -z "${!key:-}" ] && export "$key=$val"
  done < .env
fi

need() { [ -n "${!1:-}" ] || { echo "缺少环境变量：$1" >&2; return 1; }; }

echo "=================================================="
echo "发布站点到 Cloudflare Pages"
echo "  项目名 : $PROJECT"
echo "  目录   : $SITE_DIR"
echo "=================================================="

[ -d "$SITE_DIR" ] || { echo "找不到 $SITE_DIR" >&2; exit 1; }

if ! need CLOUDFLARE_API_TOKEN || ! need CLOUDFLARE_ACCOUNT_ID; then
  cat >&2 <<'EOF'

需要先准备两个凭据（只有账号持有人能拿到）：

  1. CLOUDFLARE_API_TOKEN
     打开 https://dash.cloudflare.com/profile/api-tokens
     → Create Token → 用「Custom token」
     → Permissions 选 Account / Cloudflare Pages / Edit
     → Account Resources 选你的账号
     → 创建后复制那串 token（只显示一次）

  2. CLOUDFLARE_ACCOUNT_ID
     打开 https://dash.cloudflare.com/ ，地址栏是
     https://dash.cloudflare.com/<这一串就是 account id>
     或者右侧栏「Account ID」

把两者写进项目根目录的 .env：
     CLOUDFLARE_API_TOKEN=你的token
     CLOUDFLARE_ACCOUNT_ID=你的account_id

然后重新执行：./run.sh publish
EOF
  exit 2
fi

# 确认项目存在，不存在就创建
echo "→ 检查项目是否存在…"
if ! npx --yes wrangler@3 pages project list 2>/dev/null | grep -qw "$PROJECT"; then
  echo "→ 项目不存在，创建：$PROJECT"
  if ! out=$(npx --yes wrangler@3 pages project create "$PROJECT" \
                --production-branch="$BRANCH" 2>&1); then
    printf '%s\n' "$out" >&2
    case "$out" in
      *7003*|*"object identifier is invalid"*|*10000*|*Authentication*|*"not authorized"*)
        echo "" >&2
        echo "↑ 这是**账号或 token 无效**，不是项目名冲突。" >&2
        echo "  请核对 CLOUDFLARE_ACCOUNT_ID 是否为 32 位十六进制（dash 地址栏那串），" >&2
        echo "  以及 CLOUDFLARE_API_TOKEN 是否具备 Account / Cloudflare Pages / Edit 权限。" >&2
        ;;
      *"already exists"*|*"already taken"*)
        echo "" >&2
        echo "↑ 项目名已被占用（可能你自己建过）。换个名字：./run.sh publish 别的名字" >&2
        ;;
    esac
    exit 3
  fi
fi

echo "→ 上传 $SITE_DIR …"
if ! npx --yes wrangler@3 pages deploy "$SITE_DIR" \
      --project-name="$PROJECT" --branch="$BRANCH" --commit-dirty=true; then
  echo "部署失败" >&2
  exit 4
fi

URL="https://${PROJECT}.pages.dev"

# 等首次生效（新项目通常十几秒内可达）
echo "→ 等待地址生效：$URL"
ok=0
for i in $(seq 1 30); do
  code=$(python3 - "$URL/data/latest.json" <<'PY' 2>/dev/null || echo 000
import sys, urllib.request
try:
    with urllib.request.urlopen(sys.argv[1], timeout=8) as r:
        print(r.status)
except Exception:
    print("000")
PY
)
  if [ "$code" = "200" ]; then ok=1; break; fi
  sleep 2
done

if [ "$ok" = "1" ]; then
  echo "✓ 已发布并可访问"
else
  echo "! 已上传，但 60 秒内没探到 200。可能需要再等一会儿，或到 Pages 面板看部署状态。"
fi

# 写回单一真相源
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

# 发布后的所有后续更新都用同一条命令，地址不变
cat <<EOF

==================================================
永久地址：$URL
==================================================

今后每次资费变化后，重新执行本命令即可更新站点内容，
地址 $URL 永远不变。

确认一下：
  ./run.sh checksite
  ./run.sh test          # 发一封测试邮件，按钮应指向上面这个地址
EOF
