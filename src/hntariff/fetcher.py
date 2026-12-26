# -*- coding: utf-8 -*-
"""抓取模块：直连中国移动资费公示接口，取湖南（province=731）全量资费。

接口协议（逆向自公示页面前端 JS）：
  - 请求体：明文 JSON -> AES-128-CBC（Key/IV 固定）-> hex 大写 -> POST
  - 响应体：{"body":"<hex 密文>"} -> AES-128-CBC 解密 -> 明文 JSON
  - 湖南资费：tariffAttr=2 & province=731
  - 六大类：type1(1个人/2政企) × type2(1套餐/2加装包/3营销活动)

为什么不用浏览器渲染：
  公示页是 Vue 单页，数据全靠这个 XHR 接口；直连接口 1~2 秒拿全量，
  也避开了无头浏览器被风控、JS 资源加载失败的问题。

失败处理（对应「抓取失败要单独告警，不能静默跳过」）：
  任何一个分类请求最终失败，都会记进 errors 列表并随结果返回；
  上层据此判定本轮抓取不完整 -> 不覆盖基线快照 -> 发告警邮件。
"""
from __future__ import annotations

import json
import http.client
import os
import random
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from Crypto.Cipher import AES

from . import config

AES_KEY = b"1234123412ABCDEF"
AES_IV = b"ABCDEF1234123412"

# 源站按「IP + UA 指纹」隔离限流配额。轮换 UA 可让各分类落在不同配额池。
UA_POOL = [
    "Mozilla/5.0 (Linux; Android 13; SM-S9110) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 13; SM-S9180) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/119.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 13; ELE-AL00) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/116.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 12; V2141A) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/115.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 12; 2201123C) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/111.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 13; PGT-AN00) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/113.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 13; 2304FPN6DC) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/118.0 Mobile Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_1 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.1 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (Linux; Android 13; 2211133C) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/117.0 Mobile Safari/537.36",
]

# 湖南 14 地市码 -> 中文
HN_CITY = {
    "7310": "长沙", "7311": "株洲", "7300": "岳阳", "7312": "湘潭", "7340": "衡阳",
    "7350": "郴州", "7360": "常德", "7370": "益阳", "7380": "娄底", "7390": "邵阳",
    "7430": "湘西", "7440": "张家界", "7450": "怀化", "7460": "永州",
}
# 省码 -> 中文（适用地区里可能混有外省）
PROV_CN = {
    "BJ": "北京", "TJ": "天津", "HE": "河北", "SX": "山西", "NM": "内蒙古",
    "LN": "辽宁", "JL": "吉林", "HL": "黑龙江", "SH": "上海", "JS": "江苏",
    "ZJ": "浙江", "AH": "安徽", "FJ": "福建", "JX": "江西", "SD": "山东",
    "HA": "河南", "HB": "湖北", "HN": "湖南", "GD": "广东", "GX": "广西",
    "HI": "海南", "CQ": "重庆", "SC": "四川", "GZ": "贵州", "YN": "云南",
    "XZ": "西藏", "SN": "陕西", "GS": "甘肃", "QH": "青海", "NX": "宁夏",
    "XJ": "新疆",
}

# 统一字段键。缺失/为空补空串，保证各版本快照字段集稳定、可直接比对。
FIELD_KEYS = [
    "资费标准", "方案编号", "资费类型", "归属", "适用范围", "适用地区", "销售渠道",
    "上线日期", "下线日期", "有效期限", "在网要求", "退订方式", "违约责任",
    "国内通话", "国内通用流量", "定向流量", "宽带", "移动高清", "权益",
    "超出资费说明", "其他服务内容",
]

TYPE1_CN = {"1": "个人资费", "2": "政企资费"}
TYPE2_CN = {"1": "套餐", "2": "加装包", "3": "营销活动"}

_ua_idx = 0
_ip_idx = 0
_ip_bad_until: dict[str, float] = {}


class FetchError(Exception):
    """单个分类抓取失败"""


def _s(v) -> str:
    return "" if v is None else str(v).strip()


def _fmt_day(s: str) -> str:
    s = _s(s)
    if len(s) == 8 and s.isdigit():
        return f"{int(s[:4])}年{int(s[4:6])}月{int(s[6:8])}日"
    return s


def _area_cn(s: str) -> str:
    """把 "7310,7311,HN" 这类地区码转成中文"""
    parts = [x.strip() for x in _s(s).split(",") if x.strip()]
    out, seen = [], set()
    for p in parts:
        if p in HN_CITY:
            v = HN_CITY[p]
        elif p in PROV_CN:
            v = PROV_CN[p]
        elif p.isdigit() and len(p) == 3:
            # 其它省的地市码，查不到就保留原码，至少不失真
            v = p
        else:
            v = p
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return "、".join(out)


