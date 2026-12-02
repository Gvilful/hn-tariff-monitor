#!/usr/bin/env python3
"""站点地址健康检查 —— 确认 deploy/site_url.txt 里的地址真的能访问。

用途：
  ./run.sh checksite          检查地址是否可用，并做五项一致性核对
  ./run.sh checksite --fix    若发现地址死了，尝试从隧道日志里捞新地址并自动改回

退出码：0 = 正常，1 = 异常（便于脚本/cron 判断）
"""
from __future__ import annotations

import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from hntariff import config  # noqa: E402

TUNNEL_LOG = os.getenv("HN_TUNNEL_LOG", "/tmp/tunnel.log")
TRIAL = "https://[a-z0-9-]+\\.trycloudflare\\.com"
TIMEOUT = 20


def _ctx() -> ssl.SSLContext:
    return ssl.create_default_context()


def _get(url: str, retries: int = 3) -> tuple[int, bytes]:
    """GET 一个 URL，对**网络层抖动**重试。

    为什么需要：GitHub Pages 的 CDN 边缘节点偶发 `Connection reset by peer`，
    单次失败会把「站点好好的」误报成「地址不可用」，而这项检查的用途正是
    出事时报警 —— 误报几次就没人信它了。所以只对网络错误重试，
    4xx/5xx 这类真实响应不重试（那才是要报的问题）。
    """
    last: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers={
            "User-Agent": "hntariff-checksite/1.0",
            "Cache-Control": "no-cache",
        })
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT, context=_ctx()) as r:
                return r.status, r.read()
        except urllib.error.HTTPError:
            raise                      # 服务端真的回了错，不该重试
        except (urllib.error.URLError, ConnectionError, OSError) as e:
            last = e
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise last if last else RuntimeError("unknown")


def _urls_in_tunnel_log() -> list[str]:
    try:
        with open(TUNNEL_LOG, encoding="utf-8", errors="replace") as f:
            found = re.findall(TRIAL, f.read())
    except OSError:
        return []
    # 去重且保持出现顺序
    seen, out = set(), []
    for u in found:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _check_latest(url: str) -> dict:
    """拉 latest.json，返回核对结果"""
    info: dict = {}
    try:
        code, body = _get(url.rstrip("/") + "/data/latest.json")
        data = json.loads(body)
        info["http"] = code
        info["total"] = data.get("total")
        info["ok"] = (data.get("last_run") or {}).get("ok")
        info["updated"] = data.get("updated")
        info["site_url_in_data"] = data.get("site_url")
        info["history_count"] = data.get("history_count")
        info["reachable"] = True
    except Exception as e:
        info["reachable"] = False
        info["error"] = f"{type(e).__name__}: {e}"
    return info


