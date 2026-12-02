#!/usr/bin/env bash
# 临时隧道守护 —— 让「重启换域名」不再悄悄搞坏邮件按钮
#
# 它解决的不是「域名永久固定」（那需要 Cloudflare 账号，见 README 第五节 A 案），
# 而是另一个更常见、更致命的问题：隧道悄悄重启后，deploy/site_url.txt 里
# 还留着旧域名，邮件里的按钮变成死链，而且没人知道。
#
# 做法：起隧道 → 从日志里解析出新域名 → 若与 site_url.txt 不同就写回并重建站点
#       → 隧道退出则按退避重启。
#
# 用法：
#   ./run.sh tunnel             前台运行（日志打到终端）
#   nohup ./run.sh tunnel &     后台运行
#
# 说明：这是「兜底可用」，不是「永久固定」。真正永久固定请用
#       scripts/publish_cloudflare_pages.sh（需 Cloudflare 账号）。
set -uo pipefail
cd "$(dirname "$0")/.."

CF="${CF_BIN:-../bin/cloudflared}"
PORT="${HN_SITE_PORT:-8899}"
LOG="${HN_TUNNEL_LOG:-/tmp/tunnel.log}"
URL_FILE="${HN_SITE_URL_FILE:-deploy/site_url.txt}"   # 可用环境变量指到别处，便于隔离测试
PY="python3"

[ -x "$CF" ] || { echo "找不到 cloudflared：$CF（可用 CF_BIN 指定）" >&2; exit 1; }

mkdir -p "$(dirname "$URL_FILE")"
: > "$LOG"

extract_url() {
  # 只取最后出现的那个 trycloudflare 域名（重启后日志会累积多个）
  grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOG" 2>/dev/null | tail -1
}

sync_url() {
  local url="$1"
  [ -n "$url" ] || return 0
  local old=""
  [ -f "$URL_FILE" ] && old=$(grep -vE '^\s*(#|$)' "$URL_FILE" | tail -1 | tr -d '[:space:]')
  if [ "$url" = "$old" ]; then
    return 0
  fi
  echo "[tunnel] 站点地址变化：${old:-（无）} → $url"
  cat > "$URL_FILE.tmp" <<EOF
# 站点公网地址（单一真相源）
# 优先级：环境变量 SITE_URL > 本文件 > config.json 的 site_url
# 部署脚本成功后会自动改写本文件；也可手动编辑。
# 只写地址本身，一行，# 开头为注释。
$url
EOF
  mv "$URL_FILE.tmp" "$URL_FILE"
  # 立刻重建站点数据，让页脚的地址与新域名同步
  PYTHONPATH=src $PY -m hntariff.main --build >/dev/null 2>&1 \
    && echo "[tunnel] 站点数据已按新地址重建" \
    || echo "[tunnel] 警告：站点数据重建失败，请手动 ./run.sh build"
}

backoff=2
while true; do
  echo "[tunnel] 启动隧道 → http://127.0.0.1:${PORT}"
  "$CF" tunnel --url "http://127.0.0.1:${PORT}" --no-autoupdate >>"$LOG" 2>&1 &
  CF_PID=$!

  # 最多等 60 秒拿到域名
  url=""
  for _ in $(seq 1 60); do
    sleep 1
    url=$(extract_url || true)
    [ -n "$url" ] && break
    kill -0 "$CF_PID" 2>/dev/null || break
  done

  if [ -n "$url" ]; then
    echo "[tunnel] 已连接：$url"
    sync_url "$url"
    backoff=2
  else
    echo "[tunnel] 60 秒内没拿到域名，$(($backoff))s 后重试" >&2
  fi

  wait "$CF_PID" 2>/dev/null
  echo "[tunnel] 隧道进程退出，$(($backoff))s 后重启（地址可能变化）" >&2
  sleep "$backoff"
  backoff=$(( backoff * 2 > 60 ? 60 : backoff * 2 ))
done
