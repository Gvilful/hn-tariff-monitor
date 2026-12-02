# -*- coding: utf-8 -*-
"""把 state_store 的 JSON 结果翻译成 Actions 的成败与摘要。

单独成文件而不是在工作流里写内联 python heredoc：heredoc 在 YAML 缩进里
很容易被吃掉前导空格，而且保持缩进一致时 python 会因 unexpected indent 直接报错。
"""
from __future__ import annotations

import json
import os
import sys


def _summary(lines: list[str]) -> None:
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception:                                     # noqa: BLE001
        pass


def main() -> int:
    if len(sys.argv) < 3:
        print("用法: workflow_gate.py {pull|push} <结果.json>")
        return 2
    kind, path = sys.argv[1], sys.argv[2]

    try:
        with open(path, encoding="utf-8") as f:
            r = json.load(f)
    except Exception as e:                                # noqa: BLE001
        print(f"::error::读不到 {kind} 结果：{e}")
        return 1

    if kind == "pull":
        print(f"拉取：ok={r.get('ok')} found={r.get('found')} files={r.get('files')}")
        if not r.get("ok"):
            print(f"::error::状态拉取失败：{r.get('error')}")
            _summary(["### 状态拉取失败", "", f"`{r.get('error')}`", "",
                      "本轮已中止：没有基线就比对不出变化，"
                      "继续跑只会把「首次建基线」伪装成正常结果。"])
            return 1
        first = "首次运行（state 分支还没有快照）" if not r.get("found") else "已载入上一轮基线"
        print(f"::notice::状态{first}")
        _summary([f"### {'首次建基线' if not r.get('found') else '已载入基线'}",
                  "", f"- 载入文件数：{r.get('files')}"])
        return 0

    if kind == "push":
        print(f"回写：ok={r.get('ok')} 变更={r.get('files')}/{r.get('total')} "
              f"commit={r.get('commit') or '-'}")
        if not r.get("ok"):
            print(f"::error::状态回写失败：{r.get('error')}")
            _summary(["### 状态回写失败", "", f"`{r.get('error')}`", "",
                      "本轮抓取结果没能保存，下一轮会以旧基线重新比对。"
                      "如果抓到了变更，可能重复发一次邮件。"])
            return 1
        if r.get("skipped"):
            _summary(["### 状态未变化", "", "快照内容与线上一致，未产生新提交。"])
        else:
            _summary(["### 状态已回写", "",
                      f"- 变更文件：{r.get('files')} / {r.get('total')}",
                      f"- commit：`{r.get('commit')}`"])
        return 0

    print(f"未知类型：{kind}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
