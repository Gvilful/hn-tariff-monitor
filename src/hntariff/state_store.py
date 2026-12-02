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
import json
import os

from . import config
from .publish import (
    PublishError,
    _api,
    _blob_sha,
    resolve_repo,
)

# 存到 state 分支的三份文件（相对 SNAPSHOT_DIR）
STATE_FILES = ("baseline.json", "history.json", "runs.json")

# 比对用的归一化字段：这些字段每轮必变但不影响「数据是否真的变了」
_VOLATILE = {
    "baseline.json": ("timestamp",),
}

# 本地记录「上次推上去的归一化 sha」，避免重复上传
_STATE_FILE = os.path.join(config.PROJECT_ROOT, "deploy", ".state_publish.json")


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
        sha = online.get(f"snapshots/{name}")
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
                    "error": f"snapshots/{name} 返回内容为空（blob {sha[:8]}）"}
        try:
            raw = base64.b64decode(b["content"], validate=False)
        except Exception as e:                            # noqa: BLE001
            return {"ok": False, "found": False, "files": got,
                    "error": f"snapshots/{name} 解码失败：{e}"}
        if not raw:
            return {"ok": False, "found": False, "files": got,
                    "error": f"snapshots/{name} 解出 0 字节（blob {sha[:8]}）"}
        # 关键文件做一次可解析性校验：宁可这里失败，也不要带着坏基线往下跑
        if name.endswith(".json"):
            try:
                json.loads(raw)
            except Exception as e:                        # noqa: BLE001
                return {"ok": False, "found": False, "files": got,
                        "error": f"snapshots/{name} 不是合法 JSON：{e}"}
        target = os.path.join(sdir, name)
        tmp = target + ".tmp"
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, target)
        got += 1

    if got == 0:
        # 分支存在但三份文件都缺：当成首次运行，下一轮会重新建基线
        if missing == len(STATE_FILES):
            return {"ok": True, "found": False, "files": 0, "error": ""}
        return {"ok": False, "found": False, "files": 0,
                "error": f"state 分支里缺少快照文件（缺 {missing}/{len(STATE_FILES)}）"}
    if missing:
        # 部分缺失：baseline 在就够比对，其余可重建，不算失败
        return {"ok": True, "found": True, "files": got,
                "error": f"部分文件缺失（{missing} 个），已按现有文件继续"}
    return {"ok": True, "found": True, "files": got, "error": ""}


# ----------------------------------------------------------------------
# 推送：把本地快照增量写回 state 分支
# ----------------------------------------------------------------------
def push(snapshot_dir: str | None = None, token: str | None = None) -> dict:
    """返回 {"ok", "files", "total", "commit", "skipped", "error"}"""
    tok = token or _token()
    if not tok:
        return {"ok": False, "files": 0, "total": 0, "commit": "",
                "skipped": False, "error": "未配置 GH_TOKEN"}

    sdir = snapshot_dir or config.SNAPSHOT_DIR
    branch = state_branch()

    try:
        repo, _owner = resolve_repo(tok)

        # 收集存在的状态文件
        files: list[tuple[str, bytes]] = []
        for name in STATE_FILES:
            full = os.path.join(sdir, name)
            if not os.path.isfile(full):
                continue
            with open(full, "rb") as f:
                blob = f.read()
            if blob:
                files.append((name, blob))
        if not files:
            return {"ok": False, "files": 0, "total": 0, "commit": "",
                    "skipped": False, "error": "本地没有任何快照可推送"}

        # 取分支当前状态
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
            rel = f"snapshots/{name}"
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
        return {"ok": False, "files": 0, "total": 0, "commit": "",
                "skipped": False, "error": str(e)}
    except Exception as e:                                # noqa: BLE001
        return {"ok": False, "files": 0, "total": 0, "commit": "",
                "skipped": False, "error": f"{type(e).__name__}: {e}"}


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "pull":
        print(json.dumps(pull(), ensure_ascii=False, indent=2))
    elif len(sys.argv) > 1 and sys.argv[1] == "push":
        print(json.dumps(push(), ensure_ascii=False, indent=2))
    else:
        print(__doc__)
