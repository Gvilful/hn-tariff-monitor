# -*- coding: utf-8 -*-
"""快照存储与版本管理。

每次抓取都把一整版资费存成快照：
  snapshots/
    baseline.json           当前基线（= 最近一次成功抓取的完整数据）
    history.json            变更历史（按时间倒序累积）
    runs.json               每轮抓取的运行记录（成功/失败、条数、错误）
    alert_state.json        告警去重状态（同类故障冷却、合并次数）
    versions/
      20261129-160000.json  每版快照留档，可回溯任意历史版本

比对规则见 diff.py：只有实质字段变化才产生 report。
抓取失败时**不覆盖 baseline**，保证基线永远是「完整可信的一版」。
"""
from __future__ import annotations

import json
import os
import shutil

from . import config


def _ensure_dirs():
    os.makedirs(config.SNAPSHOT_DIR, exist_ok=True)
    os.makedirs(os.path.join(config.SNAPSHOT_DIR, "versions"), exist_ok=True)


def _baseline_path() -> str:
    return os.path.join(config.SNAPSHOT_DIR, "baseline.json")


def _history_path() -> str:
    return os.path.join(config.SNAPSHOT_DIR, "history.json")


def _runs_path() -> str:
    return os.path.join(config.SNAPSHOT_DIR, "runs.json")


def _alert_path() -> str:
    return os.path.join(config.SNAPSHOT_DIR, "alert_state.json")


def load_json(path: str, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path: str, obj, compact: bool = False):
    _ensure_dirs()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        if compact:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        else:
            json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)  # 原子替换，避免写一半被读到


# ------------------------------------------------------------------
# 基线
# ------------------------------------------------------------------
def load_baseline():
    """读取基线快照；不存在返回 None（首次运行）"""
    return load_json(_baseline_path())


def save_baseline(data: dict):
    """保存一版完整快照为基线，同时留档到 versions/"""
    _ensure_dirs()
    save_json(_baseline_path(), data)
    ts = (data.get("timestamp") or "unknown").replace(" ", "-").replace(":", "")
    version_path = os.path.join(config.SNAPSHOT_DIR, "versions", f"{ts}.json")
    try:
        if not os.path.exists(version_path):
            shutil.copyfile(_baseline_path(), version_path)
    except Exception as e:
        print(f"[snapshot] 版本留档失败（不影响主流程）：{e}")
    _prune_versions()


def _prune_versions(keep: int = 120):
    """只保留最近 N 版快照，防止磁盘无限增长"""
    d = os.path.join(config.SNAPSHOT_DIR, "versions")
    try:
        files = sorted(f for f in os.listdir(d) if f.endswith(".json"))
        for f in files[:-keep]:
            os.remove(os.path.join(d, f))
    except Exception:
        pass


def list_versions() -> list:
    d = os.path.join(config.SNAPSHOT_DIR, "versions")
    try:
        return sorted(f for f in os.listdir(d) if f.endswith(".json"))
    except Exception:
        return []


# ------------------------------------------------------------------
# 变更历史
# ------------------------------------------------------------------
def load_history() -> list:
    return load_json(_history_path(), []) or []


def append_history(report: dict):
    """追加一条变更记录（列表头部=最新）"""
    hist = load_history()
    # 去掉不适合入库的大字段之外的都保留（前端要展示前后对比）
    rec = {
        "ts": report.get("ts"),
        "added": report.get("added") or [],
        "removed": report.get("removed") or [],
        "modified": [
            {"name": m.get("name"), "changed": m.get("changed") or []}
            for m in (report.get("modified") or [])
        ],
        "errors": report.get("errors") or [],
    }
    hist.insert(0, rec)
    hist = hist[: max(1, config.KEEP_HISTORY)]
    save_json(_history_path(), hist)
    return rec


def record_run(ok: bool, total: int, errors=None, note: str = ""):
    """记录每轮运行结果，站点上用来显示「最近一次抓取时间 + 状态」"""
    runs = load_json(_runs_path(), []) or []
    import datetime
    ts = datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=8))
    ).strftime("%Y-%m-%d %H:%M:%S")
    runs.insert(0, {
        "ts": ts,
        "ok": bool(ok),
        "total": int(total),
        "errors": list(errors or []),
        "note": note,
    })
    runs = runs[:200]
    save_json(_runs_path(), runs)
    return runs[0]


def last_run():
    runs = load_runs()
    return runs[0] if runs else None


def load_runs() -> list:
    """读取运行记录（列表头部=最新）。"""
    return load_json(_runs_path(), []) or []


def load_alert_state() -> dict:
    """读取告警去重状态；文件不存在或损坏时返回空字典。"""
    state = load_json(_alert_path(), {})
    return state if isinstance(state, dict) else {}


def save_alert_state(state: dict) -> None:
    """原子保存告警去重状态。"""
    save_json(_alert_path(), state or {})


def ensure_alert_state() -> None:
    """确保告警状态文件存在，便于 state 分支首次同步。"""
    if not os.path.isfile(_alert_path()):
        save_alert_state({})
