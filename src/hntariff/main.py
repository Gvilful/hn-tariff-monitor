# -*- coding: utf-8 -*-
"""主入口：抓取 → 比对 → 通知 → 生成站点数据

用法：
  python -m hntariff.main --init      首次建立基线快照（不发邮件）
  python -m hntariff.main --once      抓取一次、比对、有实质变化就发邮件
  python -m hntariff.main --loop      常驻循环，每 CHECK_INTERVAL_HOURS 小时跑一次
  python -m hntariff.main --test-mail 只发一封测试邮件，验证 SMTP 配置
  python -m hntariff.main --build     只重新生成站点数据（不抓取）

设计要点：
  * **抓取失败单独告警**：任何分类失败/条数异常骤减，本轮不覆盖基线、不发「变更」邮件，
    而是发「抓取异常」告警邮件，避免把抓取残缺误报成「大量套餐下架」。
  * **只报实质变化**：价格/档次/额度/有效期变了才发邮件，排版与描述性差异只入库不通知。
  * 每轮都刷新站点数据，所以页面上的「最近抓取时间」始终是最新的。
"""
from __future__ import annotations

import os
import sys
import time
import traceback

# 必须在任何 ssl 初始化前注入兼容配置（源站 TLS 需要 legacy renegotiation）
_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CONF = os.path.join(_HERE, "deploy", "openssl_legacy.cnf")
if os.path.isfile(_CONF):
    os.environ.setdefault("OPENSSL_CONF", _CONF)

from . import (  # noqa: E402
    build_site,
    config,
    diff,
    fetcher,
    notifier,
    publish,
    snapshot,
    state_store,
)

# 防误报护栏：本轮总条数低于上轮该比例，判定「抓取不全」而非「真的下架了一片」
ABNORMAL_DROP_RATIO = 0.85


def _state_sync_enabled() -> bool:
    """是否让快照在 state 分支与本地之间同步。

    GitHub Actions 是无状态的，必须靠 state 分支记住上一版；
    本地常驻进程也同步一份，两边才能共用同一个基线，不会各比各的。
    没有 GH_TOKEN 时自动关闭（纯本地用法不需要它）。
    """
    flag = (os.getenv("HN_STATE_SYNC") or "1").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(os.getenv("HN_STATE_TOKEN") or config.GH_TOKEN)


def _sync_state_pull() -> tuple[bool, str]:
    """本轮开始前把 state 分支的基线取回来，返回 (是否可用, 失败原因)。

    state 分支是「上一版资费」的唯一真相源：Actions 跑完一轮、本地再跑时，
    本地如果没有先拉，就会拿几小时前的旧基线去比，把已经报过的变化再报一次。
    """
    if not _state_sync_enabled():
        return True, ""
    # Actions 里上一 step 已经显式拉过一次，这里跳过省一次网络往返
    if (os.getenv("HN_STATE_PULL") or "1").strip().lower() in ("0", "false", "no", "off"):
        return True, ""
    try:
        r = state_store.pull()
        if not r.get("ok"):
            return False, str(r.get("error") or "未知原因")
        if r.get("found"):
            print(f"[state] 已载入上一轮快照（{r.get('files')} 个文件）")
            if r.get("error"):
                print(f"[state] 注意：{r.get('error')}")
        else:
            print("[state] 远端还没有快照，本轮将建立基线")
        return True, ""
    except Exception as e:                                # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def _sync_state_push() -> None:
    """本轮结束后把新快照写回 state 分支。"""
    if not _state_sync_enabled():
        return
    try:
        r = state_store.push()
        if r.get("ok"):
            if r.get("skipped"):
                print("[state] 快照无变化，跳过提交")
            else:
                print(f"[state] 已回写快照（{r.get('files')}/{r.get('total')} 个文件，"
                      f"commit {r.get('commit')}）")
        else:
            print(f"[state] 回写失败：{r.get('error')}")
    except Exception as e:                                # noqa: BLE001
        print(f"[state] 回写异常：{type(e).__name__}: {e}")


def _build_and_publish(**kwargs) -> None:
    """重建站点数据，并（配置了 GH_TOKEN 时）推送到 GitHub Pages。

    常驻进程只更新本地 site/ 的话，线上页面的「最近一次抓取时间」
    会一直停在手工发布那一刻，所以每轮重建后都要推一次。
    发布失败不影响本轮抓取/比对/发信结果，只记日志。
    """
    build_site.build(**kwargs)
    _sync_state_push()
    if not config.publish_enabled():
        return
    try:
        r = publish.publish()
        if r.get("ok") and r.get("skipped"):
            print("[publish] 内容无变化，跳过提交（不占仓库体积、不触发 Pages 构建）")
        elif r.get("ok"):
            print(f"[publish] 已发布到 Pages（{r.get('files')} 个文件变更，commit {r.get('commit')}）")
        else:
            print(f"[publish] 发布失败：{r.get('error')}")
    except Exception as e:                                  # noqa: BLE001
        print(f"[publish] 发布异常：{type(e).__name__}: {e}")


