# -*- coding: utf-8 -*-
"""湖南移动资费监控 —— 邮件通知模块

只依赖标准库（smtplib / email），不引入第三方包。

公开函数
    smtp_configured() -> bool                     邮箱是否配置齐全
    send_change_email(report: dict) -> bool       发「资费变更」邮件
    send_error_alert(message, detail="") -> bool  发「抓取失败」告警
    send_test_email() -> bool                     发测试邮件
    render_change_email(report) -> (subject, html, plain)   只渲染不发送（自测/预览用）

设计约定
    * 凭据一律来自 hntariff.config.SMTP（内部走环境变量），本文件不硬编码任何账号密码。
    * 未配置 SMTP 时只打印日志并 return False，**绝不抛异常**，
      避免因为没配邮箱而中断抓取主流程。
    * 发送失败重试 3 次（网络类错误）；认证失败不重试，直接给出可操作的提示。

可选测试用键（不写就按默认行为，生产环境无需关心）
    SMTP["ssl"]       True/False  是否直接 SSL 连接，默认 port == 465 时为 True
    SMTP["starttls"]  True/False  非 SSL 时是否 STARTTLS，默认 非 SSL 时为 True
    这两项是为了让自测脚本能把 SMTP 指向本地假服务器（明文对话）。
"""
from __future__ import annotations

import base64
import html
import os
import smtplib
import ssl
import time
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid

from hntariff import config as _config
from hntariff.config import SMTP

__all__ = [
    "smtp_configured",
    "send_change_email",
    "send_error_alert",
    "send_test_email",
    "render_change_email",
]

def _site_url() -> str:
    """**每次渲染时**重新解析站点地址。

    不要用模块级常量：常驻监控进程启动时就冻结了旧域名，
    而隧道重启后地址会变。动态取值让已运行的进程也立刻用上新地址。
    """
    try:
        return _config.get_site_url()
    except Exception:
        return getattr(_config, "SITE_URL", "") or ""


# ----------------------------------------------------------------------
# 常量
# ----------------------------------------------------------------------
# 邮件正文字段展示顺序（与资费公示页面的字段名严格一致）
FIELD_ORDER = [
    "资费标准", "资费类型", "归属", "适用范围", "适用地区", "销售渠道",
    "上线日期", "下线日期", "有效期限", "在网要求", "退订方式", "违约责任",
    "国内通话", "国内通用流量", "定向流量", "宽带", "移动高清", "权益",
    "超出资费说明", "其他服务内容",
]
_ORDER = {f: i for i, f in enumerate(FIELD_ORDER)}

# 新增/下架时展示的关键字段
KEY_FIELDS = ["资费标准", "资费类型", "归属", "国内通话", "国内通用流量", "有效期限"]

SHORT_ABOVE = 15           # 单组条数超过该值时改用一行式精简渲染
MAX_ITEMS_PER_GROUP = 80   # 每组最多展示条数，防止邮件过长
MAX_VALUE_LEN = 400        # 单个字段值超长时截断（防止撑爆版面）

SMTP_RETRIES = int(os.getenv("HN_SMTP_RETRIES", "3"))
SMTP_TIMEOUT = int(os.getenv("HN_SMTP_TIMEOUT", "30"))
RETRY_DELAY_SEC = float(os.getenv("HN_SMTP_RETRY_DELAY", "5"))

# 三组配色（绿 / 红 / 橙）
C_ADD, C_DEL, C_MOD = "#1a7f37", "#b42318", "#b54708"
BG_ADD, BG_DEL, BG_MOD = "#e8f5ec", "#fdecec", "#fdf3e6"


# ----------------------------------------------------------------------
# 小工具
# ----------------------------------------------------------------------
def _log(msg: str) -> None:
    print(f"[notify] {msg}", flush=True)


def _e(v) -> str:
    """HTML 转义；None 转空串。"""
    return html.escape("" if v is None else str(v))


def _clip(v) -> str:
    s = "" if v is None else str(v)
    return s if len(s) <= MAX_VALUE_LEN else s[:MAX_VALUE_LEN] + "…"


def _mask_addr(addr: str) -> str:
    """脱敏显示邮箱，日志里不出现完整地址。"""
    if not addr:
        return "（未配置）"
    if "@" in addr:
        name, domain = addr.split("@", 1)
        return (name[:1] + "***@" + domain) if len(name) > 1 else "***@" + domain
    return addr[:2] + "***"


def _sort_keys(keys):
    """按 FIELD_ORDER 排序；未收录的字段保持原有相对顺序排在后面。"""
    return sorted(keys, key=lambda k: _ORDER.get(k, 1000))


def _tag(fields: dict) -> str:
    """【归属·资费类型】小标签"""
    a = (fields or {}).get("归属") or ""
    b = (fields or {}).get("资费类型") or ""
    t = f"{a}·{b}".strip("·")
    return t


