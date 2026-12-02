# -*- coding: utf-8 -*-
"""差异比对：判断两版快照之间到底「发生了什么」。

核心要求（来自需求）：
  只有当 **价格、套餐档次、流量与通话额度、有效期** 等实质内容变化时才发邮件；
  排版、广告位、时间戳这类噪声一律忽略。

实现方式：
  1. 文本归一化：全角/半角统一、空白折叠、常见同义写法归一。
     这样「39元/月」与「39 元 / 月」、「12个月」与「12 个月」不会被当成变化。
  2. 字段分级：
     - CORE  ：实质字段（价格/档次/额度/有效期）—— 变了就要发邮件
     - MINOR ：描述性字段（适用范围、退订方式、权益说明…）—— 只记录，不单独触发邮件
     - IGNORE：结构噪声（源站时间戳、上报人电话、内部编号）—— 直接丢弃
  3. 条目级：
     - 新增 / 下架 —— 视为实质变化（新套餐上架、老套餐下架）
     - 同名但只有 MINOR 字段变动 —— 记为 minor，不触发邮件
"""
from __future__ import annotations

import re
import unicodedata

# ------------------------------------------------------------------
# 字段分级
# ------------------------------------------------------------------
# 实质字段：价格、套餐档次、流量与通话额度、有效期
CORE_FIELDS = [
    "资费标准",        # 价格
    "资费类型",        # 套餐 / 加装包 / 营销活动 —— 档次
    "归属",            # 个人 / 政企
    "国内通话",        # 通话额度
    "国内通用流量",    # 流量额度
    "定向流量",        # 流量额度
    "宽带",            # 带宽额度
    "移动高清",        # 权益档次
    "有效期限",        # 有效期
    "上线日期",        # 生效期
    "下线日期",        # 失效期
]

# 描述性字段：变了值得记录下来，但不足以单独发一封邮件
MINOR_FIELDS = [
    "适用范围",
    "适用地区",
    "销售渠道",
    "在网要求",
    "退订方式",
    "违约责任",
    "权益",
    "超出资费说明",
    "其他服务内容",
    "方案编号",
]

# 明确忽略的噪声字段：源站内部信息，与资费内容无关
IGNORE_FIELDS = {
    "firstConfirmTime", "firstConfirmTimeStr", "reporterStaff", "reporterName",
    "bossid", "id", "seqno", "tariffSeqno", "weight", "others", "links",
    "tariffSorting", "isTelecom", "modulePackage", "moduleName", "main",
    "reporter", "cellNum", "xk", "timestamp", "updated",
}

_CORE_SET = set(CORE_FIELDS)
_MINOR_SET = set(MINOR_FIELDS)

# 归一化用的替换表：这些写法差异不该算变化
# 顺序有讲究：剥标签必须在去空白之前，否则 <p> a </p> 会先被压成 <p>a</p>，
# 标签虽然还在但边界丢了，剥完容易把相邻文字粘错。
def _safe_chr(code: int) -> str:
    """把 HTML 数字实体转成字符；越界或不可打印就返回空串。

    源站偶尔把 `'` 写成 `&#39;`、把中文写成 `&#20013;`，这属于编码噪声。
    转不出来的（如 `&#0;`、代理区）直接丢掉，避免抛出异常或塞进怪字符。
    """
    if code <= 0 or code > 0x10FFFF:
        return ""
    if 0xD800 <= code <= 0xDFFF:              # UTF-16 代理区，单个码位不合法
        return ""
    try:
        ch = chr(code)
    except (ValueError, OverflowError):
        return ""
    return "" if ch in "\x00\x01" else ch


_NORM_RULES = [
    # 源站把描述性字段改成富文本（实测「其他服务内容」从纯文本变成 <p>…</p>），
    # 这属于排版噪声，不是资费变化。先剥标签、再还原实体。
    (re.compile(r"<[^>]{1,200}>"), ""),
    (re.compile(r"&nbsp;", re.I), ""),
    (re.compile(r"&lt;"), "<"),
    (re.compile(r"&gt;"), ">"),
    (re.compile(r"&amp;"), "&"),
    (re.compile(r"&quot;"), '"'),
    # 数字实体要在「分号→顿号」那条规则之前还原，否则 `&#39;` 的 `;` 会被
    # 换成「、」，变成 `&#39、` —— 一个纯排版差异被当成资费变化。
    (re.compile(r"&#[xX]([0-9a-fA-F]+);"),
     lambda m: _safe_chr(int(m.group(1), 16))),
    (re.compile(r"&#(\d+);"),
     lambda m: _safe_chr(int(m.group(1)))),
    # 零宽字符与 BOM 是纯排版噪声（源站复制粘贴时带进来的），
    # `\s+` 不匹配它们，必须单独剥掉，否则「39\u200b元」与「39元」会被判成变化。
    (re.compile(r"[\u200b-\u200f\u2060\ufeff]"), ""),
    (re.compile(r"\s+"), ""),                 # 所有空白
    (re.compile(r"[，,、；;]"), "、"),          # 顿号/逗号统一
    (re.compile(r"[（(]\s*"), "("),           # 括号统一为半角
    (re.compile(r"\s*[）)]"), ")"),
    (re.compile(r"[：:]"), ":"),
    (re.compile(r"元\s*/\s*"), "元/"),
    (re.compile(r"(?<=\d)\s*(GB|G|MB|M|TB|T|分钟|月|年|天|元)", re.I), r"\1"),
]


