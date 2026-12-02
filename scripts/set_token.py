#!/usr/bin/env python3
"""安全地把 GH_TOKEN（或任意凭据）写进 .env。

设计要点：
  * token **只从 stdin 读**，绝不作为命令行参数 —— 命令行参数会被
    `ps -ef` 看到、也会进 shell 历史。
  * **先校验再落盘**：调 GitHub /user 确认 token 有效，无效就一个字节都不写，
    避免把 .env 改成坏的导致监控发不出去。
  * 写回时保持 600 权限，其余行原样保留（含注释）。

用法：
    python3 scripts/set_token.py                # 从 stdin 读，校验后写入 GH_TOKEN
    python3 scripts/set_token.py --key SMTP_PASSWORD   # 换别的键
    python3 scripts/set_token.py --no-verify    # 跳过校验（不推荐）

校验成功会打印登录名 + token 可见的权限范围，便于确认它确实是
限定到单个仓库的 fine-grained token。
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import urllib.error
import urllib.request

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_FILE = os.path.join(PROJECT, ".env")


def verify(token: str) -> bool:
    """调 GitHub /user 校验；同时打印登录名与权限范围。"""
    req = urllib.request.Request("https://api.github.com/user")
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("User-Agent", "hn-tariff-monitor")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.loads(r.read().decode("utf-8", "replace"))
            print(f"  ✓ token 有效，登录名：{body.get('login')}")
            if body.get("type"):
                print(f"    账号类型：{body['type']}")
            return True
    except urllib.error.HTTPError as e:
        print(f"  ✗ token 无效或已过期（HTTP {e.code}）")
        try:
            msg = json.loads(e.read().decode("utf-8", "replace")).get("message", "")
            if msg:
                print(f"    GitHub 返回：{msg}")
        except Exception:                                  # noqa: BLE001
            pass
        return False
    except Exception as e:                                 # noqa: BLE001
        print(f"  ✗ 校验请求失败：{type(e).__name__}: {e}")
        return False


def repo_scopes(token: str, repo: str) -> None:
    """试探 token 对目标仓库的实际权限（能读就说明仓库选择范围包含了它）。"""
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}")
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("User-Agent", "hn-tariff-monitor")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
            perms = d.get("permissions") or {}
            print(f"  ✓ 可访问仓库 {repo}")
            print(f"    权限：admin={perms.get('admin')} push={perms.get('push')} "
                  f"pull={perms.get('pull')}")
            if not perms.get("push"):
                print("    ⚠️ 没有 push 权限 —— 发布时会失败，"
                      "请确认 Contents 权限给了 Read and write")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print(f"  ⚠️ 访问不到 {repo}（HTTP 404）—— token 的 Repository access "
                  f"可能没勾这个仓库")
        else:
            print(f"  ⚠️ 探测仓库权限失败（HTTP {e.code}）")
    except Exception as e:                                 # noqa: BLE001
        print(f"  ⚠️ 探测仓库权限失败：{type(e).__name__}: {e}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--key", default="GH_TOKEN", help="要写入的键名")
    ap.add_argument("--repo", default=None, help="用于探测权限的仓库 owner/name")
    ap.add_argument("--no-verify", action="store_true", help="跳过校验直接写入")
    args = ap.parse_args()

    if not os.path.exists(ENV_FILE):
        print(f"找不到 {ENV_FILE}")
        return 2

    # 从 stdin 读；strip 掉可能被误带上的空白与引号
    value = sys.stdin.read().strip().strip("\"'").strip()
    if not value:
        print("stdin 是空的，没收到任何内容")
        return 2
    if any(c in value for c in "\r\n"):
        print("内容里含换行，看起来不像单个凭据")
        return 2

    print(f"收到要写入 {args.key} 的值：{value[:4]}…（长度 {len(value)}）")

    if not args.no_verify and args.key == "GH_TOKEN":
        if not verify(value):
            print("未写入任何内容，.env 保持原样。")
            return 1
        if args.repo:
            repo_scopes(value, args.repo)

    # 逐行重建 .env：替换目标键，保留其余内容与顺序
    lines = open(ENV_FILE, encoding="utf-8").read().splitlines()
    out, hit = [], False
    for line in lines:
        s = line.strip()
        if s.startswith("#") and not s.startswith("#" + args.key):
            out.append(line)
            continue
        # 命中未注释的 KEY=...，或注释掉的 #KEY=...
        bare = s.lstrip("#").lstrip()
        if bare.startswith(args.key + "="):
            if not hit:
                out.append(f"{args.key}={value}")
                hit = True
            continue          # 多余的重复行丢掉
        out.append(line)
    if not hit:
        out.append(f"{args.key}={value}")

    tmp = ENV_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)   # 600
    os.replace(tmp, ENV_FILE)

    mode = oct(os.stat(ENV_FILE).st_mode & 0o777)
    print(f"  ✓ 已写入 {ENV_FILE}（权限 {mode}）")

    # 落盘后用真实读取路径复核一次，确认程序真能拿到
    sys.path.insert(0, os.path.join(PROJECT, "src"))
    for m in [k for k in list(sys.modules) if k.startswith("hntariff")]:
        del sys.modules[m]
    from hntariff import config                       # noqa: PLC0415
    got = config.GH_TOKEN
    if got == value:
        print(f"  ✓ 程序读到的 {args.key} 与新值一致")
    else:
        print(f"  ✗ 程序读到的 {args.key} 与新值不一致（长度 "
              f"{len(got or '')} vs {len(value)}）—— 可能有环境变量覆盖了 .env")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
