# -*- coding: utf-8 -*-
"""湖南移动资费监控 —— 配置中心

设计原则：**所有可调项都走环境变量或 config.json，代码里不留硬编码**。
优先级：环境变量 > config.json > 内置默认值。

想改监控对象 / 收件邮箱 / 检查频率，有三条路（任选）：
  1. 改 .env 文件（本地运行）
  2. 改 config.json（更直观，字段见 DEFAULTS）
  3. 设环境变量（云托管平台推荐，如 Render / Fly / GitHub Actions）
"""
from __future__ import annotations

import json
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(_HERE))

def _load_dotenv() -> None:
    """把项目根目录的 .env 读进环境变量（不覆盖已有环境变量）。

    只做最朴素的 KEY=VALUE 解析，不引入额外依赖；支持 # 注释、
    引号包裹、以及值里带 = 的情况。找不到文件就静默跳过。
    """
    path = os.path.join(PROJECT_ROOT, ".env")
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.lower().startswith("export "):
                    line = line[7:].lstrip()
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip()
                if not k:
                    continue
                if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                    v = v[1:-1]
                # 已在环境里的优先（便于临时覆盖）
                os.environ.setdefault(k, v)
    except Exception as e:  # .env 写坏不该让进程直接死掉
        print(f"[config] 读取 .env 失败，忽略：{e}")


_load_dotenv()



# 配置文件搜索顺序：环境变量 HN_CONFIG 指定的 > 项目根 config.json
_CONFIG_CANDIDATES = [
    os.getenv("HN_CONFIG", ""),
    os.path.join(PROJECT_ROOT, "config.json"),
    os.path.join(PROJECT_ROOT, "config.example.json"),
]

CONFIG_FILE = None
_FILE_CFG: dict = {}
for _p in _CONFIG_CANDIDATES:
    if _p and os.path.isfile(_p):
        try:
            with open(_p, "r", encoding="utf-8") as _f:
                _FILE_CFG = json.load(_f) or {}
            CONFIG_FILE = _p
            break
        except Exception as _e:  # 配置写错不该让进程直接死掉
            print(f"[config] 读取 {_p} 失败，忽略：{_e}")

# ------------------------------------------------------------------
# 内置默认值（config.json 里没写就用这里）
# ------------------------------------------------------------------
DEFAULTS = {
    # ============ 抓取目标 ============
    # 湖南移动资费公示专区（中国移动统一资费公示平台，province=731 即湖南）
    "source_name": "中国移动资费公示专区（湖南）",
    "source_page": (
        "https://h.app.coc.10086.cn/cmcc-app/pc-pages/tariffZonePers.html"
        "?pageId=834148205904408576&prov=731&channelId=P00000010677"
    ),
    "api_url": (
        "https://h.app.coc.10086.cn/website/nrapigate/nrtariff/new/Tariff/"
        "getTariffListInfo"
    ),
    # 731 = 湖南省级代码；tariffAttr=2 表示省级资费（1 为全网资费）
    "province_code": "731",
    "province_name": "湖南",
    "tariff_attr": "2",
    # 六大类：type1(1个人/2政企) × type2(1套餐/2加装包/3营销活动)
    "type_combos": [["1", "1"], ["1", "2"], ["1", "3"],
                    ["2", "1"], ["2", "2"], ["2", "3"]],
    # 分类之间请求间隔（秒）。源站有按 IP+UA 的限流，间隔太小会拿到残缺数据。
    "fetch_interval_sec": 3.0,
    # 单个请求超时（秒）与重试次数
    "http_timeout": 30,
    "http_retries": 4,

    # ============ 检查频率 ============
    # 单位小时。6 小时 = 每天 4 次，兼顾及时性与对源站的礼貌。
    "check_interval_hours": 6,

    # ============ 邮件通知 ============
    # 收件人刻意不给默认值：必须由 SMTP_TO（或 config.json 的 mail_to）显式提供。
    # 这样源码与分发包里不会残留任何真实邮箱地址。
    "mail_to": [],
    "mail_from_name": "湖南移动资费监控",

    # ============ 站点 ============
    # 部署后填公网地址，邮件里的按钮会指向它
    "site_url": "",
}


