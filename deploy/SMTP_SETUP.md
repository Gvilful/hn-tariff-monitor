# SMTP 发信配置与验证

本文档说明邮件通知模块如何配置、如何验证，以及当前的真实状态。

---

## 一、当前真实状态（务必先读）

| 项目 | 状态 |
|------|------|
| 到 `smtp.qq.com:465` 的网络连通性 | ✅ 通（TLSv1.3，证书 `*.mail.qq.com`） |
| SMTP 授权码 | ✅ **已配置且验证通过**（`.env` 中的 `SMTP_PASSWORD`，16 位 QQ 授权码） |
| 真实投递到 `your_account@qq.com` | ✅ **已成功**，并经 IMAP 在收件箱中核实 |
| 变更 / 告警 / 测试三类邮件 | ✅ 均已真实送达 |

> 说明：早期环境里没有任何 SMTP 凭据，真实发信一度阻塞在「缺少授权码」。
> 后来 `.env` 中出现了一份可用授权码，认证与真实投递已全部验证通过（详见第五节）。

**未经 IMAP 核实就不要声称"发送成功"**。SMTP 返回 `250` 只代表服务器**接收**了这封信，
不代表它进了收件箱（可能被过滤、被判垃圾邮件、或收件地址不存在而被静默丢弃）。

---

## 二、需要用户提供什么

只需要一样东西：

**QQ 邮箱的 SMTP 授权码**（不是 QQ 登录密码）。

获取方式：

1. 浏览器登录 <https://mail.qq.com>
2. 右上角 **设置** → **账号**（新版为「账号与安全」→「安全设置」）
3. 找到 **POP3/IMAP/SMTP/Exchange/CardDAV/CalDAV 服务**
4. 开启 **POP3/SMTP 服务** 或 **IMAP/SMTP 服务**（按提示做短信验证）
5. 点击 **生成授权码**，得到的 **16 位字符串** 就是需要填的值
   - 形如 `abcdwxyzefghijkl`，中间不要加空格
   - 只显示一次，请立刻复制

> ⚠️ 授权码等同密码。不要提交到 git、不要贴进聊天记录或 issue。

---

## 三、填在哪里

编辑项目根目录的 `.env`（该文件已被 `.gitignore` 忽略，权限 `600`）：

```ini
SMTP_HOST=smtp.qq.com
SMTP_PORT=465
SMTP_USER=your_account@qq.com
SMTP_PASSWORD=这里填16位授权码
SMTP_TO=your_account@qq.com
SMTP_FROM_NAME=湖南移动资费监控
```

要点：

- `SMTP_USER` 必须是**发信邮箱本身**，且与 `SMTP_PASSWORD` 属于同一账号。
  QQ 拒绝 `From` 与登录账号不一致的邮件（报 550）。
- `SMTP_TO` 可以是逗号分隔的多个收件人。**没有默认值**：不填时程序会报「收件人未配置」并拒绝发信，而不是发到某个写死的地址。
- 支持环境变量直接覆盖 `.env`（优先级：真实环境变量 > `.env` > 内置默认值）。
- 也可以写进 `config.json`，但 **推荐 `.env`**，避免配置文件被误提交。

---

## 四、填完怎么验证

在项目根目录执行，按顺序三步：

```bash
cd /root/workspace/hn-tariff-monitor

# 1) 只检查配置与网络，不发信
PYTHONPATH=src python3 -m hntariff.notifier --check

# 2) 真实发一封测试邮件（会真的投递）
PYTHONPATH=src python3 -m hntariff.notifier --test-mail

# 3) 只看渲染效果，不投递
PYTHONPATH=src python3 -m hntariff.notifier --dry-run change --out /tmp/preview.html
```

第 1 步应看到：

```
[notify] smtp_configured = True
[notify] 将连接 smtp.qq.com:465 (ssl=True, starttls=False)
```

第 2 步成功时输出：

```
[notify] 测试邮件已发送 → 2***@qq.com（smtp.qq.com:465，主题：【湖南移动资费监控】测试邮件）
[notify] 测试邮件发送成功，请查收（含垃圾箱）
```

**然后去 QQ 邮箱确认真的收到了**（含垃圾邮件箱）。收到即视为链路打通。

### 离线自测（不依赖真实网络与凭据）

```bash
python3 scripts/email_selftest.py
```

用本地假 SMTP 服务器跑完 `EHLO → AUTH → MAIL → RCPT → DATA → QUIT` 全流程，
并把邮件原文存到 `deploy/samples/*.eml`。当前 **55 项断言全部通过**。

