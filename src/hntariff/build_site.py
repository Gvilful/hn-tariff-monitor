# -*- coding: utf-8 -*-
"""把快照与变更历史渲染成站点数据（site/data/*.json）。

前端只读三个文件：
  latest.json   概览：最近抓取时间、状态、总数、分类统计、来源、频率
  current.json  当前全量资费条目
  history.json  变更历史（按时间倒序，含变化前后对比）

数据保持紧凑格式，1600+ 条也能在手机上快速打开。
"""
from __future__ import annotations

import datetime
import json
import os

from . import config, snapshot


def _now() -> str:
    return datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=8))
    ).strftime("%Y-%m-%d %H:%M:%S")


def _dist(items) -> dict:
    """按「归属|资费类型」统计分布"""
    out: dict = {}
    for it in items or []:
        f = it.get("fields") or {}
        k = f"{f.get('归属') or '未知'}|{f.get('资费类型') or '未知'}"
        out[k] = out.get(k, 0) + 1
    return dict(sorted(out.items()))


def _stats(items) -> dict:
    personal = sum(1 for i in (items or [])
                   if (i.get("fields") or {}).get("归属") == "个人资费")
    enterprise = sum(1 for i in (items or [])
                     if (i.get("fields") or {}).get("归属") == "政企资费")
    return {
        "personal": personal,
        "enterprise": enterprise,
        "dist": _dist(items),
    }


def _write(path: str, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def build(data=None, last_run=None, report=None):
    """生成站点数据。

    data     : 本轮抓取结果（None 时用已存基线）
    last_run : 最近一次运行记录
    report   : 本轮变更报告（会被写进 history，调用方已 append 过则不重复）
    """
    baseline = data or snapshot.load_baseline() or {
        "timestamp": "", "items": [], "errors": [], "source": config.SOURCE_NAME,
    }
    items = baseline.get("items") or []
    ts = baseline.get("timestamp") or ""
    run = last_run if last_run is not None else snapshot.last_run()
    history = snapshot.load_history()

    latest = {
        "updated": ts,
        "generated_at": _now(),
        "source": config.SOURCE_NAME,
        "source_page": config.SOURCE_PAGE,
        "province": config.PROVINCE_NAME,
        "interval_hours": config.CHECK_INTERVAL_HOURS,
        "total": len(items),
        "stats": _stats(items),
        "last_run": {
            "ok": bool(run.get("ok")) if run else False,
            "at": (run or {}).get("ts") or ts,
            "error": (("；".join(run.get("errors") or [])) if run and run.get("errors") else None),
            "note": (run or {}).get("note") or "",
            "total": (run or {}).get("total", len(items)),
        },
        "sections": [{
            "section": "hunan",
            "name": config.PROVINCE_NAME,
            "total": len(items),
        }],
        "history_count": len(history),
        # 动态解析：站点地址来自 deploy/site_url.txt 或环境变量，
        # 换域名后重新 build 即可，不必重启进程
        "site_url": config.get_site_url(),
    }

    current = {
        "updated": ts,
        "source": config.SOURCE_NAME,
        "items": items,
    }

    _write(os.path.join(config.SITE_DATA_DIR, "latest.json"), latest)
    _write(os.path.join(config.SITE_DATA_DIR, "current.json"), current)
    _write(os.path.join(config.SITE_DATA_DIR, "history.json"), history)
    print(f"[build] 站点数据已生成：{len(items)} 条资费 / {len(history)} 条变更记录")
    return latest


if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    build()
