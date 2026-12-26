# -*- coding: utf-8 -*-
"""把监控程序源码推到仓库 main 分支，供 GitHub Actions 检出运行。

为什么单独写这个而不是用 git 命令：
  本机没有配置 git 凭据（也没有 ssh），而 token 已经在 .env 里，
  直接用 Git Data API 推送最省事，也不用在磁盘上留一份 git 仓库。

安全边界（这几条是硬约束，改动前先想清楚）：
  * `.env` 永不推送 —— 它含 SMTP 授权码与 GH_TOKEN
  * `snapshots/` 永不推送 —— 走 state 分支，不混进源码历史
  * `site/data/` 永不推送 —— 走 gh-pages 分支
  * 推送前逐文件扫一遍真实凭据，命中就中止

用法：
    PYTHONPATH=src python3 scripts/push_code.py [--dry-run]
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
API = os.getenv("GH_API_BASE", "https://api.github.com")
BRANCH = os.getenv("HN_CODE_BRANCH", "main")
TIMEOUT = 60

# 明确排除的目录与文件（相对 ROOT）
EXCLUDE_DIRS = {
    ".git", "__pycache__", "snapshots", "logs", ".tmp", "node_modules",
}
# 多段路径的排除（按段匹配覆盖不到，需要整段前缀比对）
EXCLUDE_PREFIX_DIRS = (
    "site/data",            # 站点数据走 gh-pages 分支，不进源码
    "deploy/samples",       # 自检产出的邮件样本，每次跑自检都会重写，属运行产物
)
# 推 workflow 文件需要 token 具备 workflows=write；没有时用 HN_SKIP_WORKFLOW=1
# 跳过它，先把其余源码推上去（Actions 本身也就跑不起来，两件事互不影响）。
if os.getenv("HN_SKIP_WORKFLOW", "").strip() in ("1", "true", "yes"):
    EXCLUDE_PREFIX_DIRS = EXCLUDE_PREFIX_DIRS + (".github",)
EXCLUDE_FILES = {
    ".env", ".env.local", ".env.bak",
    "deploy/.publish_state.json", "deploy/.publish_state.json.tmp",
    "deploy/.state_publish.json", "deploy/.state_publish.json.tmp",
    "deploy/site_url.bak",
}
EXCLUDE_PREFIX = (".env.", "*.bak")
# 但模板文件要保留
KEEP_ALWAYS = {".env.example"}

TEXT_EXT = (".py", ".sh", ".js", ".json", ".md", ".yml", ".yaml",
            ".txt", ".cnf", ".html", ".css", ".gitignore")

# 凭据扫描：命中任何一条就中止推送
SECRET_PATTERNS = [
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "fine-grained token"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"), "classic token"),
    (re.compile(r"\b\d{9,11}@qq\.com\b"), "真实 QQ 邮箱"),
]


class PushError(RuntimeError):
    pass


def _api(method: str, path: str, token: str, body: dict | None = None) -> dict:
    url = API + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("User-Agent", "hn-tariff-monitor")
    req.add_header("Accept", "application/vnd.github+json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            raw = r.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")[:400]
        perms = e.headers.get("x-accepted-github-permissions") or ""
        raise PushError(f"{method} {path} → {e.code} {raw}"
                        + (f" || 需要权限={perms}" if perms else "")) from None
    except urllib.error.URLError as e:
        raise PushError(f"{method} {path} → 网络错误 {e.reason}") from None


def _blob_sha(blob: bytes) -> str:
    h = hashlib.sha1()
    h.update(b"blob %d\x00" % len(blob))
    h.update(blob)
    return h.hexdigest()


def _excluded(rel: str) -> bool:
    parts = rel.split("/")
    name = parts[-1]
    if rel in KEEP_ALWAYS or name in KEEP_ALWAYS:
        return False
    if rel in EXCLUDE_FILES or name in EXCLUDE_FILES:
        return True
    # 按路径段判断，不能用 startswith：`src/hntariff/__pycache__`
    # 并不以 `__pycache__` 开头，用前缀匹配会漏掉
    for seg in parts[:-1]:
        if seg in EXCLUDE_DIRS:
            return True
    for pre in EXCLUDE_PREFIX_DIRS:
        if rel == pre or rel.startswith(pre + "/"):
            return True
    for pre in EXCLUDE_PREFIX:
        if pre.startswith("*"):
            if name.endswith(pre[1:]):
                return True
        elif name.startswith(pre):
            return True
    return False


def _collect() -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    for root, dirs, files in os.walk(ROOT):
        rel_root = os.path.relpath(root, ROOT).replace(os.sep, "/")
        if rel_root == ".":
            rel_root = ""
        dirs[:] = sorted(
            d for d in dirs
            if not _excluded(f"{rel_root}/{d}".lstrip("/"))
        )
        for name in sorted(files):
            rel = f"{rel_root}/{name}".lstrip("/")
            if _excluded(rel):
                continue
            full = os.path.join(root, name)
            try:
                with open(full, "rb") as f:
                    blob = f.read()
            except OSError as e:
                print(f"  [跳过] {rel}：{e}")
                continue
            if not blob:
                continue
            out.append((rel, blob))
    return out


def _scan(files: list[tuple[str, bytes]]) -> list[str]:
    hits = []
    for rel, blob in files:
        if not rel.endswith(TEXT_EXT) and rel != ".gitignore":
            continue
        try:
            text = blob.decode("utf-8")
        except UnicodeDecodeError:
            continue
        for pat, label in SECRET_PATTERNS:
            m = pat.search(text)
            if m:
                hits.append(f"{rel} 含{label}：{m.group(0)[:12]}…")
    return hits


def main() -> int:
    dry = "--dry-run" in sys.argv

    token = (os.getenv("GH_TOKEN") or "").strip()
    if not token:
        # 从 .env 读（本机运行时的常规路径）
        envp = os.path.join(ROOT, ".env")
        if os.path.isfile(envp):
            for line in open(envp, encoding="utf-8"):
                line = line.strip()
                if line.startswith("GH_TOKEN="):
                    token = line.split("=", 1)[1].strip().strip("'\"")
                    break
    if not token:
        print("✗ 没有 GH_TOKEN，无法推送")
        return 2

    files = _collect()
    print(f"待推送 {len(files)} 个文件：")
    for rel, blob in files:
        print(f"  {len(blob):>8}  {rel}")

    hits = _scan(files)
    if hits:
        print("\n✗ 凭据扫描命中，已中止：")
        for h in hits:
            print("   " + h)
        return 3
    print("\n✓ 凭据扫描通过（无 token / 授权码 / 真实邮箱）")

    if dry:
        print("\n--dry-run：不实际推送")
        return 0

    try:
        me = _api("GET", "/user", token)
        user = me.get("login") or ""
        repo = (os.getenv("GH_REPO") or f"{user}/hn-tariff-monitor").strip()
        print(f"\n目标仓库：{repo}  分支：{BRANCH}")

        parents: list[str] = []
        old_map: dict[str, str] = {}
        try:
            ref = _api("GET", f"/repos/{repo}/git/ref/heads/{BRANCH}", token)
            parents = [ref["object"]["sha"]]
            base = _api("GET", f"/repos/{repo}/git/trees/{parents[0]}?recursive=1", token)
            for e in base.get("tree", []):
                if e.get("type") == "blob":
                    old_map[e["path"]] = e["sha"]
            print(f"  当前分支有 {len(old_map)} 个文件")
        except PushError as e:
            if "→ 404" in str(e):
                print("  分支不存在，将新建")
            else:
                raise

        tree = []
        changed = 0
        for rel, blob in files:
            sha = _blob_sha(blob)
            if old_map.get(rel) == sha:
                tree.append({"path": rel, "mode": "100644", "type": "blob", "sha": sha})
                continue
            if rel.endswith(TEXT_EXT) or rel == ".gitignore":
                content, enc = blob.decode("utf-8", "replace"), "utf-8"
            else:
                content, enc = base64.b64encode(blob).decode("ascii"), "base64"
            b = _api("POST", f"/repos/{repo}/git/blobs", token,
                     {"content": content, "encoding": enc})
            tree.append({"path": rel, "mode": "100644", "type": "blob", "sha": b["sha"]})
            changed += 1
            print(f"  上传 {rel}")

        # 已删除的文件要从树上移除：用 base_tree 时需显式 null 掉
        removed = sorted(set(old_map) - {r for r, _ in files})
        for rel in removed:
            # 只清理本项目负责的路径，README 等手工文件不动
            if rel.startswith(("src/", "scripts/", "deploy/")) or rel in (
                "run.sh", "requirements.txt", "config.json", "config.example.json",
                ".gitignore", ".env.example",
            ):
                tree.append({"path": rel, "mode": "100644", "type": "blob", "sha": None})
                print(f"  删除 {rel}")

        if parents and changed == 0 and not removed:
            print("\n✓ 源码无变化，未产生提交")
            return 0

        body: dict = {"tree": tree}
        if parents:
            body["base_tree"] = parents[0]
        t = _api("POST", f"/repos/{repo}/git/trees", token, body)

        commit = _api("POST", f"/repos/{repo}/git/commits", token, {
            "message": os.getenv("HN_CODE_COMMIT_MSG")
                       or f"更新监控程序源码（{len(files)} 个文件）",
            "tree": t["sha"],
            "parents": parents,
        })
        if parents:
            _api("PATCH", f"/repos/{repo}/git/refs/heads/{BRANCH}", token,
                 {"sha": commit["sha"], "force": False})
        else:
            _api("POST", f"/repos/{repo}/git/refs", token,
                 {"ref": f"refs/heads/{BRANCH}", "sha": commit["sha"]})

        print(f"\n✓ 已推送到 {repo}@{BRANCH}：{len(files)} 个文件，"
              f"{changed} 个变更，commit {commit['sha'][:10]}")
        return 0
    except PushError as e:
        print(f"\n✗ 推送失败：{e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
