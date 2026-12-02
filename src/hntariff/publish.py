"""把 site/ 发布到 GitHub Pages。

常驻监控每轮抓取后调用一次，让线上站点的「最近一次抓取时间」和
变更记录跟着刷新，而不是停在手工发布那一刻。

只依赖标准库（urllib），和 fetcher 一样不引入额外包。
发不出去不影响主流程：抓取、比对、发信都已完成，这里失败只记日志。
"""
from __future__ import annotations

import base64
import hashlib
import gzip
import http.client
import json
import os
import ssl
import time
import urllib.error
import urllib.request

from hntariff import config

API = os.getenv("GH_API_BASE", "https://api.github.com")
TIMEOUT = int(os.getenv("HN_PUBLISH_TIMEOUT", "40"))
# 网络抖动重试：总尝试次数与退避基数（秒），第 n 次等 n*BACKOFF
RETRY_TIMES = int(os.getenv("HN_PUBLISH_RETRIES", "3"))
RETRY_BACKOFF = float(os.getenv("HN_PUBLISH_BACKOFF", "2"))
# GitHub 只接受非空 blob，0 字节文件直接跳过（Pages 上也不影响）
TEXT_EXT = (".html", ".css", ".js", ".json", ".txt", ".svg", ".md", ".webmanifest")
# 站点必需文件：缺任何一个都要拒绝发布。
# 为什么必须拦：发布用的是「全新 tree」（不带 base_tree），线上文件集合
# 完全等于本地 site/ 的内容。本地少了哪个文件，那个文件就会从线上**删掉**，
# 页面直接 404。而 build_site 半途失败时最容易出现「只写了 2 个文件」的情况。
REQUIRED_FILES = (
    "index.html",
    "app.js",
    "style.css",
    "data/latest.json",
    "data/current.json",
    "data/history.json",
)


def _missing_required(files: list[tuple[str, bytes]]) -> list[str]:
    have = {rel for rel, _ in files}
    return [rel for rel in REQUIRED_FILES if rel not in have]


SKIP_DIRS = ("__pycache__", ".git")


class PublishError(RuntimeError):
    pass


def _api(method: str, path: str, token: str, body: dict | None = None) -> dict:
    url = API + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("User-Agent", "hn-tariff-monitor")
    req.add_header("Accept", "application/vnd.github+json")
    # 请求 gzip：state 分支的 baseline.json 有 2.8MB，明文一次要传 37~82 秒，
    # 而且实测几乎每次都会在中途被截断（http.client.IncompleteRead）。
    # 用 gzip 后同样内容只有 158KB、15 秒就能拉完，重试也更容易成功。
    req.add_header("Accept-Encoding", "gzip")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    ctx = ssl.create_default_context()

    # 网络层失败要重试：实测在移动网络下发 blob 会偶发
    # `The write operation timed out` / `Connection reset by peer`，
    # 一次抖动就让整轮状态回写丢掉，下一轮就得靠旧基线比，容易重复报警。
    # 只重试网络错误与 5xx；4xx 是请求本身的问题，重试没有意义。
    last = ""
    for attempt in range(1, RETRY_TIMES + 1):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx) as r:
                body = r.read()
                if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
                    body = gzip.decompress(body)
                raw = body.decode("utf-8", "replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")[:300]
            if e.code >= 500 and attempt < RETRY_TIMES:
                last = f"{e.code} {raw}"
                time.sleep(RETRY_BACKOFF * attempt)
                continue
            raise PublishError(f"{method} {path} → {e.code} {raw}") from None
        except (urllib.error.URLError, TimeoutError, OSError,
                http.client.HTTPException) as e:
            reason = getattr(e, "reason", e)
            last = f"网络错误 {reason}"
            if attempt < RETRY_TIMES:
                time.sleep(RETRY_BACKOFF * attempt)
                continue
            raise PublishError(f"{method} {path} → {last}") from None
    raise PublishError(f"{method} {path} → {last}")


def _blob_sha(blob: bytes) -> str:
    """算 Git blob 的对象 sha（= sha1("blob <len>\\0" + content)）。

    用来和线上已有的 blob sha 比对：一致就不用再上传，省带宽和 API 配额。
    """
    h = hashlib.sha1()
    h.update(b"blob %d\x00" % len(blob))
    h.update(blob)
    return h.hexdigest()


# 这些文件里的字段每轮都会变（本轮时间戳），但前端并不读它们：
#   data/current.json 的 updated  —— 权威时间在 data/latest.json
#   data/latest.json 的 generated_at —— 前端只用 last_run.at
# 若原样发布，1.8MB 的 current.json 每轮都会产生新 blob，
# 增量上传就白做了。这里在**计算比对用的 sha 时**把这些易变字段归一化：
# 内容完全相同的轮次即视为「未变」，直接复用线上的 blob。
_VOLATILE_FIELDS = {
    "data/current.json": ("updated",),
    "data/latest.json": ("generated_at",),
}