def _env(name: str, default=None):
    v = os.getenv(name)
    return v if (v is not None and v.strip() != "") else default


def _get(key: str, env: str | None = None, cast=None):
    """取配置：环境变量 > config.json > 默认值"""
    raw = _env(env) if env else None
    if raw is None:
        raw = _FILE_CFG.get(key, DEFAULTS.get(key))
    if raw is None:
        return None
    if cast is int:
        try:
            return int(float(str(raw).strip()))
        except Exception:
            return int(DEFAULTS.get(key) or 0)
    if cast is float:
        try:
            return float(str(raw).strip())
        except Exception:
            return float(DEFAULTS.get(key) or 0)
    return raw


# ------------------------------------------------------------------
# 抓取目标
# ------------------------------------------------------------------
SOURCE_NAME = _get("source_name", "HN_SOURCE_NAME")
SOURCE_PAGE = _get("source_page", "HN_SOURCE_PAGE")
API_URL = _get("api_url", "HN_API_URL")
PROVINCE_CODE = str(_get("province_code", "HN_PROVINCE_CODE"))
PROVINCE_NAME = _get("province_name", "HN_PROVINCE_NAME")
TARIFF_ATTR = str(_get("tariff_attr", "HN_TARIFF_ATTR"))
TYPE_COMBOS = [tuple(x) for x in _get("type_combos", "HN_TYPE_COMBOS")]
FETCH_INTERVAL_SEC = _get("fetch_interval_sec", "HN_FETCH_INTERVAL_SEC", float)
HTTP_TIMEOUT = _get("http_timeout", "HN_HTTP_TIMEOUT", int)
HTTP_RETRIES = _get("http_retries", "HN_HTTP_RETRIES", int)

# ------------------------------------------------------------------
# 检查频率
# ------------------------------------------------------------------
CHECK_INTERVAL_HOURS = _get("check_interval_hours", "HN_CHECK_INTERVAL_HOURS", float)
CHECK_INTERVAL_SEC = int(CHECK_INTERVAL_HOURS * 3600)

# ------------------------------------------------------------------
# 邮件
# ------------------------------------------------------------------
# 环境变量优先，单个覆盖列表
_to_env = _env("SMTP_TO") or _env("HN_MAIL_TO")
if _to_env:
    _MAIL_TO = [x.strip() for x in _to_env.split(",") if x.strip()]
else:
    _MAIL_TO = [str(x).strip() for x in (_get("mail_to") or []) if str(x).strip()]

SMTP = {
    "host": _env("SMTP_HOST", _get("smtp_host", None) or "smtp.qq.com"),
    "port": int(_env("SMTP_PORT", str(_get("smtp_port", None) or 465))),
    "user": _env("SMTP_USER", _get("smtp_user", None) or ""),
    # QQ/163 邮箱这里是「SMTP 授权码」，不是登录密码
    "password": _env("SMTP_PASSWORD", _get("smtp_password", None) or ""),
    "to": _MAIL_TO,
    "from_name": _env("SMTP_FROM_NAME", _get("mail_from_name", None) or "湖南移动资费监控"),
    # 无变化时是否也发心跳邮件（默认关，避免噪音；抓取失败一定会告警）
    "heartbeat": str(_env("HN_MAIL_HEARTBEAT", _get("mail_heartbeat", False))).lower()
    in ("1", "true", "yes", "on"),
}

# ------------------------------------------------------------------
# 站点
# ------------------------------------------------------------------
# 站点地址的「单一真相源」优先级：
#   环境变量 SITE_URL  >  deploy/site_url.txt  >  config.json 的 site_url
#
# 为什么要单独一个 site_url.txt：地址是部署产物，不是人写的配置。
# 部署脚本（publish_cloudflare_pages.sh / watch_tunnel.sh）成功后自动写入该文件，
# 换地址时只改这一处，不用同时改 .env 和 config.json，避免三处不一致。
SITE_URL_FILE = _env("HN_SITE_URL_FILE") or os.path.join(
    PROJECT_ROOT, "deploy", "site_url.txt"
)