def normalize(value) -> str:
    """把字段值归一化成可直接比较的字符串"""
    if value is None:
        return ""
    s = str(value)
    # NFKC：全角数字/字母 -> 半角，兼容「３９元」这类写法
    s = unicodedata.normalize("NFKC", s)
    s = s.strip()
    if s in ("-", "—", "null", "None", "无数据"):
        return ""
    for pat, rep in _NORM_RULES:
        s = pat.sub(rep, s)
    return s.strip()


def field_level(field: str) -> str:
    """字段级别：core / minor / ignore"""
    f = (field or "").strip()
    if f in _CORE_SET:
        return "core"
    if f in _MINOR_SET:
        return "minor"
    if f in IGNORE_FIELDS:
        return "ignore"
    # 未知字段：保守地当作 minor（记录但不贸然发邮件）
    return "minor"


def is_noise_field(field: str) -> bool:
    return field_level(field) == "ignore"


# ------------------------------------------------------------------
# 条目比对
# ------------------------------------------------------------------
def _item_key(item) -> str:
    """条目唯一键：业务名称（归一化后）"""
    if isinstance(item, dict):
        return normalize(item.get("name"))
    return normalize(item)


def _item_fields(item) -> dict:
    if isinstance(item, dict):
        return item.get("fields") or {}
    return {}


def index_items(items) -> dict:
    """name -> item，保持首次出现（源站同名条目只留一条）"""
    out = {}
    for it in items or []:
        k = _item_key(it)
        if k and k not in out:
            out[k] = it
    return out


def diff_items(old_items, new_items) -> dict:
    """比对两版条目列表。

    返回：
      {
        "added":    [item, ...]                 # 新增
        "removed":  [item, ...]                 # 下架
        "modified": [{"name","changed":[...],"fields_before","fields_after"}]  # 实质变更
        "minor_modified": [...同上...]           # 仅描述性字段变化
        "unchanged": int
      }
    其中 changed 每项：{"field","from","to","level":"core"|"minor"}
    """
    old_map = index_items(old_items)
    new_map = index_items(new_items)

    added = [new_map[k] for k in new_map if k not in old_map]
    removed = [old_map[k] for k in old_map if k not in new_map]

    modified, minor_modified = [], []
    unchanged = 0

    for k in new_map:
        if k not in old_map:
            continue
        of = _item_fields(old_map[k])
        nf = _item_fields(new_map[k])

        changed = []
        for field in sorted(set(of) | set(nf)):
            lvl = field_level(field)
            if lvl == "ignore":
                continue
            ov, nv = normalize(of.get(field)), normalize(nf.get(field))
            if ov == nv:
                continue
            changed.append({
                "field": field,
                "from": ov,
                "to": nv,
                "level": lvl,
            })

        if not changed:
            unchanged += 1
            continue

        entry = {
            "name": k,
            "changed": changed,
            "fields_before": of,
            "fields_after": nf,
            "core_count": sum(1 for c in changed if c["level"] == "core"),
        }
        if entry["core_count"] > 0:
            modified.append(entry)
        else:
            minor_modified.append(entry)

    return {
        "added": added,
        "removed": removed,
        "modified": modified,
        "minor_modified": minor_modified,
        "unchanged": unchanged,
    }


def has_substantive_change(d: dict) -> bool:
    """是否值得发邮件：有增删，或有任意实质字段变化"""
    return bool(d.get("added") or d.get("removed") or d.get("modified"))


def build_report(d: dict, ts: str, errors=None) -> dict:
    """把 diff 结果整理成邮件/历史记录用的 report"""
    return {
        "ts": ts,
        "added": d.get("added") or [],
        "removed": d.get("removed") or [],
        "modified": d.get("modified") or [],
        "minor_modified": d.get("minor_modified") or [],
        "errors": list(errors or []),
        "substantive": has_substantive_change(d),
    }


def summarize(d: dict) -> str:
    a, r, m = len(d.get("added") or []), len(d.get("removed") or []), len(d.get("modified") or [])
    mm = len(d.get("minor_modified") or [])
    parts = []
    if a:
        parts.append(f"新增 {a}")
    if r:
        parts.append(f"下架 {r}")
    if m:
        parts.append(f"实质变更 {m}")
    if mm:
        parts.append(f"仅描述变更 {mm}（不通知）")
    return "、".join(parts) if parts else "无变化"
