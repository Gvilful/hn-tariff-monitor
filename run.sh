#!/usr/bin/env bash
# 湖南移动资费监控 —— 常驻运行 / 单次运行
#   ./run.sh init     首次建基线（会发一封确认邮件）
#   ./run.sh once     抓取一次并比对
#   ./run.sh loop     常驻循环（默认，按 HN_CHECK_INTERVAL_HOURS 检查）
#   ./run.sh test     只发一封测试邮件
#   ./run.sh build    只重建站点数据
#   ./run.sh checksite 站点与数据健康检查（五项）
#   ./run.sh verify   用 jsdom 渲染线上站点，确认页面真能正常显示
set -euo pipefail
cd "$(dirname "$0")"

# 源站 TLS 需要 legacy renegotiation，必须在任何 ssl 初始化前注入
export OPENSSL_CONF="${OPENSSL_CONF:-$PWD/deploy/openssl_legacy.cnf}"
# 前置而不是兜底：若外部已设 PYTHONPATH，仍要保证 $PWD/src 在最前面
export PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUNBUFFERED=1   # 常驻模式下日志必须实时可读，否则 nohup 重定向看不到输出

# 凭据文件权限自检：.env 含授权码与 token，组/其他可读就告警（不阻断运行）
if [ -f .env ]; then
  _perm=$(stat -c '%a' .env 2>/dev/null || echo "")
  case "$_perm" in
    ""|600|400) ;;
    *) echo "[warn] .env 权限为 $_perm，建议收紧：chmod 600 .env" >&2 ;;
  esac
fi

MODE="${1:-loop}"
shift || true          # 其余参数原样透传（如 checksite --fix、publish 项目名）
case "$MODE" in
  init)  exec python3 -u -m hntariff.main --init ;;
  once)  exec python3 -u -m hntariff.main --once ;;
  loop)  exec python3 -u -m hntariff.main --loop ;;
  test)  exec python3 -u -m hntariff.main --test-mail ;;
  build) exec python3 -u -m hntariff.main --build ;;
  checksite) exec python3 -u scripts/checksite.py "$@" ;;
  verify)    exec node scripts/verify_live_site.js "$@" ;;
  publish)   exec bash scripts/publish_cloudflare_pages.sh "$@" ;;
  surge)     exec bash scripts/publish_surge.sh "$@" ;;
  ghpages)   exec bash scripts/publish_github_pages.sh "$@" ;;
  tunnel)    exec bash scripts/watch_tunnel.sh ;;
  keepalive)  exec bash scripts/keepalive.sh ;;
  activate-actions) exec bash scripts/activate_actions.sh ;;
  pushcode)  exec env PYTHONPATH="$PWD/src" python3 scripts/push_code.py "$@" ;;
  *)     echo "用法: $0 {init|once|loop|test|build|checksite|verify|publish|surge|ghpages|tunnel|keepalive|activate-actions|pushcode}"; exit 1 ;;
esac
