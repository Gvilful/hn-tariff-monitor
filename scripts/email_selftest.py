# -*- coding: utf-8 -*-
"""湖南移动资费监控 —— 邮件模块自测脚本

不依赖任何外部邮箱凭据，用本地假 SMTP 服务器验证**真实**的
EHLO → AUTH → MAIL FROM → RCPT TO → DATA → QUIT 全流程，
并把收到的邮件原文存成 .eml，再用 email.parser 解析回读校验。

用法
    cd /root/workspace/hn-tariff-monitor
    python3 scripts/email_selftest.py                 # 全部用例
    python3 scripts/email_selftest.py --keep-server   # 保留假服务器不退出（调试用）

产出
    deploy/samples/change_mail.eml     资费变更邮件原始报文
    deploy/samples/error_alert.eml     抓取失败告警原文
    deploy/samples/test_mail.eml       测试邮件原文
    deploy/samples/*.html              便于直接浏览器预览的 HTML 正文

退出码：0 全部通过；1 有用例失败
"""
from __future__ import annotations

import argparse
import base64
import email
import os
import socket
import sys
import threading
import time
from email.header import decode_header, make_header
from email.parser import BytesParser
from email.policy import default as default_policy

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, os.path.join(_ROOT, "src"))

import hntariff.notifier as notifier          # noqa: E402
from hntariff.config import SMTP, SITE_URL     # noqa: E402

SAMPLE_DIR = os.path.join(_ROOT, "deploy", "samples")

# 测试用的发件人/收件人（全部为 example.test 保留域名，不指向任何真实信箱）
TEST_USER = "monitor@example.test"
TEST_PASS = "fake-auth-code-123456"
TEST_TO = ["owner@example.test", "ops@example.test"]


# ======================================================================
# 极简假 SMTP 服务器
# ======================================================================
class FakeSMTPServer(threading.Thread):
    """只实现够用的 SMTP 子集，把每封邮件的 DATA 原文存下来。

    支持：EHLO/HELO、AUTH LOGIN、AUTH PLAIN、MAIL FROM、RCPT TO、
          DATA、RSET、NOOP、QUIT
    """

    def __init__(self, host="127.0.0.1", port=0):
        super().__init__(daemon=True)
        self.host = host
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, port))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.received: list[bytes] = []       # 每封邮件的原始 DATA 字节
        self.commands: list[str] = []         # 完整命令流水，用于断言全流程
        self.logins: list[tuple[str, str]] = []
        self.reject_auth = False              # 置 True 时 AUTH 一律回 535
        self.drop_after_auth_fail = False     # 置 True 时回 535 后立即断开（QQ 行为）
        self._stop = threading.Event()

    # ---- 生命周期 ----
    def run(self):
        self.sock.settimeout(0.5)
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._handle(conn)
            except Exception as e:                    # 单个连接出错不影响服务器
                self.commands.append(f"<connection error: {e}>")
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    def stop(self):
        self._stop.set()
        try:
            self.sock.close()
        except Exception:
            pass

    # ---- 统计辅助（SMTP 命令大小写不敏感）----
    def count_cmd(self, verb: str) -> int:
        v = verb.upper()
        return sum(1 for line in self.commands if line.upper().startswith(v))

    def has_cmd(self, verb: str) -> bool:
        return self.count_cmd(verb) > 0

    # ---- 协议 ----
    def _handle(self, conn: socket.socket):
        conn.settimeout(15)
        f = conn.makefile("rb")

        def send(line: str):
            conn.sendall((line + "\r\n").encode())

        self.commands.append("CONNECT")
        send("220 fake-smtp.local ESMTP ready")

        while True:
            raw = f.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            self.commands.append(line)
            up = line.upper()

            if up.startswith("EHLO"):
                send("250-fake-smtp.local greets you")
                send("250-AUTH LOGIN PLAIN")
                send("250-8BITMIME")
                send("250-SMTPUTF8")
                send("250 SIZE 52428800")
            elif up.startswith("HELO"):
                send("250 fake-smtp.local")
            elif up.startswith("AUTH LOGIN"):
                send("334 VXNlcm5hbWU6")                    # "Username:"
                u = f.readline().strip().decode()
                send("334 UGFzc3dvcmQ6")                    # "Password:"
                p = f.readline().strip().decode()
                try:
                    user = base64.b64decode(u).decode()
                    pwd = base64.b64decode(p).decode()
                except Exception:
                    user, pwd = "<decode-fail>", "<decode-fail>"
                self.logins.append((user, pwd))
                if not self.reject_auth and user and pwd:
                    send("235 Authentication successful")
                else:
                    send("535 Authentication failed")
                    if self.drop_after_auth_fail:
                        # 复刻 QQ 邮箱真实行为：回 535 后立刻断开连接。
                        # smtplib.login() 此时会抛 SMTPServerDisconnected，
                        # 真实原因(认证失败)被吞掉，极易误报成「网络不通」。
                        return
            elif up.startswith("AUTH PLAIN"):
                parts = line.split()
                blob = parts[2] if len(parts) > 2 else f.readline().strip().decode()
                try:
                    dec = base64.b64decode(blob).decode().split("\x00")
                    # AUTH PLAIN 载荷是 \0user\0password
                    p_user = dec[1] if len(dec) > 2 else ""
                    p_pwd = dec[2] if len(dec) > 2 else ""
                    self.logins.append((p_user, p_pwd))
                    ok_auth = bool(p_user and p_pwd) and not self.reject_auth
                except Exception:
                    ok_auth = False
                send("235 Authentication successful" if ok_auth
                     else "535 Authentication failed")
                if not ok_auth and self.drop_after_auth_fail:
                    return
            elif up.startswith("MAIL FROM"):
                send("250 2.1.0 Ok")
            elif up.startswith("RCPT TO"):
                send("250 2.1.5 Ok")
            elif up.startswith("DATA"):
                send("354 End data with <CR><LF>.<CR><LF>")
                chunks = []
                while True:
                    d = f.readline()
                    if not d:
                        break
                    if d in (b".\r\n", b".\n"):
                        break
                    if d.startswith(b".."):          # dot-stuffing 还原
                        d = d[1:]
                    chunks.append(d)
                self.received.append(b"".join(chunks))
                send("250 2.0.0 Ok: queued as FAKE0001")
            elif up.startswith("RSET"):
                send("250 2.0.0 Ok")
            elif up.startswith("NOOP"):
                send("250 2.0.0 Ok")
            elif up.startswith("QUIT"):
                send("221 2.0.0 Bye")
                break
            else:
                send("250 2.0.0 Ok")


