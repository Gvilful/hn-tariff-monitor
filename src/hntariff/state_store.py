# -*- coding: utf-8 -*-
"""把快照状态存进仓库的 state 分支，供 GitHub Actions 这类无状态环境使用。

**为什么需要这个模块**

常驻进程（`--loop`）靠本地 `snapshots/` 目录记住上一版资费。GitHub Actions
每次运行都是全新容器，这个目录不存在，于是：

  * 没有基线 → `run_once` 走「首次建立基线」分支 → 每轮都建新基线
  * 结果就是**永远比不出变化**、永远不发变更邮件

所以 Actions 跑之前必须先把基线捞下来，跑完再把新基线推回去。

**为什么用独立分支而不是 git 提交到 main**

  1. `snapshots/baseline.json` 约 2MB，提交进 main 会把代码仓撑大
  2. 状态文件每轮都可能变，混在源码提交里会让历史很难读
  3. 状态可以随时清空（删分支）而不影响代码与站点

**增量写入**

复用 publish.py 的做法：内容寻址 blob + 归一化 sha 比对，没变的文件复用
线上 blob 不重传。`baseline.json` 里 `timestamp` 每轮都变但前端不依赖它，
比对时抹掉，这样「资费没变」的轮次不会长期累积 2MB 的 blob。
"""
from __future__ import annotations

import base64
import time
import json
import os

from . import config
from .publish import (
    PublishError,
    _api,
    _blob_sha,
    resolve_repo,
)

# 存到 state 分支的文件：逻辑名 -> 本地相对 PROJECT_ROOT 的路径
#
# 为什么把 publish_state.json 也算进来：publish.py 用它记录「上次发布时各
# 文件的归一化 sha」，靠它跳过未变文件。runner 是全新容器，这个文件不存在
# 时增量判断失效，1.8MB 的 current.json 会整份重传——实测就是这么发生的。
STATE_MAP = {
    "baseline.json": "snapshots/baseline.json",
    "history.json": "snapshots/history.json",
    "runs.json": "snapshots/runs.json",
    "alert_state.json": "snapshots/alert_state.json",
    "publish_state.json": "deploy/.publish_state.json",
}
# 快照目录被 HN_SNAPSHOT_DIR 覆盖时，快照文件跟着走；publish_state 固定在 deploy/
SNAPSHOT_KEYS = ("baseline.json", "history.json", "runs.json", "alert_state.json")
STATE_FILES = tuple(STATE_MAP)

# 比对用的归一化字段：这些字段每轮必变但不影响「数据是否真的变了」
_VOLATILE = {
    "baseline.json": ("timestamp",),
}

# 本地记录「上次推上去的归一化 sha」，避免重复上传
_STATE_FILE = os.path.join(config.PROJECT_ROOT, "deploy", ".state_publish.json")


def _local_path(name: str, snapshot_dir: str) -> str:
    """逻辑名 -> 本地绝对路径。快照三件套跟着 snapshot_dir 走。"""
    if name in SNAPSHOT_KEYS:
        return os.path.join(snapshot_dir, name)
    return os.path.join(config.PROJECT_ROOT, STATE_MAP[name])


def state_branch() -> str:
    return (os.getenv("HN_STATE_BRANCH") or "state").strip()


def _norm(rel: str, blob: bytes) -> bytes:
    names = _VOLATILE.get(rel)
    if not names:
        return blob
    try:
        obj = json.loads(blob)
    except Exception:                                     # noqa: BLE001
        return blob
    if not isinstance(obj, dict):
        return blob
    for n in names:
        if n in obj:
            obj[n] = ""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _load_local_state() -> dict:
    try:
        with open(_STATE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:                                     # noqa: BLE001
        return {}


def _save_local_state(state: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_STATE_FILE), exist_ok=True)
        tmp = _STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=0, sort_keys=True)
        os.replace(tmp, _STATE_FILE)
    except Exception:                                     # noqa: BLE001
        pass


def _token() -> str:
    """优先用调用方给的 token（Actions 里是 GITHUB_TOKEN）。"""
    return (os.getenv("HN_STATE_TOKEN") or config.GH_TOKEN or "").strip()


