# -*- coding: utf-8 -*-
"""把 .env 里的发信配置写进仓库 Secrets，供 GitHub Actions 使用。

GitHub 的仓库 Secrets 必须用仓库公钥做 libsodium sealed box 加密后再提交，
明文不会被服务端保存。这里用 PyNaCl 实现，避免让用户去网页里一条条手填。

**只写这几个 key**：SMTP_HOST / SMTP_PORT / SMTP_USER / SMTP_PASSWORD / SMTP_TO。
`GITHUB_TOKEN` 由 Actions 自动注入，不需要也不能手工设。

用法：
    PYTHONPATH=src python3 scripts/set_secrets.py            # 从 .env 读
    PYTHONPATH=src python3 scripts/set_secrets.py --check    # 只列出已设的 key 名
"""
from __future__ import annotations

import base64
import json
import os
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
API = os.getenv("GH_API_BASE", "https://api.github.com")
TIMEOUT = 60

# 要写入仓库的 secret 名 -> 从 .env 读的键
WANTED = {
    "SMTP_HOST": "SMTP_HOST",
    "SMTP_PORT": "SMTP_PORT",
    "SMTP_USER": "SMTP_USER",
    "SMTP_PASSWORD": "SMTP_PASSWORD",
    "SMTP_TO": "SMTP_TO",
}


class ApiError(RuntimeError):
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
        raw = e.read().decode("utf-8", "replace")[:300]
        perms = e.headers.get("x-accepted-github-permissions") or ""
        raise ApiError(f"{method} {path} → {e.code} {raw}"
                       + (f" || 需要权限={perms}" if perms else "")) from None
    except urllib.error.URLError as e:
        raise ApiError(f"{method} {path} → 网络错误 {e.reason}") from None


def _read_env() -> dict:
    out = {}
    path = os.path.join(ROOT, ".env")
    if not os.path.isfile(path):
        return out
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[k.strip()] = v
    return out


def _token(env: dict) -> str:
    return (os.getenv("GH_TOKEN") or env.get("GH_TOKEN") or "").strip()


def _encrypt(public_key_b64: str, value: str) -> str:
    """libsodium sealed box：GitHub 用私钥解，服务端只存密文。"""
    from nacl import encoding, public
    pk = public.PublicKey(public_key_b64.encode("utf-8"), encoding.Base64Encoder())
    sealed = public.SealedBox(pk)
    enc = sealed.encrypt(value.encode("utf-8"))
    return base64.b64encode(enc).decode("ascii")


def main() -> int:
    env = _read_env()
    tok = _token(env)
    if not tok:
        print("✗ 没有 GH_TOKEN")
        return 2

    try:
        me = _api("GET", "/user", tok)
        repo = (os.getenv("GH_REPO") or env.get("GH_REPO")
                or f"{me.get('login')}/hn-tariff-monitor").strip()
        print(f"目标仓库：{repo}")

        if "--check" in sys.argv:
            got = _api("GET", f"/repos/{repo}/actions/secrets", tok)
            names = sorted(s["name"] for s in got.get("secrets", []))
            print(f"已设置的 Secrets（{len(names)} 个）：")
            for n in names:
                print("  " + n)
            missing = [k for k in WANTED if k not in names]
            if missing:
                print("缺少：" + ", ".join(missing))
                return 1
            print("✓ 发信所需的 5 个 Secrets 都已就位")
            return 0

        # 写 secret 需要仓库公钥
        pk = _api("GET", f"/repos/{repo}/actions/secrets/public-key", tok)
        key_id = pk["key_id"]
        key_b64 = pk["key"]

        wrote, skipped = [], []
        for name, env_key in WANTED.items():
            val = (env.get(env_key) or "").strip()
            if not val:
                skipped.append(name)
                continue
            encrypted = _encrypt(key_b64, val)
            _api("PUT", f"/repos/{repo}/actions/secrets/{name}", tok,
                 {"encrypted_value": encrypted, "key_id": key_id})
            wrote.append(name)
            # 只报名字，不回显值
            shown = val if name in ("SMTP_HOST", "SMTP_PORT") else "***"
            print(f"  已写入 {name} = {shown}")

        print()
        if wrote:
            print(f"✓ 写入 {len(wrote)} 个 Secrets：{', '.join(wrote)}")
        if skipped:
            print(f"⚠ .env 里没有这些值，已跳过：{', '.join(skipped)}")
            return 1
        return 0
    except ApiError as e:
        msg = str(e)
        print(f"\n✗ 失败：{msg}")
        if "403" in msg and "secrets" in msg:
            print("  token 缺 Secrets 写权限：Repository permissions → "
                  "Secrets → Read and write")
        return 1


if __name__ == "__main__":
    sys.exit(main())