def _now_str() -> str:
    # GitHub Actions runner 的系统时区是 UTC；邮件时间统一用北京时间，
    # 否则主题里的 01:02 实际是北京 09:02，会被误读成凌晨故障。
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


def _subject_ts(ts: str) -> str:
    """时间戳取到分钟：'2026-11-29 16:00:00' -> '2026-11-29 16:00'"""
    ts = (ts or "").strip()
    if len(ts) >= 16 and ts[4] in "-/" and ts[10] in " T":
        return ts[:16].replace("T", " ")
    return ts or _now_str()[:16]


def _as_bool(v):
    """SMTP 可选键的宽松解析：None -> None（交给默认值）"""
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() not in ("0", "false", "no", "off", "none", "")


def _counts(report: dict):
    added = report.get("added") or []
    removed = report.get("removed") or []
    modified = report.get("modified") or []
    return added, removed, modified


# ----------------------------------------------------------------------
# 配置检查
# ----------------------------------------------------------------------
def smtp_configured() -> bool:
    """user / password / to 三者齐全才算配置好。"""
    c = SMTP or {}
    user = str(c.get("user") or "").strip()
    pwd = str(c.get("password") or "").strip()
    to = [x for x in (c.get("to") or []) if str(x).strip()]
    return bool(user and pwd and to)


def _missing_fields() -> str:
    c = SMTP or {}
    miss = []
    if not str(c.get("user") or "").strip():
        miss.append("SMTP_USER")
    if not str(c.get("password") or "").strip():
        miss.append("SMTP_PASSWORD")
    if not [x for x in (c.get("to") or []) if str(x).strip()]:
        miss.append("SMTP_TO")
    return "/".join(miss)


# ----------------------------------------------------------------------
# 渲染：修改对比
# ----------------------------------------------------------------------
def _norm_changed(changed) -> list:
    """把 changed 统一成 [(字段, 旧值, 新值), ...]

    兼容三种写法：
        [{"field": "资费标准", "from": "39元/月", "to": "49元/月"}, ...]   ← 本项目格式
        {"资费标准": ["39元/月", "49元/月"], ...}                        ← 参考项目格式
        {"资费标准": {"from": ..., "to": ...}, ...}
    """
    out: list = []
    if isinstance(changed, dict):
        for k, v in changed.items():
            if isinstance(v, dict):
                out.append((k, v.get("from", v.get("old")), v.get("to", v.get("new"))))
            elif isinstance(v, (list, tuple)):
                if len(v) >= 2:
                    out.append((k, v[0], v[1]))
                elif len(v) == 1:
                    out.append((k, None, v[0]))
            else:
                out.append((k, None, v))
    elif isinstance(changed, (list, tuple)):
        for it in changed:
            if isinstance(it, dict):
                k = it.get("field") or it.get("name") or it.get("key") or ""
                if not k:
                    continue
                if "from" in it or "to" in it:
                    out.append((str(k), it.get("from"), it.get("to")))
                elif "old" in it or "new" in it:
                    out.append((str(k), it.get("old"), it.get("new")))
                elif isinstance(it.get("value"), (list, tuple)) and len(it["value"]) >= 2:
                    out.append((str(k), it["value"][0], it["value"][1]))
                else:
                    out.append((str(k), None, it.get("value")))
            elif isinstance(it, (list, tuple)) and len(it) >= 3:
                out.append((str(it[0]), it[1], it[2]))
    order = {k: i for i, (k, _, _) in enumerate(out)}
    return sorted(out, key=lambda t: (_ORDER.get(t[0], 1000), order.get(t[0], 0)))


def _diff_html(changed) -> str:
    """「字段：旧值 → 新值」，旧值灰色删除线，新值绿色。"""
    rows = []
    for field, old, new in _norm_changed(changed):
        if old is None and new is not None:
            v = (f"<span class='vnew'>{_e(_clip(new))}</span>"
                 f" <span class='hint'>(新增该字段)</span>")
        elif new is None and old is not None:
            v = (f"<span class='vold'>{_e(_clip(old))}</span>"
                 f" <span class='hint'>(字段已移除)</span>")
        else:
            v = (f"<span class='vold'>{_e(_clip(old))}</span>"
                 f"<span class='arrow'> → </span>"
                 f"<span class='vnew'>{_e(_clip(new))}</span>")
        rows.append(f"<tr><td class='k'>{_e(field)}</td><td class='v'>{v}</td></tr>")
    return f"<table class='kv'>{''.join(rows)}</table>" if rows else ""