def _nm_to_fields(nm: dict) -> dict:
    """把一个 nonModule（具体资费档）映射成中文键值 fields"""
    t1 = str(nm.get("type1") or "1")
    t2 = str(nm.get("type2") or "1")
    call = _s(nm.get("call"))
    return {
        "资费标准": (_s(nm.get("fees")) + _s(nm.get("feesUnit"))).strip(),
        "方案编号": _s(nm.get("reportNo")) or _s(nm.get("goodsid")),
        "资费类型": TYPE2_CN.get(t2, "套餐"),
        "归属": TYPE1_CN.get(t1, "个人资费"),
        "适用范围": _s(nm.get("applicablePeople")),
        "适用地区": _area_cn(nm.get("applicableArea")),
        "销售渠道": _s(nm.get("channel")),
        "上线日期": _fmt_day(nm.get("onlineDay")),
        "下线日期": _fmt_day(nm.get("offineDay")),  # 源站字段名就是 offineDay
        "有效期限": _s(nm.get("validPeriod")),
        "在网要求": _s(nm.get("duration")),
        "退订方式": _s(nm.get("unsubscribe")),
        "违约责任": _s(nm.get("responsibility")),
        "国内通话": (f"{call}分钟") if call else "",
        "国内通用流量": _s(nm.get("data")) + _s(nm.get("dataUnit")),
        "定向流量": _s(nm.get("orientTraffic")) + _s(nm.get("orientTrafficUnit")),
        "宽带": _s(nm.get("brandwidth")),
        "移动高清": _s(nm.get("iptv")),
        "权益": _s(nm.get("rights")),
        "超出资费说明": _s(nm.get("extraFees")),
        "其他服务内容": _s(nm.get("otherContent")),
    }


def _pkcs7_unpad(pt: bytes) -> bytes:
    if not pt:
        return pt
    p = pt[-1]
    if 1 <= p <= 16 and pt[-p:] == bytes([p]) * p:
        return pt[:-p]
    return pt


def encrypt_params(params: dict) -> str:
    plain = json.dumps(params, separators=(",", ":"), ensure_ascii=False).encode()
    pad_len = 16 - (len(plain) % 16)
    plain = plain + bytes([pad_len]) * pad_len
    cipher = AES.new(AES_KEY, AES.MODE_CBC, AES_IV)
    return cipher.encrypt(plain).hex().upper()


def decrypt_body(hexstr: str) -> str:
    raw = bytes.fromhex(hexstr)
    cipher = AES.new(AES_KEY, AES.MODE_CBC, AES_IV)
    return _pkcs7_unpad(cipher.decrypt(raw)).decode("utf-8")


def _has_proxy() -> bool:
    """环境里配置了 HTTP(S) 代理时，不能绕过代理解析到的源站 IP。"""
    proxies = urllib.request.getproxies()
    return bool(proxies.get("https") or proxies.get("http"))


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """连接指定 CDN 节点，但 SNI 与证书主机名仍使用源站域名。"""

    def __init__(self, host, *args, _connect_ip=None, **kwargs):
        self._connect_ip = _connect_ip
        super().__init__(host, *args, **kwargs)
        if _connect_ip:
            # HTTPConnection.__init__ 会把 _create_connection 设成实例属性，
            # 必须在 super().__init__ 之后再覆盖。
            self._create_connection = self._connect_to_ip

    def _connect_to_ip(self, address, timeout, source_address):
        return socket.create_connection(
            (self._connect_ip, address[1]), timeout, source_address)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    """urllib handler：按指定 IP 建连，同时保留正常 TLS 证书校验。"""

    def __init__(self, context, ip):
        super().__init__(context=context)
        self._ip = ip

    def https_open(self, req):
        ip = self._ip

        def _factory(host, **kwargs):
            return _PinnedHTTPSConnection(host, _connect_ip=ip, **kwargs)

        return self.do_open(_factory, req, context=self._context)


def _build_opener(ip: str | None = None):
    """源站 TLS 需要 legacy renegotiation，新版 OpenSSL 默认拒绝。
    这里同时用 OP_LEGACY_SERVER_CONNECT 与 OPENSSL_CONF 兜底。"""
    _ensure_legacy_ssl_conf()
    ctx = ssl.create_default_context()
    try:
        ctx.options |= ssl.OP_LEGACY_SERVER_CONNECT
    except AttributeError:
        pass
    try:
        # 更彻底的一层：允许不安全的旧式重协商
        ctx.options |= 0x40000  # SSL_OP_ALLOW_UNSAFE_LEGACY_RENEGOTIATION
    except Exception:
        pass
    if ip and not _has_proxy():
        return urllib.request.build_opener(_PinnedHTTPSHandler(ctx, ip))
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx))