# ======================================================================
# 断言工具
# ======================================================================
class Case:
    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.results: list[tuple[bool, str, str]] = []

    def check(self, ok: bool, title: str, detail: str = ""):
        if ok:
            self.passed += 1
            print(f"  ✓ {title}")
        else:
            self.failed += 1
            print(f"  ✗ {title}" + (f"\n      {detail}" if detail else ""))
        self.results.append((ok, title, detail))
        return ok


def _decode_header(v: str) -> str:
    try:
        return str(make_header(decode_header(v)))
    except Exception:
        return v


def _html_part(msg) -> str:
    for part in msg.walk():
        if part.get_content_type() == "text/html":
            payload = part.get_payload(decode=True)
            if payload is not None:
                return payload.decode(part.get_content_charset() or "utf-8", "replace")
    return ""


def _plain_part(msg) -> str:
    for part in msg.walk():
        if part.get_content_type() == "text/plain":
            payload = part.get_payload(decode=True)
            if payload is not None:
                return payload.decode(part.get_content_charset() or "utf-8", "replace")
    return ""


# ======================================================================
# 样例数据
# ======================================================================
def sample_report() -> dict:
    return {
        "ts": "2026-11-29 16:00:00",
        "added": [
            {"name": "动感地带青春卡19元档",
             "fields": {"资费标准": "19元/月", "资费类型": "套餐", "归属": "个人",
                        "国内通话": "100分钟", "国内通用流量": "5GB",
                        "有效期限": "长期有效", "定向流量": "30GB（咪咕系列）"}},
            {"name": "全家享融合套餐129元档",
             "fields": {"资费标准": "129元/月", "资费类型": "套餐", "归属": "家庭",
                        "国内通话": "1000分钟", "国内通用流量": "60GB",
                        "宽带": "1000Mbps", "有效期限": "24个月"}},
        ],
        "removed": [
            {"name": "全球通尊享288元档",
             "fields": {"资费标准": "288元/月", "资费类型": "套餐", "归属": "个人",
                        "国内通话": "1500分钟", "国内通用流量": "60GB",
                        "有效期限": "2026-12-31"}},
        ],
        "modified": [
            {"name": "神州行畅享39元档",
             "changed": [
                 {"field": "资费标准", "from": "39元/月", "to": "49元/月"},
                 {"field": "国内通用流量", "from": "20GB", "to": "30GB"},
                 {"field": "权益", "from": None, "to": "咪咕视频会员"},
             ]},
            {"name": "移动花卡宝藏版29元档",
             "changed": [
                 {"field": "有效期限", "from": "2026-06-30", "to": "长期有效"},
             ]},
        ],
    }