# ----------------------------------------------------------------------
# 渲染：模板
# ----------------------------------------------------------------------
_STYLE = """
body{margin:0;padding:0;background:#f2f4f7;-webkit-text-size-adjust:100%}
.wrap{max-width:720px;margin:0 auto;padding:16px 12px 28px;
  font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;
  font-size:14px;line-height:1.65;color:#1f2328}
.box{background:#fff;border-radius:14px;padding:18px 16px 8px;
  box-shadow:0 1px 3px rgba(16,24,40,.08)}
.brand{font-size:12px;letter-spacing:.08em;color:#8a8f98;text-transform:uppercase}
h1{font-size:19px;margin:4px 0 6px;color:#101828;font-weight:700}
.ts{color:#8a8f98;font-size:13px;margin-bottom:14px}
.sum{margin:0 0 6px}
.chip{display:inline-block;padding:5px 12px;border-radius:999px;font-size:13px;
  margin:0 6px 8px 0;border:1px solid transparent}
.chip b{font-size:15px;margin-left:2px}
.c-add{background:#e8f5ec;color:#1a7f37;border-color:#bfe3c9}
.c-del{background:#fdecec;color:#b42318;border-color:#f6c9c6}
.c-mod{background:#fdf3e6;color:#b54708;border-color:#f3d9b5}
h2{font-size:15px;margin:22px 0 10px;padding-left:9px;border-left:4px solid #ccc;
  color:#344054;font-weight:600}
h2.g-add{border-color:#1a7f37}h2.g-del{border-color:#b42318}h2.g-mod{border-color:#b54708}
.card{border:1px solid #e9eaee;border-left-width:3px;border-radius:9px;
  padding:10px 12px;margin:0 0 9px;background:#fff}
.card.a{border-left-color:#1a7f37}.card.d{border-left-color:#b42318}
.card.m{border-left-color:#b54708}
.tt{font-weight:600;color:#101828;margin-bottom:6px;word-break:break-word}
.tt .tag{color:#8a8f98;font-weight:400;font-size:12px;margin-right:4px}
table.kv{width:100%;border-collapse:collapse;table-layout:fixed}
table.kv td{padding:3px 0;font-size:13px;vertical-align:top;border:0}
td.k{width:96px;color:#8a8f98;white-space:nowrap;padding-right:8px}
td.v{color:#344054;word-break:break-word}
.vold{color:#9aa0a8;text-decoration:line-through}
.vnew{color:#1a7f37;font-weight:600}
.arrow{color:#b0b5bd}
.hint{color:#9aa0a8;font-size:12px}
.item1{font-size:13px;padding:3px 0;color:#344054}
.item1 .m{color:#9aa0a8}
.empty{color:#8a8f98;font-size:13px;padding:6px 0 14px}
.more{color:#8a8f98;font-size:13px;margin:2px 0 14px}
.btn{display:inline-block;background:#185FA5;color:#fff !important;text-decoration:none;
  padding:11px 22px;border-radius:9px;font-size:14px;font-weight:500}
.ft{margin-top:22px;padding-top:14px;border-top:1px solid #eef0f3;
  color:#9aa0a8;font-size:12px;line-height:1.7}
.warnbox{background:#fdecec;border:1px solid #f6c9c6;border-radius:10px;
  padding:12px 14px;color:#7a271a;margin:0 0 14px;font-size:14px;word-break:break-word}
pre.detail{white-space:pre-wrap;word-break:break-word;background:#f7f8fa;
  border:1px solid #eaecef;border-radius:8px;padding:10px 12px;font-size:12px;
  color:#475467;margin:8px 0 14px;max-height:420px;overflow:auto}
.ok{background:#e8f5ec;border:1px solid #bfe3c9;border-radius:10px;padding:12px 14px;
  color:#14532d;margin:0 0 14px;font-size:14px}
@media (max-width:480px){
  .wrap{padding:10px 6px 22px}
  .box{padding:14px 12px 6px;border-radius:12px}
  h1{font-size:17px}
  td.k{width:78px;font-size:12px}
  table.kv td{font-size:12.5px}
  .chip{padding:4px 10px;font-size:12px}
}
"""


def _page(title: str, inner: str) -> str:
    return (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{_e(title)}</title><style>{_STYLE}</style></head>"
        f'<body><div class="wrap"><div class="box">{inner}</div></div></body></html>'
    )


