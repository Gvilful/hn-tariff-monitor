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
import datetime
import re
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

# 防误报护栏 1：本轮总条数低于上轮该比例，判定「抓取不全」而非「真的下架了一片」
ABNORMAL_DROP_RATIO = 0.85

# 防误报护栏 2：**按分类**看。只看总量会漏掉小分类整体失败 ——
# 「政企资费/套餐」只有 39 条，整类返回空页时总量仍有 1498/1537 = 97.5%，
# 总量护栏完全不触发，这 39 条就被当成「真下架」，还会把残缺数据写进基线。
# 所以每个分类单独设下限：低于上轮该分类的 50% 即判该分类抓取失败。
# 条数很少的分类（< ABNORMAL_CELL_MIN）不参与，避免 1~2 条的波动就报警。
ABNORMAL_CELL_RATIO = 0.5
ABNORMAL_CELL_MIN = 20

# `--once` 的退出码：Actions 靠它判断这一轮是否成功
EXIT_CODE = {
    "state_error": 3,
    "fetch_error": 4,
    "abnormal_drop": 5,
    "recheck_error": 5,
    "notify_error": 6,
    "notify_skipped": 6,
}

# 同一类故障在冷却期内合并成一封邮件；成功一轮后立即清零，下一次故障仍会告警。
ALERT_COOLDOWN_HOURS = float(os.getenv("HN_ALERT_COOLDOWN_HOURS", "6"))
ALERT_COOLDOWN_SEC = max(0, int(ALERT_COOLDOWN_HOURS * 3600))

# GitHub 的 schedule 会被延迟数十分钟到数小时送达；同 slot 已由 ticker
# 成功跑过时，延迟的 schedule 轮次直接跳过，避免重复抓取/重复告警。
SCHEDULE_DUP_GUARD_SEC = max(600, int(config.CHECK_INTERVAL_SEC * 0.95))

_CST = datetime.timezone(datetime.timedelta(hours=8))


def _cst_now() -> datetime.datetime:
    return datetime.datetime.now(_CST)


def _error_signature(errors=None, text: str = "") -> str:
    """把不同分类/不同轮次的同类异常归一成稳定指纹，用于告警去重。"""
    parts = [str(e) for e in (errors or []) if str(e).strip()]
    if text:
        parts.append(str(text))
    sigs: set[str] = set()
    for s in parts:
        low = s.lower()
        if "certificate has expired" in low:
            sigs.add("tls:certificate_expired")
        elif "certificate_verify_failed" in low or "certificate verify failed" in low:
            sigs.add("tls:certificate_verify_failed")
        elif "sslv3_alert_handshake_failure" in low or "handshake failure" in low:
            sigs.add("tls:handshake_failure")
        elif "unsafe legacy renegotiation" in low:
            sigs.add("tls:legacy_renegotiation")
        elif "timed out" in low or "timeout" in low:
            sigs.add("network:timeout")
        elif "network is unreachable" in low:
            sigs.add("network:unreachable")
        elif ("name or service not known" in low
              or "temporary failure in name resolution" in low
              or "getaddrinfo" in low):
            sigs.add("network:dns")
        elif ("connection refused" in low or "connection reset" in low
              or "no route to host" in low):
            sigs.add("network:connection")
        elif re.search(r"http error 429|status.{0,8}429|too many requests", low):
            sigs.add("http:429")
        elif re.search(r"http error 403|status.{0,8}403|forbidden", low):
            sigs.add("http:403")
        elif re.search(r"http error 5\d\d|status.{0,8}5\d\d", low):
            sigs.add("http:5xx")
        elif "响应无 body" in s:
            sigs.add("parse:empty_body")
        elif "json" in low or "解密" in s or "padding" in low:
            sigs.add("parse:decode")
        elif "条数异常" in s or "仅为上轮" in s or "只抓到" in s:
            sigs.add("guard:abnormal_drop")
        elif "复核" in s:
            sigs.add("guard:recheck")
        else:
            n = re.sub(r"^\[[^\]]+\]\s*", "", s.strip())
            n = re.sub(r"\d+", "N", n)
            sigs.add("other:" + n[:80])
    return "|".join(sorted(sigs)) or "unknown"