def _resolve_api_ips() -> list[str]:
    """解析源站全部地址。失败时返回空列表，由 urllib 自己再解析。"""
    host = urllib.parse.urlparse(config.API_URL).hostname
    if not host:
        return []
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except Exception as e:
        print(f"  [fetch] 源站 DNS 解析失败：{e}")
        return []
    out: list[str] = []
    # IPv4 优先：本机和 GitHub runner 的 IPv6 出口并不总是可用。
    for family in (socket.AF_INET, socket.AF_INET6):
        for info in infos:
            if info[0] != family:
                continue
            ip = info[4][0]
            if ip not in out:
                out.append(ip)
    return out


def _pick_ip(ips: list[str], exclude: str | None = None) -> str | None:
    """轮换 CDN 节点；重试时避开刚失败的那个 IP。"""
    global _ip_idx
    if not ips:
        return None
    now = time.time()
    healthy = [ip for ip in ips if _ip_bad_until.get(ip, 0) <= now]
    candidates = healthy or list(ips)
    for _ in range(len(candidates)):
        ip = candidates[_ip_idx % len(candidates)]
        _ip_idx += 1
        if ip != exclude:
            return ip
    return candidates[_ip_idx % len(candidates)]


def _mark_ip_bad(ip: str | None, ttl: float = 300.0) -> None:
    """把刚失败的节点临时降级，避免后续分类继续优先撞上去。"""
    if ip:
        _ip_bad_until[ip] = time.time() + ttl


def _is_node_level_error(e: Exception) -> bool:
    low = str(e).lower()
    return any(k in low for k in (
        "certificate", "ssl", "timed out", "timeout", "network is unreachable",
        "connection refused", "connection reset", "getaddrinfo",
    ))


def _is_cert_error(e: Exception | None) -> bool:
    if e is None:
        return False
    low = str(e).lower()
    return ("certificate" in low or "certificate_verify_failed" in low
            or "sslv3_alert_handshake_failure" in low)


_legacy_written = False


def _ensure_legacy_ssl_conf():
    """写出 openssl 兼容配置并注入 OPENSSL_CONF（幂等）"""
    global _legacy_written
    if _legacy_written:
        return
    _legacy_written = True
    if os.getenv("OPENSSL_CONF"):
        return
    try:
        conf = os.path.join(config.PROJECT_ROOT, "deploy", "openssl_legacy.cnf")
        if not os.path.isfile(conf):
            os.makedirs(os.path.dirname(conf), exist_ok=True)
            with open(conf, "w", encoding="utf-8") as f:
                f.write(
                    "openssl_conf = openssl_init\n\n"
                    "[openssl_init]\nssl_conf = ssl_sect\n\n"
                    "[ssl_sect]\nsystem_default = system_default_sect\n\n"
                    "[system_default_sect]\nOptions = UnsafeLegacyRenegotiation\n")
        os.environ["OPENSSL_CONF"] = conf
    except Exception:
        pass


def _pick_ua(exclude: str | None = None) -> str:
    """轮换取一个 UA；exclude 用于重试时避开刚失败过的那个。"""
    global _ua_idx
    n = len(UA_POOL)
    for _ in range(n):
        ua = UA_POOL[_ua_idx % n]
        _ua_idx += 1
        if ua != exclude:
            return ua
    return UA_POOL[_ua_idx % n]