def _footer(purpose: str = "change") -> str:
    """purpose: change=资费变更 / error=抓取告警 / test=通道测试

    页脚文案必须与实际来信原因一致，否则用户会误解收信条件。
    """
    site = _site_url()
    link = ""
    if site:
        link = (f'<p style="text-align:center;margin:18px 0 6px">'
                f'<a class="btn" href="{_e(site)}">打开资费监控站点</a></p>')
    src = "中国移动资费公示专区 · 湖南（province=731）"
    if purpose == "change":
        why = ("本邮件由「湖南移动资费监控」自动发出，仅在资费实质字段"
               "（价格 / 套餐档次 / 流量 / 通话 / 有效期等）发生变化时发送。")
    elif purpose == "error":
        why = ("本邮件由「湖南移动资费监控」自动发出。抓取过程出错时一定会告警，"
               "不会静默失败；资费本身的变更则另行发送变更邮件。")
    else:
        why = ("本邮件由「湖南移动资费监控」自动发出，用于验证邮件通道是否可用。"
               "日常仅在资费实质字段变化时才会发信。")
    return (f"{link}<div class='ft'>{why}<br>数据来源：{_e(src)}"
            f"<br>如需退订或调整收件人，请联系站点维护者。</div>")


# ----------------------------------------------------------------------
# 渲染：资费变更
# ----------------------------------------------------------------------
def _card_add_del(item: dict, cls: str) -> str:
    fields = item.get("fields") or {}
    tag = _tag(fields)
    rows = []
    for k in KEY_FIELDS:
        v = fields.get(k)
        if v in (None, "", []):
            continue
        rows.append(f"<tr><td class='k'>{_e(k)}</td><td class='v'>{_e(_clip(v))}</td></tr>")
    name = _e(item.get("name", ""))
    tag_html = f"<span class='tag'>【{_e(tag)}】</span>" if tag else ""
    body = f"<table class='kv'>{''.join(rows)}</table>" if rows else ""
    return f"<div class='card {cls}'><div class='tt'>{tag_html}{name}</div>{body}</div>"


def _line_add_del(item: dict) -> str:
    """精简模式：一行一条"""
    fields = item.get("fields") or {}
    tag = _tag(fields)
    fee = _clip(fields.get("资费标准") or "-")
    talk = _clip(fields.get("国内通话") or "-")
    flow = _clip(fields.get("国内通用流量") or "-")
    tag_html = f"【{_e(tag)}】" if tag else ""
    return (f"<div class='item1'>· {tag_html}{_e(item.get('name', ''))}"
            f"　<span class='m'>({_e(fee)}｜{_e(talk)}｜{_e(flow)})</span></div>")


def _card_modified(m: dict) -> str:
    name = _e(m.get("name", ""))
    body = _diff_html(m.get("changed"))
    return f"<div class='card m'><div class='tt'>{name}</div>{body}</div>"


def _group_html(title: str, cls: str, items: list, renderer) -> str:
    if not items:
        return ""
    shown = items[:MAX_ITEMS_PER_GROUP]
    more = len(items) - len(shown)
    body = "".join(renderer(it) for it in shown)
    tail = ""
    if more > 0:
        tail = (f"<div class='more'>另有 {more} 条未列出，"
                f"{'请到站点查看完整清单。' if _site_url() else '请到站点查看完整清单。'}</div>")
    return f"<h2 class='g-{cls}'>{_e(title)}（{len(items)} 条）</h2>{body}{tail}"