def _read_site_url_file() -> str:
    """读 deploy/site_url.txt；支持 # 注释与空行，取第一条有效地址。"""
    try:
        with open(SITE_URL_FILE, encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if s and not s.startswith("#"):
                    return s
    except OSError:
        pass
    return ""


def _resolve_site_url() -> str:
    env = _env("SITE_URL")
    if env:
        return env.strip().rstrip("/")
    from_file = _read_site_url_file()
    if from_file:
        return from_file.rstrip("/")
    return (_get("site_url", None) or "").strip().rstrip("/")


def get_site_url() -> str:
    """在**调用时刻**重新解析站点地址。

    邮件模板必须用这个而不是模块常量 SITE_URL：常驻监控进程的模块常量在
    启动时就冻结了，而临时隧道重启后会换域名。用动态解析，已经跑着的进程
    也能立刻用上新地址，不必重启监控。
    """
    return _resolve_site_url()


SITE_URL = _resolve_site_url()

# ------------------------------------------------------------------
# 路径
# ------------------------------------------------------------------
SNAPSHOT_DIR = _env("HN_SNAPSHOT_DIR") or os.path.join(PROJECT_ROOT, "snapshots")
SITE_DIR = _env("HN_SITE_DIR") or os.path.join(PROJECT_ROOT, "site")
SITE_DATA_DIR = os.path.join(SITE_DIR, "data")

# 保留多少条历史变更记录
KEEP_HISTORY = int(_env("HN_KEEP_HISTORY", "200"))

# ------------------------------------------------------------------
# 站点发布（GitHub Pages）
# ------------------------------------------------------------------
# 配置了 GH_TOKEN 时，每轮抓取后在后台把 site/ 重新发布到 GitHub Pages，
# 让线上「最近一次抓取时间」跟着更新；未配置则只更新本地文件。
GH_TOKEN = _env("GH_TOKEN")
GH_REPO = _env("GH_REPO")          # <用户名>/<仓库>，留空则用 <token 用户名>/hn-tariff-monitor
GH_BRANCH = _env("GH_BRANCH", "gh-pages")
AUTO_PUBLISH = _env("HN_AUTO_PUBLISH", "1").strip().lower() not in ("0", "false", "no", "off")


def _reload_dotenv() -> bool:
    """重新读一遍 .env 并**覆盖**当前进程的环境变量，返回是否真的读了。

    `_load_dotenv()` 用 setdefault（不覆盖已有值），适合进程启动时；
    但常驻监控要支持「改了 .env 不用重启」，所以这里需要强制覆盖。
    只处理 .env 里出现的键，环境里另外设的变量不受影响。
    """
    path = os.path.join(PROJECT_ROOT, ".env")
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.lower().startswith("export "):
                    line = line[7:].lstrip()
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip()
                if not k:
                    continue
                if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                    v = v[1:-1]
                os.environ[k] = v
        return True
    except Exception as e:                                  # noqa: BLE001
        print(f"[config] 重读 .env 失败，继续用旧值：{e}")
        return False


_ENV_MTIME = 0.0
try:
    _ENV_MTIME = os.path.getmtime(os.path.join(PROJECT_ROOT, ".env"))
except OSError:
    pass


def refresh_if_changed() -> bool:
    """`.env` 改过就重读一次（常驻进程每轮开头调用）。

    这样换 token / 改收件人 / 改频率都不用重启监控进程。
    返回是否发生重读。

    注意：`SMTP` 必须**原地更新**（`SMTP.update(...)`）而不是重新赋值，
    因为 `notifier.py` 里是 `from hntariff.config import SMTP` ——
    它拿到的是同一个 dict 对象的引用，重新赋值会让它继续用旧值。
    """
    global _ENV_MTIME, GH_TOKEN, GH_REPO, GH_BRANCH, AUTO_PUBLISH
    global CHECK_INTERVAL_HOURS, CHECK_INTERVAL_SEC
    path = os.path.join(PROJECT_ROOT, ".env")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return False
    if mtime <= _ENV_MTIME:
        return False
    if not _reload_dotenv():
        return False
    _ENV_MTIME = mtime

    # 重读后刷新依赖环境变量的模块级常量
    GH_TOKEN = _env("GH_TOKEN")
    GH_REPO = _env("GH_REPO")
    GH_BRANCH = _env("GH_BRANCH", "gh-pages")
    AUTO_PUBLISH = _env("HN_AUTO_PUBLISH", "1").strip().lower() not in ("0", "false", "no", "off")

    CHECK_INTERVAL_HOURS = _get("check_interval_hours", "HN_CHECK_INTERVAL_HOURS", float)
    CHECK_INTERVAL_SEC = int(CHECK_INTERVAL_HOURS * 3600)

    # SMTP 原地更新，保持 dict 身份不变（notifier 持有这个引用）
    to_env = _env("SMTP_TO") or _env("HN_MAIL_TO")
    if to_env:
        mail_to = [x.strip() for x in to_env.split(",") if x.strip()]
    else:
        mail_to = [str(x).strip() for x in (_get("mail_to") or []) if str(x).strip()]
    SMTP.update({
        "host": _env("SMTP_HOST", _get("smtp_host", None) or "smtp.qq.com"),
        "port": int(_env("SMTP_PORT", str(_get("smtp_port", None) or 465))),
        "user": _env("SMTP_USER", _get("smtp_user", None) or ""),
        "password": _env("SMTP_PASSWORD", _get("smtp_password", None) or ""),
        "to": mail_to,
        "from_name": _env("SMTP_FROM_NAME", _get("mail_from_name", None) or "湖南移动资费监控"),
        "heartbeat": str(_env("HN_MAIL_HEARTBEAT", _get("mail_heartbeat", False))).lower()
        in ("1", "true", "yes", "on"),
    })

    print(f"[config] 检测到 .env 有改动，已重新加载（GH_TOKEN "
          f"{'已配置' if GH_TOKEN else '未配置'}，自动推送 "
          f"{'开' if publish_enabled() else '关'}，"
          f"收件人 {len(mail_to)} 个，频率 {CHECK_INTERVAL_HOURS:g} 小时）")
    return True


def publish_enabled() -> bool:
    """是否需要（且能够）自动推送到 GitHub Pages"""
    return bool(AUTO_PUBLISH and GH_TOKEN)


def _mask(addr: str) -> str:
    """把邮箱/账号打码后再进日志：只留首字符 + 域名，例如 2***@qq.com"""
    if not addr:
        return ""
    if "@" in addr:
        local, _, domain = addr.partition("@")
        keep = local[:1]
        return f"{keep}***@{domain}"
    return addr[:1] + "***"


def summary() -> str:
    """打印当前生效配置（不泄露密码，账号也打码）"""
    has_pw = "已配置" if SMTP["password"] else "未配置"
    return "\n".join([
        f"  监控来源 : {SOURCE_NAME}",
        f"  省级代码 : {PROVINCE_CODE}（{PROVINCE_NAME}） tariffAttr={TARIFF_ATTR}",
        f"  检查频率 : 每 {CHECK_INTERVAL_HOURS:g} 小时（{CHECK_INTERVAL_SEC}s）",
        f"  SMTP     : {SMTP['host']}:{SMTP['port']} 账号={_mask(SMTP['user']) or '未配置'} "
        f"授权码={has_pw}",
        f"  收件人   : {', '.join(_mask(a) for a in SMTP['to']) or '未配置'}",
        f"  站点地址 : {get_site_url() or '未配置'}",
        f"  配置文件 : {CONFIG_FILE or '无（使用默认值+环境变量）'}",
        f"  快照目录 : {SNAPSHOT_DIR}",
    ])


if __name__ == "__main__":
    print("当前配置：")
    print(summary())