def big_report(n=120) -> dict:
    """超长报告：验证 MAX_ITEMS_PER_GROUP / SHORT_ABOVE 精简逻辑。"""
    added = [{"name": f"批量新增套餐{i}档",
              "fields": {"资费标准": f"{i}元/月", "资费类型": "套餐",
                         "归属": "个人", "国内通话": "100分钟",
                         "国内通用流量": "5GB", "有效期限": "长期有效"}}
             for i in range(1, n + 1)]
    return {"ts": "2026-11-29 16:05:00", "added": added,
            "removed": [], "modified": []}


# ======================================================================
# 主流程
# ======================================================================
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="邮件模块自测")
    ap.add_argument("--keep-server", action="store_true", help="保留假服务器（调试）")
    args = ap.parse_args(argv)

    c = Case()
    os.makedirs(SAMPLE_DIR, exist_ok=True)

    print("=" * 66)
    print(" 湖南移动资费监控 · 邮件模块自测")
    print("=" * 66)
    print(f"Python {sys.version.split()[0]}｜项目根 {_ROOT}")
    print(f"模块路径 {notifier.__file__}")

    # ------------------------------------------------------------------
    # 用例 1：未配置 SMTP 时必须安静返回 False，不能抛异常
    # ------------------------------------------------------------------
    print("\n[1] 未配置 SMTP 的降级行为")
    saved_smtp = dict(SMTP)
    try:
        SMTP.update({"user": "", "password": "", "to": []})
        c.check(notifier.smtp_configured() is False, "smtp_configured() 返回 False")
        try:
            r1 = notifier.send_change_email(sample_report())
            r2 = notifier.send_error_alert("模拟抓取失败", "detail line")
            r3 = notifier.send_test_email()
            c.check(r1 is False and r2 is False and r3 is False,
                    "三个发送函数均返回 False 且不抛异常",
                    f"got {r1}/{r2}/{r3}")
        except Exception as e:
            c.check(False, "三个发送函数均返回 False 且不抛异常", f"抛出了 {type(e).__name__}: {e}")

        # 只有 user 缺 / 只有 to 缺，也应判为未配置
        SMTP.update({"user": TEST_USER, "password": "", "to": TEST_TO})
        c.check(notifier.smtp_configured() is False, "有 user 无授权码 → 未配置")
        SMTP.update({"user": TEST_USER, "password": TEST_PASS, "to": []})
        c.check(notifier.smtp_configured() is False, "有账号无收件人 → 未配置")
    finally:
        SMTP.clear()
        SMTP.update(saved_smtp)

    # ------------------------------------------------------------------
    # 用例 2：空 report 不发信
    # ------------------------------------------------------------------
    print("\n[2] 空变更不发送")
    empty = notifier.send_change_email({"ts": "2026-11-29 16:00:00",
                                        "added": [], "removed": [], "modified": []})
    c.check(empty is False, "无变化时 send_change_email 返回 False")

    # ------------------------------------------------------------------
    # 用例 3：接本地假 SMTP，跑真实全流程
    # ------------------------------------------------------------------
    print("\n[3] 假 SMTP 全流程（EHLO → AUTH → MAIL → RCPT → DATA → QUIT）")
    srv = FakeSMTPServer()
    srv.start()
    print(f"    假服务器监听 127.0.0.1:{srv.port}")

    try:
        # 指向本地服务器：明文、不走 TLS（测试用配置项）
        SMTP.update({
            "host": "127.0.0.1", "port": srv.port,
            "user": TEST_USER, "password": TEST_PASS,
            "to": list(TEST_TO), "from_name": "湖南移动资费监控",
            "ssl": False, "starttls": False,
        })
        notifier.SMTP_TIMEOUT = 10
        notifier.RETRY_DELAY_SEC = 0

        c.check(notifier.smtp_configured() is True, "smtp_configured() 返回 True")

        # --- 3.1 变更邮件 ---
        ok_change = notifier.send_change_email(sample_report())
        c.check(ok_change is True, "send_change_email 返回 True")

        # --- 3.2 告警邮件 ---
        ok_alert = notifier.send_error_alert(
            "抓取失败：源站返回 503（连续 4 次重试均失败）",
            "Traceback (most recent call last):\n"
            "  File \"fetcher.py\", line 88, in _get\n"
            "urllib.error.HTTPError: HTTP Error 503: Service Unavailable")
        c.check(ok_alert is True, "send_error_alert 返回 True")

        # --- 3.3 测试邮件 ---
        ok_test = notifier.send_test_email()
        c.check(ok_test is True, "send_test_email 返回 True")

        # --- 3.4 协议流水断言（SMTP 命令大小写不敏感）---
        c.check(srv.has_cmd("EHLO"), "服务端收到 EHLO")
        c.check(srv.has_cmd("AUTH LOGIN") or srv.has_cmd("AUTH PLAIN"),
                "服务端收到 AUTH")
        c.check(len([1 for u, p in srv.logins if u == TEST_USER]) >= 3,
                "AUTH 用户名/授权码正确解出 3 次",
                f"logins={srv.logins}")
        c.check(all(p == TEST_PASS for u, p in srv.logins if u == TEST_USER),
                "授权码在服务器端解出与配置一致",
                f"logins={srv.logins}")
        c.check(srv.count_cmd("MAIL FROM") == 3, "服务端收到 3 次 MAIL FROM",
                f"实际 {srv.count_cmd('MAIL FROM')} 次")
        c.check(srv.count_cmd("RCPT TO") == 6,
                "服务端收到 RCPT TO（2 收件人 × 3 封）",
                f"RCPT 次数={srv.count_cmd('RCPT TO')}")
        c.check(srv.count_cmd("DATA") == 3, "服务端收到 3 次 DATA",
                f"实际 {srv.count_cmd('DATA')} 次")
        c.check(srv.count_cmd("QUIT") >= 3, "客户端正常 QUIT 断开",
                f"QUIT 次数={srv.count_cmd('QUIT')}")
        c.check(len(srv.received) == 3, "服务端完整收到 3 封邮件原文",
                f"收到 {len(srv.received)} 封")

        # ------------------------------------------------------------------
        # 用例 4：解析 .eml 校验报文内容
        # ------------------------------------------------------------------
        print("\n[4] 解析存盘 .eml 校验报文")
        names = ["change_mail.eml", "error_alert.eml", "test_mail.eml"]
        parsed = []
        for idx, fn in enumerate(names):
            path = os.path.join(SAMPLE_DIR, fn)
            raw = srv.received[idx]
            with open(path, "wb") as f:
                f.write(raw)
            msg = BytesParser(policy=default_policy).parsebytes(raw)
            parsed.append(msg)

            html_body = _html_part(msg)
            plain_body = _plain_part(msg)
            stem = fn[:-4]
            if html_body:
                with open(os.path.join(SAMPLE_DIR, stem + ".html"), "w",
                          encoding="utf-8") as f:
                    f.write(html_body)
            if plain_body:
                with open(os.path.join(SAMPLE_DIR, stem + ".txt"), "w",
                          encoding="utf-8") as f:
                        f.write(plain_body)
            print(f"    · {fn}  {len(raw)} 字节  "
                  f"subject={_decode_header(msg.get('Subject', ''))}")

        m_change, m_alert, m_test = parsed

        # --- 4.1 变更邮件 ---
        subj = _decode_header(m_change.get("Subject", ""))
        c.check(subj == "【湖南移动资费变更】新增 2 / 下架 1 / 修改 2 条 - 2026-11-29 16:00",
                "变更邮件 Subject 格式正确", subj)
        c.check(m_change.get("To") == ", ".join(TEST_TO), "变更邮件 To 头正确",
                str(m_change.get("To")))
        c.check(TEST_USER in (m_change.get("From") or ""), "变更邮件 From 头含发件账号",
                str(m_change.get("From")))
        c.check(m_change.get_content_type() == "multipart/alternative",
                "变更邮件是 multipart/alternative",
                m_change.get_content_type())
        types = [p.get_content_type() for p in m_change.walk()]
        c.check("text/plain" in types and "text/html" in types,
                "同时含纯文本与 HTML 两个版本", str(types))

        html_c = _html_part(m_change)
        plain_c = _plain_part(m_change)
        c.check('charset="utf-8"' in m_change.as_string().lower()
                or "utf-8" in str(m_change.get_payload(0).get("Content-Type", "")).lower(),
                "正文声明 UTF-8 编码")
        c.check("vold" in html_c and "text-decoration:line-through" in html_c.replace(" ", ""),
                "修改字段旧值带删除线样式")
        c.check("vnew" in html_c, "修改字段新值使用绿色样式")
        c.check("39元/月" in html_c and "49元/月" in html_c,
                "修改对比含旧值 39元/月 与新值 49元/月")
        c.check("动感地带青春卡19元档" in html_c, "新增条目出现在正文")
        c.check("全球通尊享288元档" in html_c, "下架条目出现在正文")
        c.check(html_c.count("资费标准") >= 3, "关键字段被列出")
        c.check("<style>" in html_c, "HTML 内联 <style> 存在")
        c.check("viewport" in html_c, "含 viewport 声明（手机可读）")
        c.check("新增 2" in plain_c or "【新增】2 条" in plain_c,
                "纯文本版本含新增统计")
        c.check("→" in plain_c, "纯文本修改对比用箭头表示")

        # --- 4.2 告警邮件 ---
        subj_a = _decode_header(m_alert.get("Subject", ""))
        c.check(subj_a.startswith("【湖南移动资费监控】抓取失败告警"), "告警邮件 Subject 正确",
                subj_a)
        html_a = _html_part(m_alert)
        c.check("503" in html_a and "HTTPError" in html_a,
                "告警正文含失败原因与技术细节")
        c.check("历史快照未受影响" in html_a, "告警正文说明快照未受影响")

        # --- 4.3 测试邮件 ---
        subj_t = _decode_header(m_test.get("Subject", ""))
        c.check(subj_t == "【湖南移动资费监控】测试邮件", "测试邮件 Subject 正确", subj_t)
        html_t = _html_part(m_test)
        c.check("配置已就绪" in html_t, "测试邮件说明配置已就绪")
        c.check(str(time.localtime().tm_year) in html_t, "测试邮件含当前时间")
        c.check(TEST_PASS not in m_test.as_string(),
                "邮件报文中不出现授权码明文")
        c.check("***@" in html_t, "测试邮件里邮箱地址已脱敏")

        # ------------------------------------------------------------------
        # 用例 5：超长报告的精简逻辑
        # ------------------------------------------------------------------
        print("\n[5] 超长报告精简（SHORT_ABOVE=15 / MAX_ITEMS_PER_GROUP=80）")
        srv.received.clear()
        big = big_report(120)
        ok_big = notifier.send_change_email(big)
        c.check(ok_big is True, "120 条新增仍能成功发送")
        c.check(len(srv.received) == 1, "服务端收到该封邮件")
        if srv.received:
            m_big = BytesParser(policy=default_policy).parsebytes(srv.received[0])
            html_b = _html_part(m_big)
            c.check("另有 40 条未列出" in html_b,
                    "超出 80 条时提示「另有 40 条未列出」",
                    [l for l in html_b.split("\n") if "另有" in l][:1])
            c.check(html_b.count("批量新增套餐") == 80,
                    "实际渲染 80 条（MAX_ITEMS_PER_GROUP）",
                    f"实际 {html_b.count('批量新增套餐')} 次")
            with open(os.path.join(SAMPLE_DIR, "change_mail_large.eml"), "wb") as f:
                f.write(srv.received[0])
            with open(os.path.join(SAMPLE_DIR, "change_mail_large.html"), "w",
                      encoding="utf-8") as f:
                f.write(html_b)
            print(f"    · change_mail_large.eml  {len(srv.received[0])} 字节")

        # ------------------------------------------------------------------
        # 用例 6：认证失败要快速失败、不重试 3 次
        # ------------------------------------------------------------------
        print("\n[6] 认证失败快速失败")
        SMTP.update({"password": ""})
        c.check(notifier.send_test_email() is False, "空授权码直接返回 False")

        # 让假服务器对 AUTH 一律回 535，验证「不重试连接、不抛异常」
        srv.reject_auth = True
        SMTP.update({"password": "wrong-auth-code"})
        conn_before = srv.count_cmd("CONNECT")
        mail_before = srv.count_cmd("MAIL FROM")
        t0 = time.time()
        try:
            r = notifier.send_test_email()
            elapsed = time.time() - t0
            c.check(r is False, "授权码错误时返回 False")
            c.check(elapsed < 5, "认证失败立即返回（未做 3 次重试）",
                    f"耗时 {elapsed:.2f}s")
        except Exception as e:
            c.check(False, "授权码错误时返回 False",
                    f"抛出了 {type(e).__name__}: {e}")
        conn_after = srv.count_cmd("CONNECT")
        c.check(conn_after - conn_before == 1,
                "认证失败只建立 1 条连接（不再重试 3 轮）",
                f"新增连接 {conn_after - conn_before} 条")
        c.check(srv.count_cmd("MAIL FROM") == mail_before,
                "认证失败后未继续 MAIL FROM")
        srv.reject_auth = False

        # ------------------------------------------------------------------
        # 用例 6b：535 后立即断连（QQ 真实行为）必须仍判为「认证失败」
        #   这是真实压测 smtp.qq.com 时暴露的缺陷：smtplib.login() 收到 535
        #   后对端立刻关闭连接，login() 抛的是 SMTPServerDisconnected，
        #   而 SMTPException 继承自 OSError，会被误翻译成「网络不通或被墙」。
        # ------------------------------------------------------------------
        print("\n[6b] 535 后断连必须识别为认证失败（QQ 真实行为）")
        srv.reject_auth = True
        srv.drop_after_auth_fail = True
        SMTP.update({"host": "127.0.0.1", "port": srv.port,
                     "user": TEST_USER, "password": "wrong-auth-code"})
        logs = []
        orig_log = notifier._log
        notifier._log = lambda m: logs.append(str(m))
        try:
            r = notifier.send_test_email()
            c.check(r is False, "535 后断连时返回 False")
            joined = "\n".join(logs)
            c.check("认证失败" in joined or "535" in joined,
                    "日志明确写出『认证失败/535』", joined.splitlines()[-1][:90]
                    if logs else "")
            c.check("网络不通" not in joined,
                    "日志没有误报成『网络不通或被墙』")
        except Exception as e:
            c.check(False, "535 后断连不抛异常",
                    f"抛出了 {type(e).__name__}: {e}")
        finally:
            notifier._log = orig_log
            srv.drop_after_auth_fail = False
            srv.reject_auth = False

        # ------------------------------------------------------------------
        # 用例 7：连不上服务器时应重试后返回 False，不抛异常
        # ------------------------------------------------------------------
        print("\n[7] 服务器不可达的容错")
        SMTP.update({"host": "127.0.0.1", "port": 9,   # discard 端口，必定连不上
                     "user": TEST_USER, "password": TEST_PASS})
        notifier.SMTP_RETRIES = 2
        notifier.RETRY_DELAY_SEC = 0
        try:
            r = notifier.send_error_alert("连不上测试")
            c.check(r is False, "服务器不可达时返回 False 且不抛异常")
        except Exception as e:
            c.check(False, "服务器不可达时返回 False 且不抛异常",
                    f"抛出了 {type(e).__name__}: {e}")
        finally:
            notifier.SMTP_RETRIES = 3

    finally:
        if not args.keep_server:
            srv.stop()
        else:
            print(f"\n    假服务器保持运行于 127.0.0.1:{srv.port}（Ctrl+C 退出）")
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                srv.stop()

        # 恢复环境
        SMTP.clear()
        SMTP.update(saved_smtp)

    # ------------------------------------------------------------------
    # 收尾
    # ------------------------------------------------------------------
    print("\n" + "=" * 66)
    print(f" 结果：{c.passed} 通过 / {c.failed} 失败"
          + ("　✅ 全部通过" if c.failed == 0 else "　❌ 存在失败用例"))
    print("=" * 66)
    print(f"\n产出目录：{SAMPLE_DIR}")
    for fn in sorted(os.listdir(SAMPLE_DIR)):
        p = os.path.join(SAMPLE_DIR, fn)
        print(f"  · {fn:<28} {os.path.getsize(p):>7} 字节")

    if c.failed:
        print("\n失败用例：")
        for ok, title, detail in c.results:
            if not ok:
                print(f"  ✗ {title}\n      {detail}")
    return 0 if c.failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