def _post(body_hex: str, ua: str, ips: list[str] | None = None) -> str:
    """POST 加密请求，带指数退避、UA 轮换和 CDN 节点轮换。"""
    last = None
    last_ip = None
    # 3 次退避合计 65s，覆盖源站 DNS 常见的 60s TTL，给重新解析到
    # 其他 CDN 节点留出时间；最坏一轮仍在 workflow 35 分钟超时内。
    waits = (5, 15, 45, 90)
    for i in range(max(1, config.HTTP_RETRIES)):
        # 源站按「IP + UA」指纹分别限流；同时不同 CDN 节点可能挂着不同批次
        # 的证书（旧证书过期后会报 CERTIFICATE_VERIFY_FAILED）。所以每次重试
        # 同时换 UA 和解析到的源站节点，而不是只换 UA。
        cur_ua = ua if i == 0 else _pick_ua(exclude=ua)
        try:
            # 第一次尝试完全沿用系统解析（和旧版本一致）；只有遇到 TLS
            # 证书错误后才切到按 IP 轮换，专门绕开挂旧证书的 CDN 节点。
            if i > 0 and _is_cert_error(last):
                fresh = _resolve_api_ips() or (ips or [])
                ip = _pick_ip(fresh, exclude=last_ip)
                last_ip = ip
            else:
                ip = None
            opener = _build_opener(ip)
            req = urllib.request.Request(
                config.API_URL, data=body_hex.encode(), method="POST", headers={
                    "User-Agent": cur_ua,
                    "Referer": config.SOURCE_PAGE,
                    "Accept": "application/json, text/plain, */*",
                    "Content-Type": "application/json; charset=UTF-8",
                    "X-Requested-With": "XMLHttpRequest",
                })
            with opener.open(req, timeout=config.HTTP_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            if not data.get("body"):
                raise FetchError(f"响应无 body 字段：{str(data)[:200]}")
            plain = decrypt_body(data["body"])
            # HTTP 200 也可能是源站限流后返回的空分类。把它当作请求失败，
            # 才能进入现有的退避与换 UA 重试，而不是被下游当成正常空结果。
            payload = json.loads(plain)
            beans = ((payload or {}).get("data") or {}).get("beans")
            if not beans:
                raise FetchError("响应成功但分类数据为空，疑似源站限流降级")
            return plain
        except Exception as e:
            last = e
            if ip and _is_node_level_error(e):
                _mark_ip_bad(ip)
            if i < config.HTTP_RETRIES - 1:
                w = waits[i] if i < len(waits) else waits[-1]
                node = f"节点 {ip}，" if ip else ""
                print(f"  [fetch] 请求失败（{node}{w}s 后重试"
                      f"({i + 2}/{config.HTTP_RETRIES})）：{e}")
                time.sleep(w)
    raise FetchError(str(last))


def _fetch_cell(t1: str, t2: str, ua: str, ips: list[str] | None = None) -> list:
    """抓一个分类（type1/type2）的全量资费，按 name 去重"""
    params = {
        "cellNum": "99999999999",
        "province": config.PROVINCE_CODE,
        "isPublic": "1",
        "linkScn": "1",
        "tariffAttr": config.TARIFF_ATTR,
        "type1": t1,
        "type2": t2,
        "page": 1,
        "limit": 10000,
        "xk": str(uuid.uuid4()),
    }
    plain = _post(encrypt_params(params), ua, ips)
    data = json.loads(plain)
    beans = ((data or {}).get("data") or {}).get("beans") or []
    items = {}
    for b in beans:
        for nm in (b.get("nonModuleList") or []):
            name = _s(nm.get("name"))
            if not name or name in items:
                continue
            mapped = _nm_to_fields(nm)
            items[name] = {
                "name": name,
                "fields": {k: (mapped.get(k) or "") for k in FIELD_KEYS},
            }
    return list(items.values())


def fetch_all(verbose: bool = True) -> dict:
    """抓取湖南全量资费。

    返回：
      {
        "timestamp": "2026-11-29 16:00:00",   # 北京时间
        "province": "731", "province_name": "湖南",
        "source": "中国移动资费公示专区（湖南）",
        "items": [{"name":..., "fields": {...}}, ...],
        "errors": ["[个人资费/套餐] xxx", ...],   # 抓取失败明细（空列表=全部成功）
        "cells": {"1,1": 96, ...},                # 各分类条数
        "ok": True/False,
      }
    """
    _ensure_legacy_ssl_conf()
    ips = _resolve_api_ips()
    if verbose:
        host = urllib.parse.urlparse(config.API_URL).hostname or config.API_URL
        print(f"  [fetch] 源站 {host} 解析节点："
              f"{', '.join(ips) if ips else '（由系统解析）'}")
    merged: dict = {}
    errors: list = []
    cells: dict = {}

    combos = config.TYPE_COMBOS
    for idx, (t1, t2) in enumerate(combos):
        ua = _pick_ua()
        label = f"{TYPE1_CN.get(t1, t1)}/{TYPE2_CN.get(t2, t2)}"
        try:
            items = _fetch_cell(t1, t2, ua, ips)
            for it in items:
                merged.setdefault(it["name"], it)
            cells[f"{t1},{t2}"] = len(items)
            if verbose:
                print(f"  [{label}] {len(items)} 条")
        except Exception as e:
            # 关键：失败必须留痕，交给上层发告警，绝不静默跳过
            msg = f"[{label}] {e}"
            errors.append(msg)
            cells[f"{t1},{t2}"] = -1
            print(f"  [{label}] 抓取失败：{e}")
        if idx < len(combos) - 1:
            time.sleep(config.FETCH_INTERVAL_SEC)

    items = list(merged.values())
    ok = not errors and len(items) > 0
    return {
        "timestamp": _now_str(),
        "province": config.PROVINCE_CODE,
        "province_name": config.PROVINCE_NAME,
        "source": config.SOURCE_NAME,
        "items": items,
        "errors": errors,
        "cells": cells,
        "ok": ok,
    }


def _now_str() -> str:
    import datetime
    return datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=8))
    ).strftime("%Y-%m-%d %H:%M:%S")


if __name__ == "__main__":
    r = fetch_all()
    print(f"\n合计 {len(r['items'])} 条，errors={r['errors']}")