def _is_abnormal_drop(baseline: dict | None, new_items: list) -> tuple[bool, str]:
    if not baseline:
        return False, ""
    old_n = len(baseline.get("items") or [])
    new_n = len(new_items or [])
    if old_n == 0:
        return False, ""
    if new_n < old_n * ABNORMAL_DROP_RATIO:
        pct = new_n / old_n * 100
        return True, (f"本轮抓到 {new_n} 条，仅为上轮 {old_n} 条的 {pct:.0f}%"
                      f"（阈值 {ABNORMAL_DROP_RATIO:.0%}），疑似源站限流降级")
    return False, ""


def run_once(send_mail: bool = True, init: bool = False) -> dict:
    """执行一轮完整流程，返回本轮结果摘要"""
    # 每轮开头检查 .env 是否改过：换了 token / 收件人 / 频率都不用重启进程
    config.refresh_if_changed()
    # 把上一轮的基线取回来（state 分支是唯一真相源，Actions 与本地共用）
    state_ok, state_err = _sync_state_pull()
    if not state_ok and snapshot.load_baseline() is None:
        # 拉不到、本地也没有基线：这一轮没法比对。如果就这么往下跑，
        # 会走「首次建立基线」分支并正常退出，把「一整轮没比对」伪装成成功。
        msg = f"快照同步失败且本地无基线，本轮跳过（否则会把整轮比对静默吞掉）：{state_err}"
        print(f"[state] {msg}")
        snapshot.record_run(False, 0, [msg], "快照同步失败，跳过本轮")
        if send_mail:
            try:
                notifier.send_error_alert(msg, detail=state_err)
            except Exception as e:                        # noqa: BLE001
                print(f"[notify] 异常告警发送失败：{e}")
        return {"status": "state_error", "error": state_err}

    print(f"\n{'=' * 60}")
    print(f"[{fetcher._now_str()}] 开始抓取 {config.SOURCE_NAME}")
    print("=" * 60)

    data = fetcher.fetch_all()
    items = data.get("items") or []
    errors = data.get("errors") or []

    # ---------- 情况 A：抓取失败 / 部分失败 ----------
    if not data.get("ok"):
        detail = "；".join(errors) if errors else "未知原因（返回 0 条）"
        print(f"[异常] 抓取不完整，跳过比对，不覆盖基线。原因：{detail}")
        snapshot.record_run(False, len(items), errors, "抓取失败，跳过比对")
        if send_mail:
            try:
                notifier.send_error_alert(
                    f"本轮抓取失败，已跳过比对，基线快照未受影响。\n原因：{detail}",
                    detail="\n".join(errors),
                )
            except Exception as e:
                print(f"[notify] 异常告警发送失败：{e}")
        # 关键：抓取失败时站点必须继续展示上一次成功的基线，
        # 否则瞬时故障会把页面清成 0 条，比不更新更糟。
        prev = snapshot.load_baseline()
        _build_and_publish(data=prev, last_run=snapshot.last_run())
        return {"status": "fetch_error", "errors": errors, "total": len(items)}

    baseline = snapshot.load_baseline()

    # ---------- 情况 B：首次运行，只建基线 ----------
    if baseline is None or init:
        snapshot.save_baseline(data)
        snapshot.record_run(True, len(items), [], "首次建立基线" if baseline is None else "手动重建基线")
        print(f"[基线] 已建立基线快照，共 {len(items)} 条。本轮不发送变更通知。")
        if send_mail:
            try:
                notifier.send_test_email()
            except Exception as e:
                print(f"[notify] 基线通知发送失败：{e}")
        _build_and_publish(data=data, last_run=snapshot.last_run())
        return {"status": "baseline", "total": len(items)}

    # ---------- 情况 C：条数骤减，疑似降级 ----------
    abnormal, why = _is_abnormal_drop(baseline, items)
    if abnormal:
        print(f"[护栏] {why}；跳过比对，不覆盖基线")
        snapshot.record_run(False, len(items), [why], "条数异常骤减，跳过比对")
        if send_mail:
            try:
                notifier.send_error_alert(
                    f"本轮抓到的条数异常偏少，已跳过比对以免误报「大量下架」。\n{why}",
                    detail=why)
            except Exception as e:
                print(f"[notify] 异常告警发送失败：{e}")
        _build_and_publish(data=baseline, last_run=snapshot.last_run())
        return {"status": "abnormal_drop", "reason": why, "total": len(items)}

    # ---------- 情况 D：正常比对 ----------
    d = diff.diff_items(baseline.get("items") or [], items)
    print(f"[比对] {diff.summarize(d)}（未变 {d['unchanged']} 条）")

    # 二次确认：源站限流会让条目时有时无，出现「下架」时必须再抓一遍复核，
    # 只有两次抓取都找不到的才算真下架，否则会把限流抖动误报成「一批套餐下架」。
    if d["removed"]:
        print(f"[复核] 出现 {len(d['removed'])} 条疑似下架，再抓一轮确认…")
        again = fetcher.fetch_all(verbose=False)
        if again.get("ok"):
            still = {diff.normalize(i.get("name")) for i in again.get("items") or []}
            real = [it for it in d["removed"]
                    if diff.normalize(it.get("name")) not in still]
            flaky = len(d["removed"]) - len(real)
            if flaky:
                print(f"[复核] {flaky} 条在第二轮又出现（限流抖动），不算下架")
                # 以复核结果作为本轮数据重新比对，保证基线、报告、站点三者一致
                data["items"] = again.get("items") or items
                items = data["items"]
                d = diff.diff_items(baseline.get("items") or [], items)
                print(f"[复核] 以复核结果为准：{diff.summarize(d)}")
            else:
                print(f"[复核] {len(real)} 条下架已二次确认属实")
        else:
            print("[复核] 复核抓取失败，本轮不下「下架」结论，仅保留其他变更")
            d["removed"] = []

    report = diff.build_report(d, data["timestamp"], errors)
    snapshot.save_baseline(data)
    snapshot.record_run(True, len(items), [], diff.summarize(d))

    if diff.has_substantive_change(d):
        if send_mail:
            try:
                ok = notifier.send_change_email(report)
                print(f"[notify] 变更邮件{'已发送' if ok else '未发送（SMTP 未配置或失败）'}")
            except Exception as e:
                print(f"[notify] 变更邮件发送失败：{e}")
        snapshot.append_history(report)
        _build_and_publish(data=data, last_run=snapshot.last_run(), report=report)
        return {
            "status": "changed",
            "added": len(report["added"]),
            "removed": len(report["removed"]),
            "modified": len(report["modified"]),
            "total": len(items),
        }

    # 无实质变化
    print("[比对] 无实质变化，不发送邮件。")
    # 可选心跳：仅当配置开启且通知模块支持时才发，避免默认打扰收件人
    if config.SMTP.get("heartbeat") and send_mail:
        fn = getattr(notifier, "send_nochange_email", None)
        if fn:
            try:
                fn(data["timestamp"], len(items))
            except Exception as e:
                print(f"[notify] 心跳邮件发送失败：{e}")
        else:
            print("[notify] 未实现心跳邮件，跳过")
    _build_and_publish(data=data, last_run=snapshot.last_run())
    return {"status": "no_change", "total": len(items)}