def _notify_error(message: str, *, detail: str = "", signature: str) -> bool:
    """发送告警，但同一指纹在冷却期内只发一封，并累计合并次数。"""
    state = snapshot.load_alert_state()
    now = time.time()
    same = state.get("signature") == signature
    last = float(state.get("last_sent_epoch") or 0)
    if same and last and ALERT_COOLDOWN_SEC > 0 and (now - last) < ALERT_COOLDOWN_SEC:
        state["suppressed"] = int(state.get("suppressed") or 0) + 1
        state["last_suppressed_at"] = notifier._now_str()
        snapshot.save_alert_state(state)
        print(f"[notify] 同类告警（{signature}）仍在 {ALERT_COOLDOWN_HOURS:g} 小时冷却期，"
              f"本轮不重复发信（已合并 {state['suppressed']} 次）")
        return False

    merged = int(state.get("suppressed") or 0) if same else 0
    if merged:
        message += f"\n说明：同类故障连续发生，期间另有 {merged} 轮未重复发信，已合并到本封告警。"
        detail = (detail + "\n" if detail else "") + f"已合并的同类失败轮次：{merged}"
    try:
        ok = notifier.send_error_alert(message, detail=detail)
    except Exception as e:                                # noqa: BLE001
        print(f"[notify] 异常告警发送失败：{e}")
        return False
    if ok:
        snapshot.save_alert_state({
            "signature": signature,
            "first_epoch": (state.get("first_epoch") if same and state.get("first_epoch")
                            else now),
            "last_sent_epoch": now,
            "last_sent_at": notifier._now_str(),
            "sent_count": ((int(state.get("sent_count") or 0) + 1) if same else 1),
            "suppressed": 0,
        })
        print(f"[notify] 告警邮件已发送（同类已合并 {merged} 次）" if merged
              else "[notify] 告警邮件已发送")
    return ok


def _clear_alert_incident() -> None:
    """成功一轮后清掉当前故障指纹，下一次新故障仍立即告警。"""
    state = snapshot.load_alert_state()
    if state.get("signature"):
        state["signature"] = ""
        state["suppressed"] = 0
        state["first_epoch"] = 0
        state["resolved_at"] = notifier._now_str()
        snapshot.save_alert_state(state)
    else:
        snapshot.ensure_alert_state()


def _recent_success_age_sec() -> float | None:
    for r in snapshot.load_runs():
        if not r.get("ok"):
            continue
        try:
            ts = datetime.datetime.strptime(
                str(r.get("ts")), "%Y-%m-%d %H:%M:%S").replace(tzinfo=_CST)
        except Exception:
            continue
        age = (_cst_now() - ts).total_seconds()
        return max(0.0, age)
    return None


def _schedule_duplicate_age() -> float | None:
    """仅对 GitHub 延迟送达的 schedule 触发做同 slot 去重。"""
    if (os.getenv("GITHUB_EVENT_NAME") or "").strip().lower() != "schedule":
        return None
    age = _recent_success_age_sec()
    if age is not None and age < SCHEDULE_DUP_GUARD_SEC:
        return age
    return None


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


def _is_abnormal_drop(baseline: dict | None, new_items: list,
                      new_cells: dict | None = None) -> tuple[bool, str]:
    """判断本轮抓取是否「明显不全」，返回 (是否异常, 原因)。

    两道都看：总量（大范围限流）+ 每个分类（小分类整体静默失败）。
    """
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

    # 分类级：每个分类单独比。只要有一个够大的分类掉过一半，就说明那一类抓空了，
    # 不能把它的条目当成「下架」上报（小分类尤其容易被总量护栏漏掉）。
    old_cells = baseline.get("cells") or {}
    if new_cells is None:
        return False, ""
    for key, old_c in sorted(old_cells.items()):
        try:
            old_c = int(old_c)
        except (TypeError, ValueError):
            continue
        if old_c < ABNORMAL_CELL_MIN:
            continue
        try:
            new_c = int(new_cells.get(key, 0) or 0)
        except (TypeError, ValueError):
            new_c = 0
        if new_c < old_c * ABNORMAL_CELL_RATIO:
            label = _cell_label(key)
            pct = new_c / old_c * 100
            return True, (f"分类「{label}」本轮只抓到 {new_c} 条，仅为上轮 {old_c} 条的 "
                          f"{pct:.0f}%（阈值 {ABNORMAL_CELL_RATIO:.0%}），该分类疑似抓取失败")
    return False, ""