---

## 五、本次真实验证记录

```
$ PYTHONPATH=src python3 -m hntariff.notifier --test-mail
[notify] 测试邮件已发送 → 2***@qq.com（smtp.qq.com:465，主题：【湖南移动资费监控】测试邮件）
[notify] 测试邮件发送成功，请查收（含垃圾箱）
```

再用同一授权码连 `imap.qq.com:993` 在收件箱中核实：

```
[#1594] Sun, 29 Nov 2026 16:30:29 +0800
   From: 湖南移动资费监控 <your_account@qq.com>
   Subject: 【湖南移动资费监控】测试邮件
   Content-Type: multipart/alternative; boundary="===============6960639664172619334=="
   纯文本长度: 298
   HTML 长度: 4316 bytes
   含 <style>: True
   含 站点按钮: True
```

结论：**邮件真的进了收件箱**，不是只收到一个 250 回执。

---

## 六、常见错误对照

| 现象 | 原因 | 处理 |
|------|------|------|
| `SMTP 认证失败（535）` | 填了登录密码而非授权码；或授权码失效 | 重新生成授权码 |
| 日志出现 `服务器在登录阶段主动断开连接` | **同上**，QQ 对错误凭据会「先回 535 再断开」 | 同上；这不是网络问题 |
| `连接 SMTP 服务器失败（网络不通或被墙）` | 端口/主机不通 | 查 `SMTP_HOST`/`SMTP_PORT`，确认网络 |
| `发件人被拒绝（550）` | `SMTP_USER` 与 `From` 不一致 | 让两者相同 |
| `TLS/SSL 握手失败` | 端口与加密方式不匹配 | 465 用 SSL；587 用 STARTTLS |

### 关于「535 之后断连」这个坑

QQ 邮箱在授权码错误时，会先返回 `535`，然后**立刻关闭连接**。
Python 标准库 `smtplib.login()` 此时抛的是 `SMTPServerDisconnected`，
真实原因（认证失败）被丢掉；而 `SMTPException` 又恰好继承自 `OSError`，
于是很容易被误判成「网络不通」——本项目早期版本就有这个缺陷。

现在的实现（`src/hntariff/notifier.py` 的 `_login()`）手工走 `AUTH LOGIN`，
逐条读回复以拿到准确的 `535`；`_describe_smtp_error()` 里
`SMTPServerDisconnected` 也排在 `OSError` **之前**判断。
`scripts/email_selftest.py` 的用例 `[6b]` 专门复刻这个行为做回归保护。

---

## 七、安全约定

- 授权码只从环境变量读取，代码中无任何硬编码。
- 日志输出收件人时做脱敏（`2***@qq.com`），不打印授权码。
- `.env` 权限 `600`，且已排除在版本控制外。
- 更换授权码后无需改代码，重启进程即可生效。

---

## 站点地址（邮件里「打开资费监控站点」按钮指向哪）

地址**不在 `.env` 里**，唯一真相源是：

```
deploy/site_url.txt
```

读取优先级：环境变量 `SITE_URL` > `deploy/site_url.txt` > `config.json` 的 `site_url`。

改地址：
```bash
echo "https://你的新地址" > deploy/site_url.txt
./run.sh build       # 重建站点数据，页脚地址同步
./run.sh checksite   # 五项核对
./run.sh test        # 发测试邮件，确认按钮指向新地址
```

**为什么要单独一个文件**：地址是部署产物，不是人写的配置。以前它在 `.env`、`config.json`、README 三处各有一份，换一次要改三遍还容易漏。现在部署脚本成功后会自己改写这一个文件。

**为什么改完不用重启监控**：`config.get_site_url()` 在每次渲染邮件时重新读文件，不是启动时定死的模块常量。常驻进程也能立刻用上新地址。

### 固定地址（已完成）

当前站点已发布到 **GitHub Pages**：<https://Gvilful.github.io/hn-tariff-monitor/>
永久地址、与本机进程无关，每轮抓完自动推送。重跑发布用：

```bash
./run.sh ghpages
```

只有想绑**自有域名**时才需要换到 Cloudflare Pages（`./run.sh publish`），需要
`CLOUDFLARE_API_TOKEN` 与 `CLOUDFLARE_ACCOUNT_ID` 两个凭据，步骤见 README 第五节 A2。

不想注册账号就用 `./run.sh tunnel`，域名仍会变但配置会自动跟着改，不留死链。