def _stable_blob(rel: str, blob: bytes) -> bytes:
    """把易变字段抹掉后的字节串，仅用于判断「内容是否真的变了」。

    只影响比对，不改写实际发布出去的字节。
    """
    names = _VOLATILE_FIELDS.get(rel.replace(os.sep, "/"))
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


# 本地发布状态：{rel: 上次发布时的「归一化 sha」}
# 线上 blob 里存的是带时间戳的真实字节，没法直接拿它的 sha 跟归一化结果比，
# 所以用这个本地文件记住「上次发出去的内容是什么样」。
# 万一被删掉，代价只是下一轮多重传一次，不影响正确性。
STATE_FILE = os.path.join(config.PROJECT_ROOT, "deploy", ".publish_state.json")


def _load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:                                     # noqa: BLE001
        return {}


def _save_state(state: dict) -> None:
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=0, sort_keys=True)
        os.replace(tmp, STATE_FILE)
    except Exception:                                     # noqa: BLE001
        pass


def _collect(site_dir: str) -> list[tuple[str, bytes]]:
    """收集要发布的文件，返回 [(相对路径, 内容)]"""
    out: list[tuple[str, bytes]] = []
    for root, dirs, files in os.walk(site_dir):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in sorted(files):
            full = os.path.join(root, name)
            rel = os.path.relpath(full, site_dir).replace(os.sep, "/")
            if rel.startswith("."):
                continue
            with open(full, "rb") as f:
                blob = f.read()
            if not blob:
                continue          # 空文件 GitHub blob API 会拒绝
            out.append((rel, blob))
    # .nojekyll 必须存在且非空，否则下划线开头的文件会被 Jekyll 忽略
    out.append((".nojekyll", b"\n"))
    return out


def resolve_repo(token: str) -> tuple[str, str]:
    """确定目标仓库，返回 (owner/repo, owner)。

    解析顺序（前两个都不发网络请求，优先级更高）：
    1. `GITHUB_REPOSITORY` —— Actions 自动注入，形如 `owner/repo`
    2. `GH_REPO` 配置
    3. `GET /user` 拿 token 所属用户，拼 `<用户>/hn-tariff-monitor`

    **为什么 1 必须排在最前**：Actions 里的 `GITHUB_TOKEN` 是 GitHub App 的
    installation token，`GET /user` 对它返回 403（`Resource not accessible by
    integration`），拿不到 login。如果只走第 3 条，整个工作流第一轮就会在
    拉状态那步失败。`GITHUB_REPOSITORY` 是现成的，还能省一次网络请求。

    publish() 与 state_store 共用这一处，避免两边各拼一遍拼出不一致。
    """
    env_repo = (os.getenv("GITHUB_REPOSITORY") or "").strip()
    if env_repo and "/" in env_repo:
        return env_repo, env_repo.split("/")[0]

    if config.GH_REPO and "/" in config.GH_REPO:
        repo = config.GH_REPO.strip()
        return repo, repo.split("/")[0]

    me = _api("GET", "/user", token)
    user = (me.get("login") or "").strip()
    if not user:
        raise PublishError("无法识别 token 所属用户")
    repo = f"{user}/hn-tariff-monitor"
    return repo, user