def main():
    args = sys.argv[1:]

    print("湖南移动资费监控")
    print(config.summary())

    if "--test-mail" in args:
        if not notifier.smtp_configured():
            print("\n[!] SMTP 未配置，无法发信。请先设置：")
            print("    SMTP_USER / SMTP_PASSWORD / SMTP_TO（见 deploy/SMTP_SETUP.md）")
            return 2
        ok = notifier.send_test_email()
        print("\n测试邮件已发送 ✓" if ok else "\n测试邮件发送失败 ✗")
        return 0 if ok else 1

    if "--build" in args:
        build_site.build()
        print("站点数据已重建。")
        return 0

    if "--init" in args:
        run_once(send_mail=True, init=True)
        return 0

    if "--once" in args:
        # Actions 里 `--once` 的退出码就是这一轮的成败信号。
        # SMTP 没配时 run_once 只会打印一行日志然后照常返回 None，
        # 工作流会显示绿色「成功」，但实际上什么邮件都没发出去 ——
        # 这正是「静默失败」，必须在入口就拦住。
        if not notifier.smtp_configured():
            miss = notifier._missing_fields()
            print(f"\n[!] SMTP 未配置（缺 {miss}），本轮不发信。")
            print("    单次运行模式不允许跳过发信：没有收件人就等于没在监控。")
            print("    Actions 里请检查仓库 Secrets：SMTP_HOST / SMTP_PORT /")
            print("    SMTP_USER / SMTP_PASSWORD / SMTP_TO 是否都已设置。")
            print("    只想重建站点请用 --build。")
            return 2
        r = run_once(send_mail=True)
        print(f"\n本轮结果：{r}")
        if r.get("status") == "state_error":
            return 3
        return 0

    if "--loop" in args:
        print(f"\n进入常驻监控，每 {config.CHECK_INTERVAL_HOURS:g} 小时检查一次 (Ctrl+C 退出)")
        # 注意：常驻模式必须传 init=False。run_once 在基线为空时会自动建基线，
        # 若每轮首轮都强制 init=True，重启进程就会重建基线、丢掉对比基准并多发一封邮件。
        while True:
            try:
                run_once(send_mail=True)
            except Exception:
                # 常驻模式绝不能因为单轮异常就退出
                err = traceback.format_exc()
                print(f"[error] 本轮异常，{config.CHECK_INTERVAL_SEC}s 后继续：\n{err}")
                try:
                    snapshot.record_run(False, 0, [err.splitlines()[-1]], "未捕获异常")
                    notifier.send_error_alert("监控进程本轮抛出未捕获异常", detail=err[:2000])
                except Exception:
                    pass
            time.sleep(config.CHECK_INTERVAL_SEC)

    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