# ----------------------------------------------------------------------
# 拉取：把 state 分支里的快照还原到本地 SNAPSHOT_DIR
# ----------------------------------------------------------------------
def pull(snapshot_dir: str | None = None, token: str | None = None) -> dict:
    """返回 {"ok", "found", "files", "error"}。

    * found=False 表示分支还不存在 —— 首次运行，正常，不是错误
    * ok=False 且 found=False 才是真失败（网络/权限），调用方应当中止本轮

    **不能用 Contents API**：它对超过 1MB 的文件不返回 `content` 字段
    （`baseline.json` 约 2MB），会静默拿到空内容，导致每轮都被当成
    「首次建立基线」、永远比不出变化。这里改走 Git Data API 的
    tree + blobs，单文件上限 100MB。
    """
    tok = token or _token()
    if not tok:
        return {"ok": False, "found": False, "files": 0,
                "error": "未配置 GH_TOKEN（state 分支读写需要它）"}

    sdir = snapshot_dir or config.SNAPSHOT_DIR
    branch = state_branch()
    os.makedirs(sdir, exist_ok=True)

    try:
        repo, _owner = resolve_repo(tok)
    except PublishError as e:
        return {"ok": False, "found": False, "files": 0, "error": str(e)}

    # 1) 取整棵树的 blob sha
    try:
        ref = _api("GET", f"/repos/{repo}/git/ref/heads/{branch}", tok)
        head = ref["object"]["sha"]
        tree = _api("GET", f"/repos/{repo}/git/trees/{head}?recursive=1", tok)
    except PublishError as e:
        if "→ 404" in str(e):
            return {"ok": True, "found": False, "files": 0, "error": ""}
        return {"ok": False, "found": False, "files": 0, "error": str(e)}

    online = {}
    for e in tree.get("tree", []):
        if e.get("type") == "blob":
            online[e["path"]] = e["sha"]

    got = 0
    missing = 0
    for name in STATE_FILES:
        sha = online.get(STATE_MAP[name])
        if not sha:
            missing += 1
            continue
        try:
            # blob 接口返回 {"content": base64, "encoding": "base64"}
            b = _api("GET", f"/repos/{repo}/git/blobs/{sha}", tok)
        except PublishError as e:
            return {"ok": False, "found": False, "files": got, "error": str(e)}
        if b.get("encoding") != "base64" or not b.get("content"):
            return {"ok": False, "found": False, "files": got,
                    "error": f"{STATE_MAP[name]} 返回内容为空（blob {sha[:8]}）"}
        try:
            raw = base64.b64decode(b["content"], validate=False)
        except Exception as e:                            # noqa: BLE001
            return {"ok": False, "found": False, "files": got,
                    "error": f"{STATE_MAP[name]} 解码失败：{e}"}
        if not raw:
            return {"ok": False, "found": False, "files": got,
                    "error": f"{STATE_MAP[name]} 解出 0 字节（blob {sha[:8]}）"}
        # 关键文件做一次可解析性校验：宁可这里失败，也不要带着坏基线往下跑
        if name.endswith(".json"):
            try:
                json.loads(raw)
            except Exception as e:                        # noqa: BLE001
                return {"ok": False, "found": False, "files": got,
                        "error": f"{STATE_MAP[name]} 不是合法 JSON：{e}"}
        target = _local_path(name, sdir)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        tmp = target + ".tmp"
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, target)
        got += 1

    # 只要 baseline 在就能比对，其余文件（runs/history/publish_state）
    # 缺了都能重建或退化为「多重传一次」，不算失败。
    if "baseline.json" not in {n for n in STATE_FILES if online.get(STATE_MAP[n])}:
        # 分支存在但没有 baseline：当成首次运行，本轮会重建基线
        return {"ok": True, "found": False, "files": got, "error": ""}
    if missing:
        lost = [n for n in STATE_FILES if not online.get(STATE_MAP[n])]
        return {"ok": True, "found": True, "files": got,
                "error": f"部分文件缺失（{', '.join(lost)}），已按现有文件继续"}
    return {"ok": True, "found": True, "files": got, "error": ""}


# ----------------------------------------------------------------------
# 推送：把本地快照增量写回 state 分支
# ----------------------------------------------------------------------
def _is_ref_conflict(err: Exception) -> bool:
    """是不是「ref 已被别人推进」这类可恢复冲突（422 not a fast forward）。

    只认这一类：其它 4xx（401/403/404）是配置或权限问题，重试多少次都一样，
    在 `_api` 层就已经按「4xx 不重试」直接抛出了，这里也不该兜。
    """
    msg = str(err)
    return "422" in msg and ("fast forward" in msg or "Update is not" in msg)