def publish(site_dir: str | None = None, branch: str | None = None) -> dict:
    """把 site_dir 的内容发布到 <用户名>/<仓库> 的 gh-pages 分支。

    返回 {"ok": bool, "url": str, "files": int, "commit": str, "error": str}
    """
    token = config.GH_TOKEN
    if not token:
        return {"ok": False, "error": "未配置 GH_TOKEN"}

    site_dir = site_dir or config.SITE_DIR
    branch = branch or config.GH_BRANCH

    try:
        repo, owner = resolve_repo(token)

        # 仓库为空时 Git Data API 全部 409，先用 Contents API 建一个初始提交
        try:
            _api("GET", f"/repos/{repo}/git/ref/heads/{branch}", token)
        except PublishError:
            try:
                _api("GET", f"/repos/{repo}", token)
            except PublishError as e:
                return {"ok": False, "error": f"仓库不可访问：{e}"}
            _ensure_nonempty(repo, branch, token)

        files = _collect(site_dir)
        miss = _missing_required(files)
        if miss:
            # 宁可这一轮不发布（页面上停留上一版正确数据），也不能把线上文件删掉
            return {"ok": False, "url": "", "files": 0, "total": len(files),
                    "commit": "",
                    "error": ("站点文件不完整，拒绝发布（否则线上这些文件会被删掉）："
                              + ", ".join(miss) + "。请先跑 ./run.sh build")}
        if not files:
            return {"ok": False, "error": "site/ 里没有可发布的文件"}

        # ---- 取分支当前状态：文件清单 + 每个文件的 blob sha ----
        parents: list[str] = []
        old_map: dict[str, str] = {}      # rel -> blob sha（线上现有）
        try:
            ref = _api("GET", f"/repos/{repo}/git/ref/heads/{branch}", token)
            parents = [ref["object"]["sha"]]
            base = _api("GET", f"/repos/{repo}/git/trees/{parents[0]}?recursive=1", token)
            for e in base.get("tree", []):
                if e.get("type") == "blob":
                    old_map[e["path"]] = e["sha"]
        except PublishError:
            pass

        # ---- 只上传内容真正变了的文件 ----
        # GitHub 存的是内容寻址 blob，同一份内容重复上传不会多占空间，
        # 但每轮都重传 1.8MB 的 current.json 会白白消耗带宽与 API 配额。
        # 判断"变没变"用归一化后的 sha（剔除每轮必变的时间戳），
        # 与本地状态文件里记的上次归一化 sha 比较。
        state = _load_state()
        tree = []
        changed = 0
        for rel, blob in files:
            norm_sha = _blob_sha(_stable_blob(rel, blob))
            real_sha = _blob_sha(blob)
            if old_map.get(rel) == real_sha:
                # 线上字节完全一致，直接复用（最常见：静态资源）
                tree.append({"path": rel, "mode": "100644", "type": "blob",
                             "sha": real_sha})
                state[rel] = norm_sha
                continue
            if old_map.get(rel) and state.get(rel) == norm_sha:
                # 字节不同但实质内容没变（只有时间戳在动）：
                # 复用线上已有的 blob，不重传、不产生新对象
                tree.append({"path": rel, "mode": "100644", "type": "blob",
                             "sha": old_map[rel]})
                continue
            if rel.endswith(TEXT_EXT) or rel == ".nojekyll":
                content = blob.decode("utf-8", "replace")
                enc = "utf-8"
            else:
                content = base64.b64encode(blob).decode("ascii")
                enc = "base64"
            b = _api("POST", f"/repos/{repo}/git/blobs",
                     token, {"content": content, "encoding": enc})
            tree.append({"path": rel, "mode": "100644", "type": "blob", "sha": b["sha"]})
            state[rel] = norm_sha
            changed += 1

        # 一个文件都没变 -> 不产生提交（不占仓库体积、不触发 Pages 构建）
        if parents and changed == 0 and len(tree) == len(old_map):
            _save_state(state)
            return {"ok": True, "url": f"https://{owner}.github.io/{repo.split('/')[1]}/",
                    "files": 0, "total": len(tree), "commit": "",
                    "skipped": True, "error": ""}

        t = _api("POST", f"/repos/{repo}/git/trees", token, {"tree": tree})

        from hntariff.fetcher import _now_str
        commit = _api("POST", f"/repos/{repo}/git/commits", token, {
            "message": f"资费数据更新 {_now_str()}",
            "tree": t["sha"],
            "parents": parents,
        })

        if parents:
            _api("PATCH", f"/repos/{repo}/git/refs/heads/{branch}",
                 token, {"sha": commit["sha"], "force": True})
        else:
            _api("POST", f"/repos/{repo}/git/refs",
                 token, {"ref": f"refs/heads/{branch}", "sha": commit["sha"]})

        url = f"https://{owner}.github.io/{repo.split('/')[1]}/"
        _save_state(state)
        # files = 本次真正上传的变更文件数（复用未变文件不计），
        # total = 站点文件总数，便于和日志里的「7 个文件」区分
        return {"ok": True, "url": url, "files": changed, "total": len(tree),
                "commit": commit["sha"][:10], "error": ""}
    except PublishError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:                                  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _ensure_nonempty(repo: str, branch: str, token: str) -> None:
    """给空仓库建一次初始提交，否则后面所有 Git Data API 调用都返回 409"""
    readme = "# 湖南移动资费监控\n\n站点数据由监控程序自动发布到此仓库。\n"
    content = base64.b64encode(readme.encode("utf-8")).decode("ascii")
    try:
        _api("PUT", f"/repos/{repo}/contents/README.md", token, {
            "message": "初始化仓库",
            "content": content,
            "branch": "main",
        })
    except PublishError:
        # 已经初始化过（main 已存在）就忽略
        pass


if __name__ == "__main__":
    cfg = config.summary()
    print(cfg)
    print()
    if not config.publish_enabled():
        print("未启用自动发布（需要 GH_TOKEN，且 HN_AUTO_PUBLISH 不为 0）")
        raise SystemExit(2)
    result = publish()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result.get("ok") else 1)