def render_change_email(report: dict):
    """把 report 渲染成 (subject, html, plain)，不发信。"""
    report = report or {}
    ts = report.get("ts") or _now_str()
    added, removed, modified = _counts(report)
    na, nr, nm = len(added), len(removed), len(modified)

    subject = (f"【湖南移动资费变更】新增 {na} / 下架 {nr} / 修改 {nm} 条 - "
               f"{_subject_ts(ts)}")

    # ---- HTML ----
    chips = "".join([
        f"<span class='chip c-add'>新增<b>{na}</b></span>" if na else "",
        f"<span class='chip c-del'>下架<b>{nr}</b></span>" if nr else "",
        f"<span class='chip c-mod'>修改<b>{nm}</b></span>" if nm else "",
    ])
    parts = [
        "<div class='brand'>Hunan Mobile Tariff Monitor</div>",
        "<h1>湖南移动资费变更</h1>",
        f"<div class='ts'>检测时间 {_e(ts)} · 本轮共 {na + nr + nm} 处变化</div>",
        f"<div class='sum'>{chips}</div>" if chips else "",
    ]
    parts.append(_group_html(
        "新增资费", "add", added,
        (lambda it: _line_add_del(it)) if len(added) > SHORT_ABOVE
        else (lambda it: _card_add_del(it, "a"))))
    parts.append(_group_html(
        "下架资费", "del", removed,
        (lambda it: _line_add_del(it)) if len(removed) > SHORT_ABOVE
        else (lambda it: _card_add_del(it, "d"))))
    parts.append(_group_html("字段修改", "mod", modified, _card_modified))
    if not (na or nr or nm):
        parts.append("<div class='empty'>本轮未发现实质字段变化，未发送变更邮件。</div>")
    parts.append(_footer("change"))
    html_body = _page(subject, "".join(parts))

    # ---- 纯文本 ----
    lines = [
        "湖南移动资费监控 · 资费变更",
        f"检测时间：{ts}",
        f"合计：新增 {na} / 下架 {nr} / 修改 {nm}",
        "",
    ]
    if added:
        lines.append(f"【新增】{na} 条")
        for i, it in enumerate(added[:MAX_ITEMS_PER_GROUP], 1):
            f = it.get("fields") or {}
            tag = _tag(f)
            lines.append(f"{i}. {'【' + tag + '】' if tag else ''}{it.get('name', '')}")
            for k in KEY_FIELDS:
                if f.get(k) not in (None, "", []):
                    lines.append(f"   {k}：{_clip(f.get(k))}")
        if na > MAX_ITEMS_PER_GROUP:
            lines.append(f"   ……另有 {na - MAX_ITEMS_PER_GROUP} 条未列出，请到站点查看")
        lines.append("")
    if removed:
        lines.append(f"【下架】{nr} 条")
        for i, it in enumerate(removed[:MAX_ITEMS_PER_GROUP], 1):
            f = it.get("fields") or {}
            tag = _tag(f)
            lines.append(f"{i}. {'【' + tag + '】' if tag else ''}{it.get('name', '')}")
            for k in KEY_FIELDS:
                if f.get(k) not in (None, "", []):
                    lines.append(f"   {k}：{_clip(f.get(k))}")
        if nr > MAX_ITEMS_PER_GROUP:
            lines.append(f"   ……另有 {nr - MAX_ITEMS_PER_GROUP} 条未列出，请到站点查看")
        lines.append("")
    if modified:
        lines.append(f"【修改】{nm} 条")
        for i, m in enumerate(modified[:MAX_ITEMS_PER_GROUP], 1):
            lines.append(f"{i}. {m.get('name', '')}")
            for field, old, new in _norm_changed(m.get("changed")):
                if old is None and new is not None:
                    lines.append(f"   {field}：（新增）{_clip(new)}")
                elif new is None and old is not None:
                    lines.append(f"   {field}：{_clip(old)}（已移除）")
                else:
                    lines.append(f"   {field}：{_clip(old)} → {_clip(new)}")
        if nm > MAX_ITEMS_PER_GROUP:
            lines.append(f"   ……另有 {nm - MAX_ITEMS_PER_GROUP} 条未列出，请到站点查看")
        lines.append("")
    if _site_url():
        lines += ["查看完整数据：", _site_url(), ""]
    lines.append("—— 本邮件由湖南移动资费监控自动发出")
    plain = "\n".join(lines)

    return subject, html_body, plain


# ----------------------------------------------------------------------
# 渲染：告警 / 测试
# ----------------------------------------------------------------------
def render_error_alert(message: str, detail: str = ""):
    ts = _now_str()
    subject = f"【湖南移动资费监控】抓取失败告警 - {_subject_ts(ts)}"
    detail_html = ""
    if detail:
        detail_html = (f"<div style='color:#8a8f98;font-size:13px;margin:12px 0 4px'>"
                       f"技术细节</div><pre class='detail'>{_e(detail)}</pre>")
    inner = (
        "<div class='brand'>Hunan Mobile Tariff Monitor</div>"
        "<h1 style='color:#b42318'>抓取失败告警</h1>"
        f"<div class='ts'>告警时间 {_e(ts)}</div>"
        f"<div class='warnbox'>{_e(message)}</div>"
        f"{detail_html}"
        "<div class='ft'>本次抓取已中止，<b>历史快照未受影响</b>，"
        "下一轮会重新尝试。若连续多轮失败，请检查源站是否改版或网络是否可达。</div>"
        f"{_footer('error')}"
    )
    html_body = _page(subject, inner)
    plain = "\n".join([
        "湖南移动资费监控 · 抓取失败告警",
        f"时间：{ts}",
        "",
        f"原因：{message}",
        (f"\n技术细节：\n{detail}" if detail else ""),
        "",
        "本次抓取已中止，历史快照未受影响，下一轮会重新尝试。",
        (f"站点：{_site_url()}" if _site_url() else ""),
    ]).replace("\n\n\n", "\n\n")
    return subject, html_body, plain