def push(snapshot_dir: str | None = None, token: str | None = None,
         _attempts: int = 3) -> dict:
    """返回 {"ok", "files", "total", "commit", "skipped", "error"}

    冲突处理：PATCH ref 时用 `force: False`（不覆盖别人），万一 state 分支
    被另一个进程/人在本轮读取之后推进了，GitHub 会回 422。这时不能简单重发
    —— 那样还是同一个旧 parent，永远 422。正确做法是**重新读一遍 ref**，
    基于新 parent 重新建 tree/commit 再 PATCH 一次。
    """
    tok = token or _token()
    if not tok:
        return {"ok": False, "files": 0, "total": 0, "commit": "",
                "skipped": False, "error": "未配置 GH_TOKEN"}

    sdir = snapshot_dir or config.SNAPSHOT_DIR
    branch = state_branch()

    # 收集存在的状态文件（每次尝试都重新读，冲突重试时要反映最新本地内容）
    def _collect() -> list[tuple[str, bytes]]:
        files: list[tuple[str, bytes]] = []
        for name in STATE_FILES:
            full = _local_path(name, sdir)
            if not os.path.isfile(full):
                continue
            with open(full, "rb") as f:
                blob = f.read()
            if blob:
                files.append((name, blob))
        return files

    last_err = ""
    for attempt in range(1, _attempts + 1):
        try:
            repo, _owner = resolve_repo(tok)
            files = _collect()
            if not files:
                return {"ok": False, "files": 0, "total": 0, "commit": "",
                        "skipped": False, "error": "本地没有任何快照可推送"}

            # 取分支当前状态（冲突重试时这一步会拿到新 parent，从而基于最新基准重建）
            parents: list[str] = []
            old_map: dict[str, str] = {}
            try:
                ref = _api("GET", f"/repos/{repo}/git/ref/heads/{branch}", tok)
                parents = [ref["object"]["sha"]]
                base = _api("GET", f"/repos/{repo}/git/trees/{parents[0]}?recursive=1", tok)
                for e in base.get("tree", []):
                    if e.get("type") == "blob":
                        old_map[e["path"]] = e["sha"]
            except PublishError:
                pass                      # 分支不存在 -> 首次推送

            state = _load_local_state()
            tree = []
            changed = 0
            for name, blob in files:
                rel = STATE_MAP[name]
                nsha = _blob_sha(_norm(name, blob))
                rsha = _blob_sha(blob)
                if old_map.get(rel) == rsha:
                    tree.append({"path": rel, "mode": "100644", "type": "blob", "sha": rsha})
                    state[name] = nsha
                    continue
                if old_map.get(rel) and state.get(name) == nsha:
                    # 字节变了但实质内容没变（只有 timestamp 在动）-> 复用线上 blob
                    tree.append({"path": rel, "mode": "100644", "type": "blob",
                                 "sha": old_map[rel]})
                    continue
                b = _api("POST", f"/repos/{repo}/git/blobs", tok,
                         {"content": base64.b64encode(blob).decode("ascii"),
                          "encoding": "base64"})
                tree.append({"path": rel, "mode": "100644", "type": "blob", "sha": b["sha"]})
                state[name] = nsha
                changed += 1

            if parents and changed == 0 and len(tree) == len(old_map):
                _save_local_state(state)
                return {"ok": True, "files": 0, "total": len(tree), "commit": "",
                        "skipped": True, "error": ""}

            # 有 parent 时用 base_tree 增量叠加，没有就是全新树
            tree_body: dict = {"tree": tree}
            if parents:
                tree_body["base_tree"] = parents[0]
            t = _api("POST", f"/repos/{repo}/git/trees", tok, tree_body)

            msg = os.getenv("HN_STATE_COMMIT_MSG") or "更新监控状态"
            commit = _api("POST", f"/repos/{repo}/git/commits", tok, {
                "message": msg,
                "tree": t["sha"],
                "parents": parents,
            })

            if parents:
                _api("PATCH", f"/repos/{repo}/git/refs/heads/{branch}", tok,
                     {"sha": commit["sha"], "force": False})
            else:
                _api("POST", f"/repos/{repo}/git/refs", tok,
                     {"ref": f"refs/heads/{branch}", "sha": commit["sha"]})

            _save_local_state(state)
            return {"ok": True, "files": changed, "total": len(tree),
                    "commit": commit["sha"][:10], "skipped": False, "error": ""}
        except PublishError as e:
            if _is_ref_conflict(e) and attempt < _attempts:
                print(f"[state] 回写冲突（ref 已被推进），重新读取基准后重试 "
                      f"{attempt}/{_attempts - 1}：{e}")
                time.sleep(2 * attempt)   # 轻微退避，减少再次撞车
                continue
            last_err = str(e)
            break
        except Exception as e:                                # noqa: BLE001
            last_err = f"{type(e).__name__}: {e}"
            break
    return {"ok": False, "files": 0, "total": 0, "commit": "",
            "skipped": False, "error": last_err or "未知原因"}


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "pull":
        print(json.dumps(pull(), ensure_ascii=False, indent=2))
    elif len(sys.argv) > 1 and sys.argv[1] == "push":
        print(json.dumps(push(), ensure_ascii=False, indent=2))
    else:
        print(__doc__)
