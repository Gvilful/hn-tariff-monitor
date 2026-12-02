#!/usr/bin/env bash
# 常驻监控守护：loop 进程意外退出时自动拉起。
#
# 只解决「进程崩溃/被 kill」这一类静默停更；**设备重启后本脚本与 loop 一起消失**，
# 重启后需要手动执行（README 634 行同款命令）：
#   setsid nohup ./run.sh loop > logs/monitor.log 2>&1 < /dev/null &
#   setsid nohup ./run.sh keepalive > logs/keepalive.log 2>&1 < /dev/null &
set -uo pipefail
cd "$(dirname "$0")/.."
mkdir -p logs

while true; do
  if ! pgrep -f 'hntariff[.]main --loop' >/dev/null 2>&1; then
    echo "[$(date '+%F %T')] loop 进程不在，自动拉起" >> logs/keepalive.log
    setsid nohup ./run.sh loop >> logs/monitor.log 2>&1 < /dev/null &
    sleep 20   # 给新进程一点启动时间，避免误判连拉
  fi
  sleep 600
done