def render_test_email():
    ts = _now_str()
    subject = "【湖南移动资费监控】测试邮件"
    c = SMTP or {}
    host = c.get("host") or "smtp.qq.com"
    port = c.get("port") or 465
    to_list = [str(x) for x in (c.get("to") or [])]
    rows = [
        ("发信账号", _mask_addr(str(c.get("user") or ""))),
        ("SMTP 服务器", f"{host}:{port}"),
        ("收件人", "、".join(_mask_addr(x) for x in to_list) or "（未配置）"),
        ("站点地址", _site_url() or "（未配置，邮件里将不带按钮）"),
        ("发送时间", ts),
    ]
    table = "".join(f"<tr><td class='k'>{_e(k)}</td><td class='v'>{_e(v)}</td></tr>"
                    for k, v in rows)
    inner = (
        "<div class='brand'>Hunan Mobile Tariff Monitor</div>"
        "<h1>邮件通道测试</h1>"
        f"<div class='ts'>{_e(ts)}</div>"
        "<div class='ok'><b>配置已就绪</b>：这封邮件能收到，说明 SMTP 发信链路是通的。"
        "以后只有资费实质字段发生变化时才会再发邮件，不会打扰你。</div>"
        f"<table class='kv'>{table}</table>"
        "<div class='ft'>这是一封测试邮件，无需回复。若你并不认识本监控项目，"
        "请忽略并联系站点维护者移除收件地址。</div>"
        f"{_footer('test')}"
    )
    html_body = _page(subject, inner)
    plain = "\n".join([
        "湖南移动资费监控 · 邮件通道测试",
        f"时间：{ts}",
        "",
        "【配置已就绪】收到这封邮件说明 SMTP 发信链路正常。",
        "",
        *[f"{k}：{v}" for k, v in rows],
        "",
        "这只是测试邮件，以后仅在资费实质字段变化时才会发信。",
        (f"站点：{_site_url()}" if _site_url() else ""),
    ])
    return subject, html_body, plain


# ----------------------------------------------------------------------
# SMTP 发送
# ----------------------------------------------------------------------
def _smtp_conn_cfg() -> dict:
    c = SMTP or {}
    host = str(c.get("host") or "smtp.qq.com").strip() or "smtp.qq.com"
    try:
        port = int(c.get("port") or 465)
    except Exception:
        port = 465
    ssl_flag = _as_bool(c.get("ssl"))
    if ssl_flag is None:
        ssl_flag = (port == 465)          # 465 默认隐式 SSL
    starttls = _as_bool(c.get("starttls"))
    if starttls is None:
        starttls = not ssl_flag           # 587/25 默认 STARTTLS
    return {"host": host, "port": port, "ssl": ssl_flag, "starttls": starttls}


def _connect():
    cfg = _smtp_conn_cfg()
    ctx = ssl.create_default_context()
    if cfg["ssl"]:
        s = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=SMTP_TIMEOUT,
                             context=ctx)
    else:
        s = smtplib.SMTP(cfg["host"], cfg["port"], timeout=SMTP_TIMEOUT)
    # 显式 EHLO：SMTP_SSL 连接后不会自动发 EHLO，特性表为空会让人误判
    s.ehlo()
    if not cfg["ssl"] and cfg["starttls"]:
        s.starttls(context=ctx)
        s.ehlo()
    return s, cfg


def _login(s, user: str, pwd: str) -> None:
    """登录 SMTP。

    为什么不直接用 s.login()：
        QQ 邮箱收到错误授权码时，会先回 535 然后**立即断开连接**。
        smtplib.login() 用 AUTH PLAIN（带初始响应）发出后去读回复，
        这时连接已被对端关闭，抛的是 SMTPServerDisconnected，
        真实原因（535 认证失败）被吞掉，日志会误报成「网络不通」。
        这里手工走 AUTH LOGIN，逐条读回复，能拿到准确的 535。
    """
    features = s.esmtp_features or {}
    mechs = str(features.get("auth") or "").upper()

    if "LOGIN" in mechs or not mechs:
        try:
            code, resp = s.docmd("AUTH", "LOGIN")
            if code == 334:
                code, resp = s.docmd(_b64(user))
                if code == 334:
                    code, resp = s.docmd(_b64(pwd))
            if code == 235:
                return
            if code == 504:              # 服务器不认 AUTH LOGIN，退回标准流程
                s.login(user, pwd)
                return
            raise smtplib.SMTPAuthenticationError(code, resp)
        except smtplib.SMTPServerDisconnected as e:
            # 认证过程中被断开：QQ 对错误凭据就是这样做的，按认证失败处理
            raise smtplib.SMTPAuthenticationError(
                535, b"server closed connection during AUTH "
                     b"(usually wrong auth code)") from e

    s.login(user, pwd)


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _describe_smtp_error(e: Exception, stage: str = "") -> str:
    """把常见 SMTP 错误翻译成能照着做的提示。

    注意：smtplib 的异常层级里 SMTPException 继承自 OSError，
    所以 SMTPServerDisconnected 必须排在 OSError 之前判断，
    否则「连上之后被对端断开」会被误报成「网络不通」。
    """
    text = str(e)
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return ("SMTP 认证失败（535）。QQ 邮箱这里必须填「授权码」而不是登录密码："
                "QQ邮箱 → 设置 → 账号 → 开启 POP3/SMTP 服务 → 生成授权码，"
                "然后写入环境变量 SMTP_PASSWORD。")
    if isinstance(e, smtplib.SMTPSenderRefused):
        return ("发件人被拒绝（550）。QQ 邮箱要求 From 与登录账号完全一致，"
                "请确认 SMTP_USER 就是发信邮箱本身。")
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        return "收件人被拒绝，请检查 SMTP_TO 里的地址是否正确。"
    if isinstance(e, smtplib.SMTPDataError):
        return f"邮件内容被服务器拒绝：{text}"
    if isinstance(e, smtplib.SMTPServerDisconnected):
        if stage in ("登录", "投递"):
            return (f"服务器在{stage}阶段主动断开连接：{text}。"
                    "连接本身是通的，通常是对端拒绝了本次会话"
                    "（认证失败或触发风控），不是网络不通。")
        return f"到 SMTP 服务器的连接被关闭：{text}"
    if isinstance(e, ssl.SSLError):
        return f"TLS/SSL 握手失败，可能是端口与加密方式不匹配：{text}"
    if isinstance(e, (TimeoutError, OSError)) or "timed out" in text.lower():
        return f"连接 SMTP 服务器失败（网络不通或被墙）：{text}"
    return text