def main() -> int:
    fix = "--fix" in sys.argv

    current = config.get_site_url()
    print("=" * 62)
    print("站点地址健康检查")
    print("=" * 62)
    print(f"  来源文件 : {config.SITE_URL_FILE}")
    print(f"  当前地址 : {current or '（未配置）'}")

    if not current:
        print("\n✗ 没有配置任何站点地址。")
        if fix:
            cands = _urls_in_tunnel_log()
            if cands:
                _write_site_url(cands[-1])
                print(f"  已从隧道日志恢复为：{cands[-1]}")
                return main()
        print("  请把地址写入 deploy/site_url.txt 或设置环境变量 SITE_URL")
        return 1

    # ---- 1. 地址可达性 ----
    info = _check_latest(current)
    if info.get("reachable"):
        print(f"\n✓ 可达：HTTP {info['http']}，{info['total']} 条资费，"
              f"抓取状态 {'正常' if info['ok'] else '异常'}，更新于 {info['updated']}")
    else:
        print(f"\n✗ 不可达：{info.get('error')}")

    # ---- 2. 数据里记录的 site_url 是否与文件一致（防换域名后忘了重建站点）----
    if info.get("reachable"):
        inner = (info.get("site_url_in_data") or "").rstrip("/")
        if inner and inner != current.rstrip("/"):
            print(f"! 站点数据里的地址仍是旧值：{inner}")
            print("  已在跑的任务发不了信，但站点数据没刷新。执行 ./run.sh build 即可同步。")
        else:
            print("✓ 站点数据里的地址与配置文件一致")

    # ---- 3. 隧道日志里最新地址是否与当前一致（仅临时隧道场景）----
    # 只有当当前地址本身就是 trycloudflare 临时域名时才检查这一项。
    # 一旦换成 GitHub Pages / Cloudflare Pages 这类永久地址，
    # 旧的隧道日志里必然还是过期的临时域名，再比对只会制造假警报。
    if re.fullmatch(TRIAL, current.rstrip("/")):
        cands = _urls_in_tunnel_log()
        if cands:
            newest = cands[-1]
            if newest.rstrip("/") != current.rstrip("/"):
                print(f"! 隧道日志里的最新地址是：{newest}")
                print(f"  与当前配置 {current} 不同 —— 说明隧道重启过，地址已变。")
                if fix:
                    _write_site_url(newest)
                    print("  已自动改回并重建站点数据。")
                    os.system("cd %s && PYTHONPATH=src python3 -m hntariff.main --build >/dev/null"
                              % _proj())
                    return 0
                print("  执行 ./run.sh checksite --fix 可自动修复")
            else:
                print("✓ 隧道日志地址与配置一致")
    else:
        print("✓ 当前是永久地址，无需比对隧道日志")

    # ---- 4. 数据新鲜度：监控进程是不是已经停了 ----
    # 这一项和「可达」是两回事：站点托管在 GitHub Pages，监控进程死了页面照样能打开，
    # 只是「最近一次抓取时间」停住不动。没有这项检查，进程静默退出就完全没人知道。
    stale = False
    if info.get("reachable") and info.get("updated"):
        try:
            import datetime as _dt
            g = _dt.datetime.strptime(str(info["updated"]), "%Y-%m-%d %H:%M:%S")
            age_h = (_dt.datetime.now() - g).total_seconds() / 3600.0
            limit = max(config.CHECK_INTERVAL_HOURS * 2.0, 2.0)
            if age_h > limit:
                stale = True
                print(f"⚠ 数据已 {age_h:.1f} 小时没更新（阈值 {limit:g} 小时 = 2 个检查周期）")
                print("  监控进程可能已停止。检查：ps -ef | grep \"[h]ntariff.main\"")
                print("  重启：setsid nohup ./run.sh loop > /tmp/monitor.log 2>&1 < /dev/null &")
            else:
                print(f"✓ 数据新鲜：{age_h:.1f} 小时前更新（阈值 {limit:g} 小时）")
        except Exception as e:                              # noqa: BLE001
            print(f"! 无法判断数据新鲜度：{type(e).__name__}: {e}")

    # ---- 5. 邮件模板里实际会渲染出的地址 ----
    try:
        from hntariff import notifier
        rendered = notifier._site_url()
        same = rendered.rstrip("/") == current.rstrip("/")
        # 地址一致还不够：站点打不开时邮件按钮同样是死链，不能画 ✓
        mark = "✓" if (same and info.get("reachable")) else "!"
        print(f"{mark} 邮件按钮将指向：{rendered or '（空，按钮不显示）'}")
        if same and not info.get("reachable"):
            print("  地址虽与配置一致，但站点当前打不开，收件人点了会失败。")
    except Exception as e:
        print(f"! 无法检查邮件模板：{e}")

    print()
    if info.get("reachable"):
        if stale:
            print("结论：站点可访问，但数据已过期 —— 监控进程很可能停了。")
            return 1
        print("结论：地址正常可用。")
        return 0
    print("结论：地址不可用，邮件里的按钮会失效。")
    if not fix:
        print("      执行 ./run.sh checksite --fix 尝试自动修复")
    return 1


def _proj() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _write_site_url(url: str) -> None:
    path = config.SITE_URL_FILE
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(
            "# 站点公网地址（单一真相源）\n"
            "# 优先级：环境变量 SITE_URL > 本文件 > config.json 的 site_url\n"
            "# 部署脚本成功后会自动改写本文件；也可手动编辑。\n"
            "# 只写地址本身，一行，# 开头为注释。\n"
            f"{url.rstrip('/')}\n"
        )
    os.replace(tmp, path)


if __name__ == "__main__":
    raise SystemExit(main())