def _cell_label(key: str) -> str:
    """把 cells 的 '1,2' 键翻译成「个人资费/加装包」，只用于报错文案。"""
    t1, _, t2 = str(key).partition(",")
    return f"{fetcher.TYPE1_CN.get(t1, t1)}/{fetcher.TYPE2_CN.get(t2, t2)}"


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
            _notify_error(msg, detail=state_err,
                          signature="state:" + _error_signature([state_err or msg]))
        return {"status": "state_error", "error": state_err}

    snapshot.ensure_alert_state()

    # GitHub schedule 可能延迟几十分钟到几小时送达；如果同一个 slot 已经由
    # ticker 成功跑过，这一轮就是重复轮次。不要抓取、不要发信，也不要改写
    # 站点状态（否则会把「成功」改回失败）。
    dup_age = _schedule_duplicate_age()
    if dup_age is not None:
        print(f"[schedule] 最近 {dup_age / 60:.1f} 分钟前已成功抓取，本轮是延迟送达的"
              "重复 cron，跳过抓取与告警。")
        return {"status": "duplicate_skipped", "recent_success_age_sec": int(dup_age)}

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
            _notify_error(
                f"本轮抓取失败，已跳过比对，基线快照未受影响。\n原因：{detail}",
                detail="\n".join(errors),
                signature=_error_signature(errors),
            )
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
        _clear_alert_incident()
        print(f"[基线] 已建立基线快照，共 {len(items)} 条。本轮不发送变更通知。")
        if send_mail:
            try:
                notifier.send_test_email()
            except Exception as e:
                print(f"[notify] 基线通知发送失败：{e}")
        _build_and_publish(data=data, last_run=snapshot.last_run())
        return {"status": "baseline", "total": len(items)}

    # ---------- 情况 C：条数骤减，疑似降级 ----------
    abnormal, why = _is_abnormal_drop(baseline, items, data.get("cells"))
    if abnormal:
        print(f"[护栏] {why}；跳过比对，不覆盖基线")
        snapshot.record_run(False, len(items), [why], "条数异常骤减，跳过比对")
        if send_mail:
            _notify_error(
                f"本轮抓到的条数异常偏少，已跳过比对以免误报「大量下架」。\n{why}",
                detail=why, signature=_error_signature([why]))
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
        again_items = again.get("items") or []
        # 复核这一轮同样要过两道校验，任何一道不过就不采信：
        #   1) 抓取本身成功且条数不异常骤减（护栏）
        #   2) 复核结果不能比首轮**更不完整** —— 源站按 IP+UA 限流，
        #      复核这轮可能恰好被限，抓到的东西比首轮还少。此时若直接采信，
        #      就会把「复核时被限流」当成「一批真下架」，把残缺数据写进基线，
        #      下一轮这些条目又全部以「新增」再报一次。
        again_bad, again_why = _is_abnormal_drop(baseline, again_items,
                                                 again.get("cells"))
        if not again.get("ok"):
            why2 = "复核抓取失败"
        elif again_bad:
            why2 = f"复核结果条数异常（{again_why}）"
        elif len(again_items) < len(items):
            why2 = (f"复核只抓到 {len(again_items)} 条，少于首轮的 {len(items)} 条，"
                    "说明这一轮被限流，不能作为「下架」依据")
        else:
            why2 = ""
        if why2:
            # 不下「下架」结论，也**不动基线**：宁可少发一封，也不误报一批下架、
            # 更不把残缺数据变成新基准。下一轮会重新抓、重新比。
            note = f"{why2}；本轮跳过比对，基线未推进"
            print(f"[复核] {why2}，本轮不下「下架」结论")
            print(f"[异常] {note}")
            snapshot.record_run(False, len(items), [note], "下架复核未通过，跳过本轮")
            if send_mail:
                _notify_error(
                    f"本轮检测到下架，但二次复核未能确认，已跳过比对以免误报。\n{note}",
                    detail=note, signature=_error_signature([note]))
            _build_and_publish(data=baseline, last_run=snapshot.last_run())
            return {"status": "recheck_error", "reason": note, "total": len(items)}

        still = {diff.normalize(i.get("name")) for i in again_items}
        real = [it for it in d["removed"]
                if diff.normalize(it.get("name")) not in still]
        flaky = len(d["removed"]) - len(real)
        if flaky:
            print(f"[复核] {flaky} 条在第二轮又出现（限流抖动），不算下架")
            # 以复核结果作为本轮数据重新比对，保证基线、报告、站点三者一致
            data["items"] = again_items or items
            items = data["items"]
            d = diff.diff_items(baseline.get("items") or [], items)
            print(f"[复核] 以复核结果为准：{diff.summarize(d)}")
        else:
            print(f"[复核] {len(real)} 条下架已二次确认属实")

    report = diff.build_report(d, data["timestamp"], errors)

    # ---------- 情况 D1：有实质变化 ----------
    # 顺序很关键：**先发信、成功了才落基线**。
    # 反过来（先落基线再发信）一旦发信失败，基线已经含了新值，
    # 下一轮比出来的就是「无变化」，这次变更就永久丢了 —— 收件人永远收不到，
    # 而页面上却留着一条变更记录，属于最难发现的静默丢失。
    if diff.has_substantive_change(d):
        if send_mail and not notifier.smtp_configured():
            # 缺配置就别推进基线：宁可下一轮重试，也不能把通知吞掉
            miss = notifier._missing_fields()
            note = f"变更通知未发送（缺 {miss}），基线未推进，下轮重试"
            print(f"[notify] {note}")
            snapshot.record_run(False, len(items), [note], note)
            _build_and_publish(data=baseline, last_run=snapshot.last_run())
            return {"status": "notify_skipped", "reason": note,
                    "added": len(report["added"]), "removed": len(report["removed"]),
                    "modified": len(report["modified"]), "total": len(items)}

        if send_mail:
            try:
                ok = notifier.send_change_email(report)
            except Exception as e:                        # noqa: BLE001
                ok = False
                print(f"[notify] 变更邮件发送异常：{type(e).__name__}: {e}")
            if not ok:
                note = "变更通知发送失败，基线未推进，下轮重试"
                print(f"[notify] {note}")
                snapshot.record_run(False, len(items), [note], note)
                _build_and_publish(data=baseline, last_run=snapshot.last_run())
                return {"status": "notify_error", "reason": note,
                        "added": len(report["added"]), "removed": len(report["removed"]),
                        "modified": len(report["modified"]), "total": len(items)}
            print("[notify] 变更邮件已发送")

        # 发信成功（或本轮明确不发信）才推进基线：从此这版资费成为新基准
        snapshot.save_baseline(data)
        snapshot.append_history(report)
        snapshot.record_run(True, len(items), [], diff.summarize(d))
        _clear_alert_incident()
        _build_and_publish(data=data, last_run=snapshot.last_run(), report=report)
        return {
            "status": "changed",
            "added": len(report["added"]),
            "removed": len(report["removed"]),
            "modified": len(report["modified"]),
            "total": len(items),
        }

    # ---------- 情况 D2：无实质变化 ----------
    snapshot.save_baseline(data)
    snapshot.record_run(True, len(items), [], diff.summarize(d))
    _clear_alert_incident()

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
        # 纯重建站点数据、不发信，所以这里**不需要** SMTP 守卫，
        # 也不该加 —— 它正是「没配 SMTP 时唯一还能用的子命令」。
        build_site.build()
        print("站点数据已重建。")
        return 0

    if "--init" in args:
        # 建基线不需要发信，所以缺配置也照常建；但必须说清楚
        # 「这次发的基线通知会失败」，不能让用户以为邮件已经发出去了。
        if not notifier.smtp_configured():
            print(f"\n[!] SMTP 未配置（缺 {notifier._missing_fields()}）：基线会建好，"
                  "但基线通知邮件不会发出。")
            print("    配好后用 ./run.sh test 验证发信。")
        r = run_once(send_mail=True, init=True)
        return 0 if r.get("status") != "state_error" else 3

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
        # 退出码就是 Actions 的成败信号，必须让「没干成事」的轮次变红：
        #   0 正常（建立了基线 / 有变更且已通知 / 无变化）
        #   2 SMTP 未配置（上面已拦）
        #   3 快照同步失败
        #   4 抓取失败（发过告警邮件，但 job 也要红，否则连续失败一直绿灯）
        #   5 数据疑似不全（总量/分类骤减、下架复核未通过）—— 本轮没比对成事
        #   6 变更通知没发出去（发送失败或缺配置）—— 变更还压在基线里等下一轮重试
        code = EXIT_CODE.get(r.get("status") or "", 0)
        if code:
            print(f"[!] 本轮未成功完成（{r.get('status')}），退出码 {code}")
        return code

    if "--loop" in args:
        # 常驻模式没有收件人就等于没在监控：每轮只会打印一行「未发送」，
        # 人一走开就再也不会知道资费变没变。所以入口直接拒绝启动。
        if not notifier.smtp_configured():
            print(f"\n[!] SMTP 未配置（缺 {notifier._missing_fields()}），拒绝启动常驻监控。")
            print("    没有收件人就等于没在监控。请先配置，或用 ./run.sh build 只重建站点。")
            return 2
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
                    _notify_error(
                        "监控进程本轮抛出未捕获异常", detail=err[:2000],
                        signature="crash:" + _error_signature([err.splitlines()[-1]]))
                except Exception:
                    pass
            time.sleep(config.CHECK_INTERVAL_SEC)

    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