def _build_message(subject: str, html_body: str, plain_body: str) -> MIMEMultipart:
    c = SMTP or {}
    user = str(c.get("user") or "").strip()
    from_name = str(c.get("from_name") or "湖南移动资费监控").strip()
    to_list = [str(x).strip() for x in (c.get("to") or []) if str(x).strip()]

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8").encode()
    msg["From"] = formataddr((from_name, user))
    msg["To"] = ", ".join(to_list)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=(user.split("@", 1)[1] if "@" in user else "localhost"))
    # 纯文本在前、HTML 在后（客户端优先显示最后一个可用的替代版本）
    msg.attach(MIMEText(plain_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    return msg


def _send(subject: str, html_body: str, plain_body: str, kind: str = "邮件") -> bool:
    """统一发送出口。未配置 -> 打日志返回 False；失败重试，绝不抛异常。"""
    if not smtp_configured():
        _log(f"未配置 SMTP（缺 {_missing_fields()}），跳过{kind}发送：「{subject}」")
        return False

    c = SMTP or {}
    user = str(c.get("user") or "").strip()
    pwd = str(c.get("password") or "")
    to_list = [str(x).strip() for x in (c.get("to") or []) if str(x).strip()]
    cfg = _smtp_conn_cfg()

    try:
        msg = _build_message(subject, html_body, plain_body)
        payload = msg.as_string()
    except Exception as e:                      # 渲染/编码问题不应该炸掉主流程
        _log(f"构造{kind}失败：{e}")
        return False

    tries = max(1, SMTP_RETRIES)
    last_err: Exception | None = None
    for i in range(1, tries + 1):
        s = None
        stage = "连接"
        try:
            s, _ = _connect()
            stage = "登录"
            _login(s, user, pwd)
            stage = "投递"
            refused = s.sendmail(user, to_list, payload)
            if refused:
                _log(f"{kind}部分收件人被拒：{refused}")
            _log(f"{kind}已发送 → {', '.join(_mask_addr(x) for x in to_list)}"
                 f"（{cfg['host']}:{cfg['port']}，主题：{subject}）")
            return True
        except smtplib.SMTPAuthenticationError as e:
            # 授权码错误重试没有意义，还会触发风控
            _log(f"{kind}发送失败（登录阶段认证未通过）："
                 f"{_describe_smtp_error(e, stage)}")
            _log("  该错误与网络无关：到服务器的连接是通的，是账号或授权码不对。"
                 "请按 deploy/SMTP_SETUP.md 重新生成 QQ 邮箱授权码。")
            return False
        except Exception as e:
            last_err = e
            _log(f"{kind}第 {i}/{tries} 次发送失败（{stage}阶段）："
                 f"{_describe_smtp_error(e, stage)}")
            if i < tries and RETRY_DELAY_SEC > 0:
                time.sleep(RETRY_DELAY_SEC)
        finally:
            if s is not None:
                try:
                    s.quit()
                except Exception:
                    try:
                        s.close()
                    except Exception:
                        pass
    _log(f"{kind}发送最终失败（已重试 {tries} 次，最后失败于 {stage} 阶段）："
         f"{last_err}")
    return False


# ----------------------------------------------------------------------
# 对外接口
# ----------------------------------------------------------------------
def send_change_email(report: dict) -> bool:
    """发「资费变更」邮件。

    report = {
      "ts": "2026-11-29 16:00:00",
      "added":    [{"name": ..., "fields": {...}}],
      "removed":  [{"name": ..., "fields": {...}}],
      "modified": [{"name": ..., "changed": [{"field","from","to"}]}],
    }
    无任何变化时返回 False 且不发信。
    """
    try:
        added, removed, modified = _counts(report or {})
    except Exception as e:
        _log(f"report 结构异常，无法发送变更邮件：{e}")
        return False
    total = len(added) + len(removed) + len(modified)
    if total == 0:
        _log("本轮无实质变化，不发送变更邮件")
        return False

    subject, html_body, plain = render_change_email(report)
    _log(f"本轮变化：新增 {len(added)} / 下架 {len(removed)} / 修改 {len(modified)}")
    return _send(subject, html_body, plain, kind="变更邮件")


def send_error_alert(message: str, detail: str = "") -> bool:
    """发「抓取失败」告警邮件。抓取失败必须让用户知道，不能静默。"""
    try:
        subject, html_body, plain = render_error_alert(message, detail)
    except Exception as e:
        _log(f"构造告警邮件失败：{e}")
        return False
    return _send(subject, html_body, plain, kind="告警邮件")


def send_test_email() -> bool:
    """发一封测试邮件，用于验证凭据是否可用。"""
    subject, html_body, plain = render_test_email()
    return _send(subject, html_body, plain, kind="测试邮件")


# ----------------------------------------------------------------------
# 命令行入口：一键测试发信
# ----------------------------------------------------------------------
def _cli(argv=None) -> int:
    import argparse
    import json as _json

    p = argparse.ArgumentParser(
        prog="python3 -m hntariff.notifier",
        description="湖南移动资费监控 —— 邮件通知模块自检工具")
    p.add_argument("--test-mail", action="store_true", help="立即发送一封测试邮件（验证凭据）")
    p.add_argument("--check", action="store_true", help="只检查配置与网络，不发信")
    p.add_argument("--dry-run", choices=["change", "error", "test"], default=None,
                   help="只渲染邮件，不发信")
    p.add_argument("--out", metavar="PATH", help="配合 --dry-run：把 HTML 写到文件")
    a = p.parse_args(argv)

    if a.check:
        from hntariff.config import summary as _summary
        try:
            print(_summary())
        except Exception:
            pass
        print(f"[notify] smtp_configured = {smtp_configured()}")
        if not smtp_configured():
            print(f"[notify] 缺少配置：{_missing_fields()}")
            print("[notify] 配置方法见 deploy/SMTP_SETUP.md")
            return 1
        cfg = _smtp_conn_cfg()
        print(f"[notify] 将连接 {cfg['host']}:{cfg['port']} "
              f"(ssl={cfg['ssl']}, starttls={cfg['starttls']})")
        return 0

    if a.test_mail:
        if not smtp_configured():
            print(f"[notify] 未配置 SMTP（缺 {_missing_fields()}），无法发送测试邮件。")
            print("[notify] 请按 deploy/SMTP_SETUP.md 填写 SMTP_USER / SMTP_PASSWORD / SMTP_TO")
            return 1
        ok = send_test_email()
        print("[notify] 测试邮件发送成功，请查收（含垃圾箱）" if ok
              else "[notify] 测试邮件发送失败，详见上方日志")
        return 0 if ok else 1

    if a.dry_run:
        if a.dry_run == "change":
            sample = {
                "ts": _now_str(),
                "added": [{"name": "动感地带青春卡19元档",
                           "fields": {"资费标准": "19元/月", "资费类型": "套餐",
                                      "归属": "个人", "国内通话": "100分钟",
                                      "国内通用流量": "5GB", "有效期限": "长期有效"}}],
                "removed": [{"name": "全球通尊享288元档",
                             "fields": {"资费标准": "288元/月", "资费类型": "套餐",
                                        "归属": "个人", "国内通话": "1500分钟",
                                        "国内通用流量": "60GB", "有效期限": "2026-12-31"}}],
                "modified": [{"name": "神州行畅享39元档",
                              "changed": [{"field": "资费标准", "from": "39元/月",
                                           "to": "49元/月"},
                                          {"field": "国内通用流量", "from": "20GB",
                                           "to": "30GB"},
                                          {"field": "权益", "from": None,
                                           "to": "咪咕视频会员"}]}],
            }
            subject, html_body, plain = render_change_email(sample)
        elif a.dry_run == "error":
            subject, html_body, plain = render_error_alert(
                "抓取失败：源站返回 503（连续 4 次重试均失败）",
                "Traceback (most recent call last):\n  ...\nHTTPError: 503 Service Unavailable")
        else:
            subject, html_body, plain = render_test_email()
        if a.out:
            with open(a.out, "w", encoding="utf-8") as f:
                f.write(html_body)
            print(f"[notify] 已写入 {a.out}")
        else:
            print(f"Subject: {subject}\n")
            print(plain)
        return 0

    p.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
