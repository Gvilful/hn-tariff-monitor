# 湖南移动资费监控

> **本项目监控的来源是中国移动统一资费公示专区（湖南，`province=731`）中「省级资费」的六个分类，共 1546 条在售资费；检查频率为每 3 小时一次。**

参照 [Evilful12/China-Mobile-6G](https://github.com/Evilful12/China-Mobile-6G) 的技术栈与字段设计改造：Python（仅依赖 `pycryptodome`）+ 静态站点，沿用其 AES-128-CBC 直连接口的方案，把监控对象从「全网 6G 资费」换成「湖南省级资费」，并补上了限流抖动下的防误报机制。

---

## 一、访问链接

**https://Gvilful.github.io/hn-tariff-monitor/**

站点内容：
- 当前湖南移动资费一览（1546 条，支持关键词搜索 + 归属/资费类型筛选 + 分页加载）
- 按时间倒序的变更记录，每条含「变化前 → 变化后」逐字段对比
- 最近一次抓取时间与抓取状态

> ✅ 该地址托管在 GitHub Pages 上，**永久不变**，重启监控进程或换设备都不影响。
> 常驻监控每轮抓取后会通过 Git Data API 自动把 `site/` 推到 `gh-pages` 分支，
> 所以线上的「最近一次抓取时间」会跟着刷新，不会停在手工发布那一刻。
> 任何时候用 `./run.sh checksite` 确认是否还活着（五项核对：可达性、地址一致性、隧道、**数据新鲜度**、邮件按钮）。

## 二、抓取方式与监控对象

### 为什么不用爬页面
湖南移动的资费页是 JS 渲染的，且 `hn.10086.cn` 直接返回 `412`（反爬）。原项目的做法是**绕过页面直连它背后的 XHR 接口**，本项目沿用这一思路。

| 项 | 值 |
|---|---|
| 接口 | `https://h.app.coc.10086.cn/website/nrapigate/nrtariff/new/Tariff/getTariffListInfo` |
| 页面（Referer） | `https://h.app.coc.10086.cn/cmcc-app/pc-pages/tariffZonePers.html?pageId=834148205904408576&prov=731&channelId=P00000010677` |
| 加密 | AES-128-CBC，PKCS7 填充，密文转**大写 hex**；响应 `{"body":"<hex>"}` 解密后得明文 JSON |
| 分类 | `type1`(1个人/2政企) × `type2`(1套餐/2加装包/3营销活动)，共 6 类 |
| 省级标识 | `province=731`、`tariffAttr=2`（`tariffAttr=1` 是全网资费） |

### 实测在售数量（湖南省，共 1546 条）

| 分类 | 条数 |
|---|---|
| 个人资费 · 套餐 | 94 |
| 个人资费 · 加装包 | 709 |
| 个人资费 · 营销活动 | 543 |
| 政企资费 · 套餐 | 39 |
| 政企资费 · 加装包 | 104 |
| 政企资费 · 营销活动 | 57 |
| **合计** | **1546** |

### 两个必须处理的技术坑

1. **TLS legacy renegotiation**：源站要求不安全的重协商补偿。Node 的 `fetch` 无论怎么配 `OPENSSL_CONF` 和 `--openssl-config` 都报 `unsafe legacy renegotiation disabled`；**只有 Python 可行**——`ssl.SSLContext.options |= ssl.OP_LEGACY_SERVER_CONNECT`，配合 `deploy/openssl_legacy.cnf`。这是本项目选 Python 而非 Node 的硬原因。
2. **源站按 IP+UA 限流**：连续请求过快会返回**残缺子集**而不是报错。实测同一天两次抓取分别拿到 1630 条和 1546 条（差 84 条）。若不处理，会被误判成「84 个套餐下架」。

### 限流抖动 → 防误报三道护栏

这是本项目相对原项目最主要的增强，因为**源站的不稳定会直接污染「变更」这个概念**：

1. **条数骤减护栏**：本轮总数 < 上轮 85% 时，判定为「抓取不全」，**不覆盖基线、不发变更邮件**，改发「抓取异常」告警。
2. **下架二次确认**：一旦比对出「下架」，立即再抓一整轮复核；第二轮又出现的条目判定为限流抖动，**不计入下架**，并以复核结果重建基线。只有两轮都找不到才算真下架。
3. **分类间隔 + UA 池 + 重试换 UA**：分类间 `sleep 3s`，12 个移动端 UA 轮换（源站按 IP+UA 指纹分配配额池）。单个请求失败时退避重试 4 次，且**每次重试都换一个不同的 UA**；HTTP 200 但分类数据为空也按失败进入同一套重试——这是关键：源站按 UA 指纹限流，用同一个 UA 连续重试必然连败（实测曾出现某分类连续 4 次 `SSLV3_ALERT_HANDSHAKE_FAILURE` 而失败告警），换 UA 等于换配额池才能真正重试成功。

### 登录/验证码情况
目标是**公开的资费公示页面**，无需登录、无验证码。接口需要移动端 UA 与 Referer，但都是公开值。因此不存在「因登录受限而抓不到」的问题。

## 三、代码结构

```
hn-tariff-monitor/
├── src/hntariff/
│   ├── config.py        配置（环境变量 > .env > config.json > 默认值）
│   ├── fetcher.py       AES 加解密 + 六大类抓取 + 字段映射 + TLS 兼容
│   ├── diff.py          差异引擎：字段分级（core/minor/ignore）+ 归一化
│   ├── snapshot.py      基线 / 变更历史 / 运行记录 / 每版留档，原子写入
│   ├── notifier.py      SMTP 发信：变更邮件 / 故障告警 / 测试邮件（含重试）
│   ├── build_site.py    渲染 site/data/*.json
│   ├── publish.py       推送到 GitHub Pages（每轮自动，失败不影响主流程）
│   ├── state_store.py   快照存进 state 分支（Actions 无状态环境靠它记住上一版）
│   └── main.py          编排：拉状态→抓取→比对→复核→通知→建站→发布→回写状态
├── site/                静态前端（index.html / app.js / style.css / data/）
├── snapshots/           baseline.json + history.json + runs.json + versions/
├── .github/workflows/
│   └── monitor.yml      **GitHub Actions 定时任务**（每 3 小时，当前运行方式）
├── scripts/
│   ├── email_selftest.py            假 SMTP 全流程自检（55 项断言）
│   ├── checksite.py                 健康检查（五项核对，可 --fix）
│   ├── verify_live_site.js          jsdom 渲染**线上**站点，确认页面真能显示
│   ├── set_token.py                 安全写入 .env 凭据（从 stdin 读，先校验后落盘）
│   ├── set_secrets.py               把 SMTP 配置写进仓库 Secrets（libsodium 加密）
│   ├── workflow_gate.py             把 state 同步结果翻译成 Actions 的成败与摘要
│   ├── push_code.py                 推源码到仓库（逐文件扫凭据，命中即中止）
│   ├── activate_actions.sh          把 deploy/actions/ 的工作流装到 .github/
│   ├── publish_github_pages.sh      一键发布到 GitHub Pages（**站点托管方案**）
│   ├── publish_cloudflare_pages.sh  备选：Cloudflare Pages（要绑自有域名时用）
│   ├── publish_surge.sh             留档：surge.sh（已实测不可用）
│   └── watch_tunnel.sh              留档：临时隧道域名守护（已停用）
├── deploy/              openssl_legacy.cnf / SMTP_SETUP.md / site_url.txt / samples/
│   └── actions/         monitor.yml 副本（推 workflow 需 workflows 权限，先放这）
├── run.sh               init | once | loop | test | build | checksite | verify
│                        | ghpages | publish | surge | tunnel | keepalive
│                        | activate-actions | pushcode
├── .env                 本地凭据（已 gitignore，权限 600）
└── config.example.json  配置样例
```

### 数据模型（沿用原项目字段设计，21 个字段）

`资费标准 / 方案编号 / 资费类型 / 归属 / 适用范围 / 适用地区 / 销售渠道 / 上线日期 / 下线日期 / 有效期限 / 在网要求 / 退订方式 / 违约责任 / 国内通话 / 国内通用流量 / 定向流量 / 宽带 / 移动高清 / 权益 / 超出资费说明 / 其他服务内容`

### 只对「实质变化」发邮件

| 级别 | 字段 | 行为 |
|---|---|---|
| `core`（实质） | 资费标准、资费类型、归属、国内通话、国内通用流量、定向流量、宽带、移动高清、有效期限、上线日期、下线日期 | **发邮件** |
| `minor`（描述） | 适用范围、适用地区、销售渠道、在网要求、退订方式、违约责任、权益、超出资费说明、其他服务内容、方案编号 | 入库，**不发邮件** |
| `ignore` | 源站内部字段（bossid/id/seqno/reporterStaff 等） | 直接丢弃 |

字段值比对前统一做归一化（NFKC 全角转半角、去空白、标点统一），所以 `39元/月` 与 `39 元 / 月`、`100GB` 与 `１００GB` 判定为**无变化**——排版噪声不会触发告警。

### 抓取失败一定告警
任何分类失败都会记入 `errors` 并置 `ok=False`，本轮**跳过比对、不覆盖基线**，单独发「抓取失败告警」邮件，绝不会静默跳过，也不会把抓取残缺当成资费下架。

### 配置热加载（改 `.env` 不用重启）
常驻进程每轮抓取开始时调 `config.refresh_if_changed()`，比对 `.env` 的修改时间；变了就重读并刷新 `GH_TOKEN` / `GH_REPO` / `GH_BRANCH` / `HN_AUTO_PUBLISH` / 检查频率 / SMTP 配置。日志会打印：

```
[config] 检测到 .env 有改动，已重新加载（GH_TOKEN 已配置，自动推送 开，收件人 1 个，频率 6.0 小时）
```

实现上有一处容易踩的坑：`SMTP` 是**原地 `update()`** 而不是重新赋值——`notifier.py` 里是 `from hntariff.config import SMTP`，持有的是 dict 引用，重新赋值会让它继续用旧配置。这一点已用 `id()` 断言验证过（热加载前后 `id(SMTP)` 不变）。

## 四、本地运行

```bash
cd hn-tariff-monitor
pip install -r requirements.txt        # 仅 pycryptodome

cp config.example.json config.json      # 按需修改
cp .env.example .env                    # 填 SMTP 凭据

./run.sh init     # 首次建基线（会发一封确认邮件）
./run.sh once     # 抓一次并比对
./run.sh loop     # 常驻，每 3 小时一次
./run.sh test     # 只发一封测试邮件
./run.sh build    # 只重建站点数据
./run.sh checksite # 五项健康检查（可达 / 地址一致 / 数据新鲜度 / 邮件按钮 / 隧道）
./run.sh verify    # 用 jsdom 渲染线上站点，确认页面真能显示（需 node）
```

本地预览站点：
```bash
python3 -m http.server 8899 --directory site
# 打开 http://127.0.0.1:8899
```

邮件模块自检（不需要任何真实凭据，本地假 SMTP 跑完整 EHLO→AUTH→DATA）：
```bash
python3 scripts/email_selftest.py      # 55 项断言，产出 deploy/samples/*.eml
```

日常自检三连（改完东西跑一遍就够了）：
```bash
python3 scripts/email_selftest.py      # 邮件渲染与重试逻辑
./run.sh checksite                     # 线上可达 + 数据是否还在更新
./run.sh verify                        # 线上页面渲染是否正常
```

## 五、部署与长期稳定地址

站点是纯静态文件（`site/` 目录），没有后端，任何静态托管都能直接用。

### 地址是怎么来的（单一真相源）

以前地址散落在 `.env`、`config.json`、README 三处，换一次要改三个地方，还容易漏。现在只认**一个文件**：

```
deploy/site_url.txt          ← 唯一真相源（一行地址，# 开头为注释）
```

读取优先级：`环境变量 SITE_URL` > `deploy/site_url.txt` > `config.json` 的 `site_url`。

`config.py` 里的 `get_site_url()` 会在**每次调用时**重新读文件，不是启动时定死的常量。这一点很关键——常驻监控进程不需要重启就能用上新地址，邮件按钮不会停留在旧域名。

改地址就一条命令：

```bash
echo "https://你的新地址" > deploy/site_url.txt
./run.sh build      # 重建站点数据，让页脚地址同步
./run.sh checksite  # 五项核对确认没问题
```

### A0. 当前运行方式：GitHub Actions 定时跑（不依赖本机）——**已启用，云端首跑成功（run #2 全步骤 success）**

> 2026-12-02 18:56 实测：手动 dispatch 触发，checkout → 装依赖 → 拉 state → 抓取 1537 条 → 比对无变化（正确跳过发信）→ 建站 → 回写 state → 发布（纯增量 1 个文件）→ 汇总，全部 success。
> **本地 `./run.sh loop` 已停止**，不要再同时跑两边（state 同步能防止大部分重复报警，但没必要冒这个险）。

**为什么改成这个**：之前是手机上的常驻进程 `./run.sh loop`，但 Android 会因内存紧张把整个 proot 容器回收，进程和容器一起消失；容器里没有 crond，没人能把它拉起来。**历史上四次停更（11-30、12-01、12-02 各一次、12-02 再次）全是这个原因**，日志每次都停在上一轮末尾、没有 traceback，`who -b` 的启动时间却没变——说明是 App 容器重启而不是手机重启。

GitHub Actions 的 runner 在云端，手机锁屏、App 被杀、设备重启都不影响。

```
.github/workflows/monitor.yml    每 3 小时跑一次 ./run.sh once
```

**状态怎么跨轮保留**（这是整件事的关键）：runner 每轮都是全新容器，本地 `snapshots/` 不存在。不处理的话每轮都会走「首次建立基线」分支，**永远比不出变化、永远不发邮件**。所以：

```
state 分支
  snapshots/baseline.json        上一版资费（约 2MB）
  snapshots/history.json         变更历史
  snapshots/runs.json            每轮运行记录
  deploy/.publish_state.json     发布缓存（靠它跳过未变文件）
```

每轮流程：`state_store.pull()` → 抓取比对发信 → `state_store.push()`（增量，内容没变就不产生提交）。

> 增量判断对 `baseline.json` 的 `timestamp` 做了归一化（抹掉再比 sha），所以
> 「资费没变」的轮次不会把 2MB 的基线重传一遍。副作用是 state 分支上那份
> baseline 的 `timestamp` 会停在最后一次**内容真的变了**的时刻，而 `runs.json`
> 是逐轮追加、每轮都会更新——比对只看 `items`，不受影响。

**实测踩到的两个坑**（都已修）：

| 坑 | 现象 | 原因 |
|---|---|---|
| Contents API 读大文件 | `baseline.json` 还原成 **0 字节**，每轮都当首次建基线 | 该接口对 >1MB 的文件**不返回 `content` 字段**，静默拿到空内容。改走 Git Data API 的 tree+blobs（上限 100MB） |
| 发布缓存没持久化 | 每轮重传 1.8MB 的 `current.json`，省流量优化白做 | runner 里没有 `deploy/.publish_state.json`，增量判断失效。已把它纳入 state 分支 |

**启用步骤**（两步，都在网页上）：

1. 仓库 → Settings → Secrets and variables → Actions → New repository secret，加 5 个：
   `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASSWORD` / `SMTP_TO`
   （有 `scripts/set_secrets.py` 可以自动写，但要 token 带 Secrets 权限）
2. 仓库 → Actions → 左侧「资费监控」→ Run workflow，手动跑一次确认

**本地进程要不要继续跑**：不要。两边同时跑会各自抓取、各自发信，同一处变化可能收到两封邮件。如果临时想用本地跑，先停 Actions（Actions 页面右上 Disable workflow），并保证 `HN_STATE_SYNC` 开着——state 分支是两边共用的唯一真相源。

#### 调度怎么保证：定时链（ticker），不押在 GitHub 的 cron 上

2026-12-03 实测：`schedule: 0 1,7,13,19 * * *` 挂了 14 小时，GitHub 的调度器**一次都没触发**（runs 列表里 `event=schedule` 是 0 条，而手动 dispatch 一直可靠）。所以更新节奏不依赖它，改为自链：

```
monitor 每轮结束 ──spawn──▶ ticker 睡 3 小时 ──▶ ticker 再睡/续链 ──▶ 到点 dispatch 下一轮 monitor
```

- `ticker.yml`（定时链）：单段最多睡 3 小时（job 上限 6 小时的一半），到点先看 10 分钟内有没有**任何方式**（含 cron 的 schedule）触发过（去重），没有才 dispatch monitor。
- `monitor.yml` 末尾的 `spawn`（续链）job：无论本轮成败都拉起新 ticker；已有 ticker 在睡就不重复。
- `schedule` cron 保留作兜底；链条断了还能手动 dispatch 或本地 `./run.sh once` 接上。
- ⚠️ 踩过的坑（2026-12-03，已修，缺陷 #33）：ticker 续链时查「是否已有 ticker 在睡」没排除自己，首跳即断链、15:00 时段无人触发。现在续链判断排除自己的 run_id，dispatch 失败重试 5 次并标红。
- 公开仓库 Actions 免费，睡 3 小时不花一分钟配额。

### 方案对比

| 方案 | 域名是否永久 | 要账号吗 | 免费额度 | 本项目适配度 |
|---|---|---|---|---|
| **GitHub Actions** ← **当前运行方式** | ✅ 不涉及域名，只负责定时抓取 | 要（已有） | public 仓库**不计量**分钟数 | ⭐ **已采用**：跑在云端，手机被回收也不影响，见 A0 |
| **GitHub Pages** ← **站点托管** | ✅ 永久 `https://gvilful.github.io/hn-tariff-monitor/` | 要（已有） | 1GB、100GB/月 | ⭐ **首选**：只需一个 token，不需要 OAuth 页面，脚本一次跑通 |
| **Cloudflare Pages** | ✅ 永久 `<项目>.pages.dev` | 要（免费注册） | 无限带宽、500 次部署/月 | 次选：要两个凭据，但能绑自有域名 |
| ~~surge.sh~~ | 理论上永久 | 要 | — | ❌ **已实测不可用**，见下方说明 |
| 临时隧道（已停用） | ❌ 重启即换域名 | 不要 | 无保证 | 仅过渡用；已不再需要 |

**为什么把 GitHub Pages 排第一**：你已经能登录 GitHub，这条路径只需要在网页上点几下生成一个 token，全程不涉及任何限时授权的 OAuth 页面——也就不会再出现「登录 404」。Cloudflare Pages 要两个凭据，但如果你以后想绑自己的域名，它是唯一选择。

### A1. 首选：GitHub Pages（只需一个 token）——已完成

```bash
# 1) 在 .env 里填 token（获取方式见文末第十二节）
#    GH_TOKEN=github_pat_xxxxxxxx

# 2) 一条命令发布
./run.sh ghpages

# 或指定仓库名
./run.sh ghpages 你的用户名/hn-tariff-monitor
```

**token 写进 `.env` 的推荐方式**（会先校验再落盘，token 只从 stdin 读，不进命令行历史）：

```bash
python3 scripts/set_token.py --repo 你的用户名/hn-tariff-monitor
# 按提示粘贴 token，回车，Ctrl+D 结束输入
```

脚本会：校验 token → 建仓库（已存在则复用；空仓库会先用 Contents API 建一次初始提交，否则 Git Data API 全部返回 `409 Git Repository is empty`）→ 用 Git Data API 上传 `site/` → **读取 Pages 现状**（已指向 `gh-pages` 就跳过写入，这样即使 token 没有 Administration 权限也能正常发布；只有首次启用或要改分支时才真的写 Pages 配置）→ 等生效（探活时不仅看 HTTP 200，还要等线上那份 `latest.json` 里的 `site_url` 变成新地址，以免 CDN 还在发旧数据就误报成功）→ **把 `https://<用户名>.github.io/<仓库>/` 写入 `deploy/site_url.txt`** → 重建站点数据。

- 地址形如 `https://你的用户名.github.io/hn-tariff-monitor/`，**重启不变**
- 首次发布 GitHub 需 1–3 分钟才生效，脚本探活不到会提示「稍后自行访问」，属正常
- **不需要 git 命令行凭据**：全部走 REST API 提交 blob/tree/commit，不动你的其他仓库

#### 发布后是自动更新的

配置了 `GH_TOKEN` 之后，常驻监控**每轮抓取结束都会自动再推一次**（`hntariff/publish.py`），
所以线上的「最近一次抓取时间」会跟着监控走，不会停在手工发布那一刻。

```
[build] 站点数据已生成：1546 条资费 / 0 条变更记录
[publish] 已发布到 Pages（1 个文件变更，commit 300ca25764）
```

#### 省流量：只推真正变了的文件

`publish.py` 不会每轮把整个站点重传一遍，而是拿本地每个文件的 Git blob sha
与线上对比，**只上传内容变了的**；一个文件都没变就不产生提交，也不触发 Pages 构建。

`data/current.json` 有 1.8MB，里面有个 `updated` 时间戳每轮都变（但前端从不读它，
时间以 `data/latest.json` 为准）。如果原样比对，这个文件每轮都会"变"、每轮全量重传。
所以 `publish.py` 在**判断是否变化时**把易变字段归一化（`_stable_blob()`），
并用本地状态文件 `deploy/.publish_state.json` 记住上次发布的内容指纹。

实际效果（真实日志）：

| 情况 | 上传文件数 | 说明 |
|---|---|---|
| 资费没变 | 1（`data/latest.json`，772 字节） | 只需刷新抓取时间 |
| 资费有变 | 2（`latest.json` + `current.json`） | 数据确实变了才传 1.8MB |
| 什么都没变 | 0 | 不产生提交 |

`deploy/.publish_state.json` 是本地缓存（只有文件路径和 sha，**不含任何凭据**），
丢了不影响正确性，只是下一轮会多重传一次。

想关掉自动推送（比如改成定时 `./run.sh ghpages`）：

```bash
HN_AUTO_PUBLISH=0
```

发布失败**不影响**抓取、比对和发信——主流程已完成，`[publish] 发布失败：…` 只是日志一行。
需要的话可用 `PYTHONPATH=src python3 -m hntariff.publish` 单独重试一次，它会打印结构化的成功/失败结果。

> 若你不想暴露在公开仓库：GitHub Pages 免费版要求仓库公开。站点内容只有从移动官网抓来的公示资费数据，**不含任何密钥、邮箱、授权码**。

### A2. 次选：Cloudflare Pages（可绑自有域名）

```bash
./run.sh publish                  # 默认项目名 hn-tariff-monitor
./run.sh publish 换个项目名        # 名字被占用时
```

脚本会：检查/创建项目 → 上传 `site/` → 等待生效 → **自动把 `https://<项目名>.pages.dev` 写入 `deploy/site_url.txt`** → 重建站点数据。

需要的两个凭据见文末第十二节。之后每次资费变化只需再跑一次 `./run.sh publish`，**地址不变**。

无论走 A1 还是 A2，以后每次站点重建后地址都固定在 `deploy/site_url.txt` 里，邮件按钮长期可用。

### B. 过渡方案：隧道守护（仅在没有账号时用）

> ⚠️ **现在不需要了**：本项目已用 GitHub Pages 发布永久地址，隧道守护和本地静态服务都已停止。
> 若你以后想临时给别人看一版，再用这个。

如果你暂时没有托管账号，可以用守护脚本把「重启换域名」的破坏降到最低：

```bash
nohup ./run.sh tunnel > /tmp/tunnel-watch.log 2>&1 &
```

它会：起隧道 → 从日志解析新域名 → **若与 `site_url.txt` 不同就自动写回并重建站点** → 隧道退出后按退避重启（2s→60s 封顶）。

注意这**不是永久固定**，域名重启后仍会变；但它保证了「地址变了，配置和邮件按钮会跟着自动改，不会留下死链」。已隔离验证：旧域名 `old-dead-domain` 被正确替换为新域名，注释头保留。

### C. 任何时候都能自查是否还活着

```bash
./run.sh checksite          # 五项核对
./run.sh checksite --fix    # 仅临时隧道场景：从隧道日志捞回最新地址
```

五项核对：① 地址是否可达 ② 站点数据里的 `site_url` 与文件是否一致 ③ 隧道日志最新地址与配置是否一致（**当前是永久地址，这项自动跳过并显示「无需比对隧道日志」**）④ **数据新鲜度**——`latest.json` 里的抓取时间距今超过 `2 × 检查频率`（默认 6 小时）就判过期，说明监控进程很可能已经停了 ⑤ 邮件模板实际渲染出什么。退出码 0=正常、1=异常，可挂 cron。

> 第 ④ 项是必须的：站点托管在 GitHub Pages，**监控进程死了页面照样能打开**，只是「最近一次抓取时间」停住不动。只查「可达」的话，进程静默退出完全没人知道。看到 `⚠ 数据已 X 小时没更新` 就说明进程没了，按提示重启即可。

### 重启后怎么确认链接没变

**现在重启根本不会改变地址**——站点在 GitHub Pages 上，和本机进程无关。想确认只需：

```bash
./run.sh checksite
```

看到这五行就一切正常：

```
✓ 可达：HTTP 200，1546 条资费，抓取状态 正常，更新于 …
✓ 站点数据里的地址与配置文件一致
✓ 当前是永久地址，无需比对隧道日志
✓ 数据新鲜：0.3 小时前更新（阈值 6 小时）
✓ 邮件按钮将指向：https://gvilful.github.io/hn-tariff-monitor
```

也可以直接杀掉监控进程再启动，然后看首屏的 `站点地址 :` 一行——它仍会是 `https://gvilful.github.io/hn-tariff-monitor`。

## 六、配置说明

三层优先级：**环境变量 > `.env` 文件 > `config.json` > 内置默认值**。

### 改监控对象
改 `config.json`（或对应环境变量）：

| 想改什么 | config.json 键 | 环境变量 |
|---|---|---|
| 换省份 | `province_code` / `province_name` | `HN_PROVINCE_CODE` |
| 监控全网资费而非省级 | `tariff_attr` 改成 `"1"` | `HN_TARIFF_ATTR` |
| 换接口地址 | `api_url` | `HN_API_URL` |
| 换展示名称 | `source_name` / `source_page` | `HN_SOURCE_NAME` / `HN_SOURCE_PAGE` |

省级代码参考：`731` 湖南、`711` 湖北、`551` 安徽、`571` 浙江、`731` 等按移动省公司编码填写。

### 改收件邮箱
`.env` 里 `SMTP_TO`，多个收件人用逗号分隔：
```
SMTP_TO=your_account@qq.com,another@example.com
```

### 改站点地址
改**一个文件**就行，不用碰 `.env` 和 `config.json`：
```bash
echo "https://你的新地址" > deploy/site_url.txt
./run.sh build && ./run.sh checksite
```
优先级 `环境变量 SITE_URL` > `deploy/site_url.txt` > `config.json` 的 `site_url`。
邮件按钮与站点数据都读这个值，且是**渲染时动态读**，改完不必重启监控进程。

### 改检查频率
`.env` 里 `HN_CHECK_INTERVAL_HOURS`，支持小数：
```
HN_CHECK_INTERVAL_HOURS=3      # 每 3 小时
HN_CHECK_INTERVAL_HOURS=0.5    # 每 30 分钟
```
> 不建议低于 1 小时：源站有 IP 限流，抓得太勤会更多触发残缺返回，反而增加误报风险。

### 其他可调项
| 键 | 默认 | 说明 |
|---|---|---|
| `HN_FETCH_INTERVAL_SEC` | 3.0 | 分类间请求间隔，调大更稳 |
| `HN_HTTP_RETRIES` | 4 | 单请求重试次数 |
| `HN_HTTP_TIMEOUT` | 30 | 单请求超时（秒）。与 `HN_HTTP_RETRIES` 一起决定最坏耗时，改大要把 workflow 的 `timeout-minutes` 一起调大 |
| `HN_ALERT_COOLDOWN_HOURS` | 6 | 同一类抓取失败在多少小时内合并告警；成功一轮后立即重置，设 0 关闭合并 |
| `HN_MAIL_HEARTBEAT` | false | 无变化时也发心跳邮件 |
| `HN_KEEP_HISTORY` | 200 | 变更历史保留条数 |
| `HN_SITE_URL_FILE` | `deploy/site_url.txt` | 站点地址文件位置（一般不用改） |
| `HN_SITE_PORT` | 8899 | 本地静态服务端口 / 隧道指向端口 |
| `HN_TUNNEL_LOG` | `/tmp/tunnel.log` | 隧道日志位置（checksite 从这里捞域名） |
| `GH_TOKEN` | 空 | GitHub Personal Access Token，`./run.sh ghpages` 用。填了才能发到 GitHub Pages |
| `GH_REPO` | 空 | 目标仓库 `用户名/仓库名`；留空则用 `<你的用户名>/hn-tariff-monitor` |
| `GH_BRANCH` | `gh-pages` | 发布到的分支名 |
| `HN_AUTO_PUBLISH` | `1` | 每轮抓取后自动推送到 Pages；填 `0` 关闭 |
| `HN_PUBLISH_TIMEOUT` | `40` | 单次发布请求超时（秒） |
| `HN_PUBLISH_RETRIES` | `3` | GitHub API 网络失败重试次数（只重试网络错误与 5xx，4xx 不重试） |
| `HN_PUBLISH_BACKOFF` | `2` | 重试退避基数（秒），第 n 次等 n×基数 |
| `HN_STATE_BRANCH` | `state` | 存快照的分支名（Actions 无状态环境靠它记住上一版） |
| `HN_STATE_SYNC` | `1` | 是否在本地进程里也同步 state 分支；`0` 关闭（纯本地用） |
| `HN_STATE_PULL` | `1` | 每轮开头是否从 state 分支拉基线；Actions 里设 `0` 避免重复拉 |
| `HN_STATE_TOKEN` | 空 | 读写 state 分支的 token；Actions 里用 `GITHUB_TOKEN` |
| `HN_STATE_COMMIT_MSG` | 更新监控状态 | state 分支的提交信息 |
| `CF_PAGES_PROJECT` | `hn-tariff-monitor` | Cloudflare Pages 项目名 |
| `CLOUDFLARE_API_TOKEN` | 无 | Pages 发布凭据（见文末） |
| `CLOUDFLARE_ACCOUNT_ID` | 无 | Pages 账号 ID（见文末） |

密钥与凭据全部走环境变量/`.env`，**代码与 `config.json` 里没有任何硬编码凭据**；`.env` 已加入 `.gitignore`（权限 600）。

> 站点地址不在 `.env` 里（原 `SITE_URL=` 一行已注释），避免与 `deploy/site_url.txt` 两处打架。若你确实想临时钉死某个地址，取消 `.env` 里那行注释即可覆盖文件值。

### 全部子命令
| 命令 | 作用 |
|---|---|
| `./run.sh init` | 首次初始化：抓一轮、建基线、发一封测试邮件 |
| `./run.sh once` | 手动跑一轮（抓取 → 比对 → 有变化发信 → 建站 → 推送） |
| `./run.sh loop` | 常驻监控，每 `HN_CHECK_INTERVAL_HOURS` 小时一轮（**已停用——Actions 接管，勿两边同跑**；SMTP 未配置时拒绝启动） |
| `./run.sh test` | 只发一封测试邮件，验证 SMTP 与邮件按钮 |
| `./run.sh build` | 只重新生成站点数据，不抓取、不发信 |
| `./run.sh ghpages` | **发布到 GitHub Pages（站点托管）**，幂等，可重复执行 |
| `./run.sh activate-actions` | 把 `deploy/actions/monitor.yml` 装到 `.github/workflows/` 并推送 |
| `./run.sh pushcode` | 把源码推到仓库 `main`（逐文件扫凭据，命中即中止） |
| `./run.sh checksite` | 五项核对站点与数据是否正常，退出码 0/1 |
| `./run.sh checksite --fix` | 地址死了就自动从隧道日志恢复 |
| `./run.sh verify` | 用 jsdom 渲染**线上**站点，断言条数/页数/JS 错误（条数对线上真值比对，不写死数字） |
| `./run.sh publish` | 发布到 Cloudflare Pages（备选，需两个凭据） |
| `./run.sh surge` | 发布到 surge.sh（**已实测不可用**，仅留档） |
| `./run.sh tunnel` | 隧道守护（**已停用**），地址变化自动同步配置 |

**`--once` 的退出码**（Actions 靠它判断这一轮是否成功）：

| 码 | 含义 | 说明 |
|---|---|---|
| 0 | 正常 | 建立基线 / 有变更且已通知 / 无变化 |
| 2 | SMTP 未配置 | 没有收件人等于没在监控，直接失败而不是假装成功 |
| 3 | 快照同步失败 | state 分支读不到或写不回 |
| 4 | 抓取失败 | 已发告警邮件，但 job 也要红，否则连续失败一直是绿灯 |
| 5 | 数据疑似不全 | 总量/分类骤减、下架复核未通过 —— 本轮没比对成事 |
| 6 | 变更通知没发出去 | 变更还压在基线里，下一轮会自动重试 |

## 七、真实测试邮件结果

已用真实 QQ 邮箱 SMTP（`smtp.qq.com:465`）发信成功，**共 10 封全部送达 your_account@qq.com**。
下表不是「发送成功」的日志，是用 IMAP（`imap.qq.com:993`）**实际读回收件箱**逐封核对的主题与时间：

| # | 收件箱编号 | 时间 | 类型 | 主题 |
|---|---|---|---|---|
| 1 | 1594 | 16:30:29 | 测试邮件 | `【湖南移动资费监控】测试邮件` |
| 2 | 1595 | 16:42:36 | 测试邮件 | `【湖南移动资费监控】测试邮件` |
| 3 | 1596 | 16:45:24 | **抓取失败告警** | `【湖南移动资费监控】抓取失败告警 - 2026-11-29 16:45` |
| 4 | 1597 | 16:57:46 | **资费变更** | `【湖南移动资费变更】新增 1 / 下架 1 / 修改 2 条 - 2026-11-29 17:00` |
| 5 | 1598 | 17:30:53 | **抓取失败告警** | `【湖南移动资费监控】抓取失败告警 - 2026-11-29 17:30` |
| 6 | 1599 | 17:35:46 | 测试邮件 | `【湖南移动资费监控】测试邮件` |
| 7 | 1600 | 18:47:35 | 测试邮件 | `【湖南移动资费监控】测试邮件` |
| 8 | 1603 | 20:13:10 | 测试邮件 | `【湖南移动资费监控】测试邮件` |
| 9 | 1605 | 20:42:37 | 测试邮件 | `【湖南移动资费监控】测试邮件` |
| 10 | 1606 | 21:02:32 | 测试邮件 | `【湖南移动资费监控】测试邮件` |

三类邮件都真实触发过一遍：

- **测试邮件**：验证 SMTP 通路与邮件里「打开资费监控站点」按钮的地址。
- **抓取失败告警**（第 3、5 封）：不是构造的。第 5 封对应 `[政企资费/套餐]` 连续 4 次 `SSLV3_ALERT_HANDSHAKE_FAILURE` 的真实限流失败，本轮正确跳过比对、**没有**把残缺抓取误报成「大量套餐下架」。
- **资费变更**（第 4 封）：来自第十三节的隔离环境端到端验收，「抓取→比对→复核→发信→建站」整条链路一次性自动跑出来的通知，非手工拼接。

最新一封（#1606，21:02）正文里的站点链接实测为 `https://Gvilful.github.io/hn-tariff-monitor`，与非临时域名的永久地址一致。

发信参数：`smtp.qq.com:465`（SSL），发件人 = 收件人 = your_account@qq.com。

变更邮件正文对每个变化字段做「旧值删除线 → 新值绿色」对比，实测渲染：
```
2027版存量机守机宝699元档-折扣版399元年包
  国内通用流量：100GB → 150GB
  资费标准：399元/年 → 429元/年
```

邮件原文样本见 `deploy/samples/`（`change_mail.eml` / `error_alert.eml` / `test_mail.eml`）。

## 八、验证记录

| 项 | 结果 |
|---|---|
| 抓取六大类 | 1546 条，`ok=True`，6/6 分类成功 |
| 差异引擎 · 排版噪声 | `39元/月` vs `39 元 / 月`、`100GB` vs `１００GB` → 判定无变化 ✅ |
| 差异引擎 · 实质变化 | 价格+流量变动 → 实质变更，两条 `level=core` ✅ |
| 差异引擎 · 仅描述字段 | 只改「退订方式」→ 仅描述变更，`has_substantive_change=False`，不发信 ✅ |
| 邮件模块自检 | `scripts/email_selftest.py`：**55 项断言全部通过** ✅ |
| 前端渲染（真实数据） | jsdom 加载：total 1,546、抓取时间正确、变更数 0、无 JS 错误 ✅ |
| 前端渲染（含变更） | 变更记录正确显示「新增/下架/修改」，`100GB → 150GB` 对比渲染正常 ✅ |
| HTML/JS 契约 | 40 个元素 id 与 app.js 引用的 35 个 id 全部对得上 ✅ |
| 公网访问 | `https://Gvilful.github.io/hn-tariff-monitor/` 返回 200，`latest.json` 的 `total=1546` ✅ |
| 监控常驻 | `run.sh loop` 运行中，重启后**不会**重建基线、直接进入比对（`--loop` 不再传 `init=True`）✅ |
| 重试换 UA | 单请求失败重试 4 次，实测使用 4 个不同 UA ✅ |
| 端到端全链路 | 抓取→比对→复核→发信→建站→渲染 一次跑通 ✅ |
| **永久地址** | `https://Gvilful.github.io/hn-tariff-monitor/` 托管在 GitHub Pages，与本机进程无关 ✅ |
| **自动推送** | 每轮抓完自动提交到 `gh-pages`，`latest.json` 里的抓取时间跟着动（手工发布只会在那一刻停住）✅ |
| **增量发布** | 资费没变的一轮只提交 `latest.json`（772 字节），实测查 GitHub API 该提交 `files` 只有 1 个 ✅ |
| **配置热加载** | 改 `.env` 后下一轮自动重读；断言 `id(config.SMTP)` 前后不变（notifier 不会拿到旧 dict）✅ |
| **数据新鲜度告警** | `checksite` 第 ④ 项：数据超 2 个检查周期（6 小时）即报 `⚠` 并返回码 1 —— 进程静默退出的人为盲区 ✅ |
| **token 权限收缩** | fine-grained token 只授权 1 个仓库；`GET /user/repos` 只返回 1 条、`GET /user/installations` 被拒 403 ✅ |
| **发布失败降级** | 用失效 token 跑 `publish()` 返回 `{"ok": false, "error": "…401 Bad credentials"}`，不抛异常、不影响抓取与发信 ✅ |
| **线上渲染（真数据）** | `./run.sh verify` 预取线上 JSON 后 jsdom 渲染：条数与线上真值一致 / 卡片 20 张 / 分页总数一致 / 状态点 `live` / **JS 错误 0**（6 项断言全 ✓，连跑 5 次稳定）✅ |
| **凭据不泄漏** | 线上 6 个资源与 `gh-pages` 全部分支扫描，token / 授权码 / 邮箱 **0 命中** ✅ |

## 九、已知限制

1. **站点托管在第三方**：当前用 GitHub Pages（`https://Gvilful.github.io/hn-tariff-monitor/`），永久地址、与本机进程无关。代价是数据公开（仓库 public），且受 GitHub 的软限约束：站点 ≤1GB（当前 1.9MB）、带宽软限 100GB/月。按每次访问约 118KB（gzip 后）估算，约合每月 85 万次访问；本项目是个人监控页，实际访问量远低于此，不构成瓶颈。若不想公开，改成私有仓库 + Cloudflare Pages 即可（第五节 A2 案）。
2. **源站限流**：即使有护栏（换 UA 重试、条数骤降跳过比对、下架二次确认），极端情况下仍可能在多轮抓取中漏掉少量条目；表现为该条目延迟 1～2 轮才被发现变化，而非误报。这是源站行为，无法从客户端完全消除。
3. **首次连通偶发握手失败**：源站 TLS 偶发 `SSLV3_ALERT_HANDSHAKE_FAILURE`，重试后即成功（日志里会看到 1～2 次重试）。不影响结果。
4. **宿主机为 Android proot 环境**：常驻进程随设备/会话结束而停止。站点不受影响（在 Pages 上），但**数据会停止更新**——这正是 `checksite` 第 ④ 项要解决的问题：`./run.sh checksite` 一旦报 `⚠ 数据已 X 小时没更新`，就说明进程没了。生产环境建议放服务器或用 cron。
5. **`snapshots/versions/` 会占本地磁盘**：每版快照约 2.1MB，保留上限 120 版（约 257MB）。这只是本地回溯用，不上传、不影响线上。

## 十、逐字段验证明细

为避免「什么算实质变化」含糊，对 21 个字段逐个做了单字段变更测试：

**11 个核心字段 —— 任一变化都发邮件（全部通过）**

| 字段 | 改动后是否发信 |
|---|---|
| 资费标准 | ✅ 是 |
| 资费类型 | ✅ 是 |
| 归属 | ✅ 是 |
| 国内通话 | ✅ 是 |
| 国内通用流量 | ✅ 是 |
| 定向流量 | ✅ 是 |
| 宽带 | ✅ 是 |
| 移动高清 | ✅ 是 |
| 有效期限 | ✅ 是 |
| 上线日期 | ✅ 是 |
| 下线日期 | ✅ 是 |

**10 个描述性字段 —— 只入库不发邮件（全部未误触发）**

`适用范围` `适用地区` `销售渠道` `在网要求` `退订方式` `违约责任` `权益` `超出资费说明` `其他服务内容` `方案编号`

即：**改价格、改档次、改流量/通话额度、改有效期 → 发信；改文案、改销售渠道、改退订说明 → 不发信。**

## 十一、开发过程中修掉的真实缺陷

这些不是「理论上可能」，是实际跑起来暴露出来的。1–6 是引擎核心，7–18 是上线与加固阶段才现形的，19–21 是切到 GitHub Actions 时现形的，22–31 是第二轮只读审计逐条复现后修掉的，32–33 是传输层与定时链上线后真实暴露的。

**抓取 / 比对 / 发信 / 站点核心**

| # | 缺陷 | 后果 | 修复 |
|---|---|---|---|
| 1 | 注释声称支持 `.env`，`config.py` 实际没解析 | 用户按文档建 `.env` 后**凭据完全不生效**，且不报错 | 补 `_load_dotenv()`，并上移到读取 config.json 之前执行 |
| 2 | `diff.py` 正则括号错配 | **整个模块 SyntaxError**，程序起不来 | 修正 `_NORM_RULES` 最后一行的括号与 `re.I` |
| 3 | 抓取失败时站点用失败数据渲染 | 瞬时故障把页面**清成 0 条**，比不更新更糟 | 失败分支改用上一次成功的基线渲染，仅把 `last_run.ok` 置 false |
| 4 | 重试复用同一个 UA | 源站按 UA 指纹限流，同一 UA 连续 4 次重试**必然连败**（实测某分类因此失败并触发告警） | 每次重试换一个不同 UA（`_pick_ua(exclude=...)`），已实测 4 次重试拿 4 个不同 UA |
| 5 | `--loop` 每轮首轮都传 `init=True` | **重启进程就重建基线**，丢掉对比基准并多发一封邮件 | 去掉 `init=first`，仅在基线为空时自然建基线 |
| 6 | `run.sh` 未设 `PYTHONUNBUFFERED` | `nohup` 重定向时日志**一直是 0 字节**，无法观测常驻进程 | 改用 `python3 -u` + `PYTHONUNBUFFERED=1` |

**发布与运维阶段**

| # | 缺陷 | 后果 | 修复 |
|---|---|---|---|
| 7 | 空仓库不能用 Git Data API（`409 Git Repository is empty`） | 新账号首次发布**直接中断** | 建仓库带 `auto_init=true`；已有空仓库先用 Contents API 补一次初始提交 |
| 8 | 发布顺序错：先上传再重建站点 | `gh-pages` 上的 `site_url` **永远是旧临时域名**，邮件按钮指向死链 | 把「写 `site_url.txt` + `--build`」整段移到准备发布目录之前 |
| 9 | 探活只看 HTTP 200 | CDN 缓存旧数据时会**误报发布成功** | 改为校验线上 `latest.json` 的 `site_url` 等于新地址才算生效（实测循环到 6/45 次才变） |
| 10 | 增量比对按原始字节 sha | `current.json` 的 `updated` 每轮都变，**1.8MB 文件每轮全量重传**，一年涨 2.6GB | 引入 `_stable_blob()` 剔除时间戳字段 + 本地 `deploy/.publish_state.json` 记录上次归一化 sha；实测「资费没变」一轮只提交 `latest.json` |
| 11 | `ghpages` 无条件 `POST /pages` | 该接口要 `administration=write`，普通 fine-grained token 必 403，**把配置完全正常的发布说成失败** | 先 GET 看现状，已指向 `gh-pages` 就跳过写入；真需要创建时提示「不用改 token，去 Settings → Pages 手动开一次」 |
| 12 | `ghpages` 改分支 403 时提示「token 需要 Pages → Read and write」 | 实测 `PUT /pages` 的响应头是 `pages=write,administration=write` —— **同样是缺 administration，按原提示去改 token 白费功夫** | 文案改为「不用改 token，去 Settings → Pages 手动选分支」；并在脚本顶部补全四个接口的权限对照 |
| 13 | `jget()` 忘了剥 `api()` 返回的 `{"status","body"}` 外层 | 分支名取到空值，误走改配置分支，又报 403 | 先剥一层 body 再按点分路径取值 |
| 14 | `checksite` 只查「能不能打开」 | 站点在 Pages 上，**监控进程死了页面照样能开**，只是数据停住 —— 完全没人知道 | 新增第 ④ 项数据新鲜度：超 2 个检查周期即 `⚠` 并返回码 1 |
| 15 | `verify` 固定 `setTimeout` 等渲染 | 慢网/CDN 抖动下拿到占位符，**误报前端坏了** | 改为每 400ms 轮询，最长 30s（见第 16 条进一步修正） |
| 16 | `verify` 两个隐患：断言写死 `1,546`、轮询只看 `stTotal` | ①源站 2026-12-01 真实下架 9 条后条数变 1537，**把正常数据当成失败**；②`stTotal` 来自很小的 `latest.json`，而卡片要等 821KB 的 `current.json`，在 jsdom 里 fetch 该文件实测要 8~12 秒（偶尔 20 秒不返回），**偶发「卡片 0 张」误报** | ①改为先读线上 `latest.json` 取真值再比对，不写死数字；②数据改用 node 原生 fetch（0.7~3 秒）预取后喂给 jsdom 渲染，并等 `__HN__.itemCount > 0`；断言扩到 6 项，连跑 5 次全过 |
| 17 | `run.sh` 丢弃 `$2` 之后的位置参数 | `./run.sh checksite --fix` 的 `--fix` **完全不生效**，地址仍是死链 | 加 `shift \|\| true` + `"$@"` 透传 |
| 18 | token 作为 argv 传给 `node -e` | `ps -ef` 里**任何人都能看到完整 token**（实测可复现） | 改走 `GH_T="$TOKEN" node -e`，node 端读 `process.env.GH_T`；复测 8 次 `ps` 扫描 0 命中 |

### 数据可信度与入口守卫（第二轮审计修复）

| # | 缺陷 | 后果 | 修复 |
|---|---|---|---|
| 22 | 先 `save_baseline()` 再发信 | 发信失败时基线已含新值，下一轮比出来是「无变化」——**这次变更永久丢失**，页面有记录但收件人永远收不到 | 改为「发信成功才落基线」；发不出去返回 `notify_error`/`notify_skipped`，基线不动，下一轮自动重试。实测：失败→重试→成功只发一封、历史只记一条 |
| 23 | 下架复核直接采信第二轮结果 | 复核那轮被限流时条数比首轮还少，被判成「真下架」，**残缺数据写成新基线**（实测 1537→1400，137 条凭空消失，下一轮又全报「新增」） | 复核结果先过总量护栏，且**不能比首轮更不完整**（`len(again_items) < len(items)` 即判不可信）；不可信则本轮跳过比对、基线不动、发异常告警 |
| 24 | 防误报护栏只看总条数 | 小分类（39/57/94/104 条）整体返回空页时总量仍有 97.5%，**护栏完全不触发**，39 条被当成真下架并发信 | 增加分类级护栏：任一分类掉到上轮该分类的 50% 以下即判该分类抓取失败（`ABNORMAL_CELL_RATIO`/`ABNORMAL_CELL_MIN`），并按分类名报出原因 |
| 25 | `--once` 抓取失败仍 `return 0` | Actions 显示绿色，连续失败也没人发现 | 引入 `EXIT_CODE` 映射：抓取失败 4、数据疑似不全 5、通知没发出去 6、快照同步失败 3，job 会变红 |
| 26 | 最坏耗时 26~52 分钟 > `timeout-minutes: 35` | 源站整体劣化时 job 被中途杀掉，**连告警邮件都来不及发** | `HN_HTTP_TIMEOUT` 60→30 秒（最坏 6 分类 13.2 分钟、含复核 26.4 分钟），job 超时 15→35 分钟；实测 30 秒超时下仍能完整抓到 1537 条 |
| 27 | `normalize()` 不处理零宽字符/BOM/数字实体 | `39\u200b元` 与 `39元` 被判成变化，`&#39;` 被「分号→顿号」规则改成 `&#39、`，**纯编码噪声会触发发信** | 新增 `&#xNN;`/`&#NN;` 数字实体还原（在分号规则之前）与零宽字符剥离；实测 5 类噪声全部判「无变化」、真改价仍触发 |
| 28 | state 回写遇到 422 直接放弃 | state 分支被别的进程推进时 `PATCH` 回 422，**本轮快照丢失**，下一轮只能拿旧基线比 | 识别「not a fast forward」类冲突后**重新读 ref**、基于新 parent 重建 tree/commit 再试（最多 3 次）；4xx 里的 401/403 仍只试 1 次，不盲重试 |
| 29 | `--init`/`--loop` 没有 SMTP 守卫 | 缺收件人时仍启动，每轮只打印一行「未发送」，**等于没在监控** | `--loop` 直接拒绝启动（返回 2）；`--init` 明确告警但仍建基线（建基线本身不需要发信）；`--build` 保持无守卫，它是没配 SMTP 时唯一还能用的子命令 |
| 30 | publish 提交的 tree 不带 `base_tree` | 线上文件集合完全等于本地 `site/`，本地缺哪个文件线上就**删掉**哪个（`build_site` 半途失败时最容易出现） | 发布前校验 6 个必需文件，缺任何一个拒绝发布并提示先跑 `./run.sh build`，宁可停在上一版也不发残缺站点 |
| 32 | GitHub API 取大 blob 频繁 `IncompleteRead`（基线 2.8MB） | `state_store.pull()` 读到 2.7MB 左右被截断，整轮状态拉取失败；实测 3 次里 2 次失败，`urllib` 的重试元组还没覆盖 `HTTPException` | ① `_api()` 重试补 `http.client.HTTPException`；② **请求 `Accept-Encoding: gzip` 并解压**——同样内容 2.8MB→158KB、耗时 82s→7~15s。修后连拉 3 次全成功（49s/24s/7s） |
| 31 | `checksite` 单次请求失败即判不可用 | GitHub Pages 边缘节点偶发 `Connection reset by peer`，把好好的站点误报成「地址不可用」（实测 3 次里 1 次） | 只对网络层错误重试 3 次并退避；HTTP 4xx/5xx 是真实响应，不重试 |

| 33 | ticker 续链时「已有 ticker 在睡」的判断**没排除自己**（`.github/workflows/ticker.yml` 旧 :67-69） | 睡 3 小时醒来续链时，本 ticker 自己就在 in_progress 列表里 → 永远判「已有」→ **首跳即断链**（2026-12-03 13:41 实锤：ticker #1 日志「已有 ticker 在睡，本段到此为止」后退出，15:00 时段无人 dispatch，停更 5.5h） | 查询排除自己的 `run_id`（`jq --arg rid` + `${{ github.run_id }}`，fixture 实测）续链 dispatch 失败改为重试 5 次并让 job 标红；`monitor.yml` spawn 的同类判断改为只认「15 分钟内新建」的 ticker（旧 ticker 不能挡续链）。两条 jq 表达式已用 fixture 实测 |
| 34 | `--once` 在抓到 `实质变更` 时若 `--loop` 未跑过首次基线，会拿 state 分支旧基线比对 | 不适用本仓库（state 分支常在），仅记录：本地首跑建议先 `./run.sh init` | 文档说明，未改代码 |
| 35 | ticker 到点去重窗口 **25 分钟（1500s）且只查 `event=workflow_dispatch`**（`.github/workflows/ticker.yml` 旧 :87-95） | 过滤器写反了：本该躲的是 cron 准点的 schedule 事件，却只看得见 workflow_dispatch——于是 slot 前不久的**手动轮会误抑制本 slot**，而 cron 准点触发反而抑制不掉（双跑）。2026-12-04 实锤：12:46 的手动验证轮落在 13:00 slot 前 14 分钟，旧窗口把它算进去，13:00 slot 被 ticker 跳过；cron 又迟到（当日 07:00 slot 的 schedule 事件 09:52 才出现，迟 2h52m），链条断了一节 | 窗口收窄为 **600s（10 分钟，远小于 3h slot 间隔）** 并去掉事件过滤（任何方式的近期运行都算已覆盖）；jq 表达式 4 用例 fixture 实测：schedule 准点→跳过、slot 前 14 分钟手动轮→不抑制、空列表→触发、590s→跳过 |
| 36 | 源站部分 CDN 节点仍挂着 2026-10-23 已过期的旧证书 | 凌晨及凌晨后多轮出现 `CERTIFICATE_VERIFY_FAILED: certificate has expired`；旧实现 4 次重试只换 UA、不换解析节点，IPv6 坏节点会连败，单分类失败就整轮告警 | 首次尝试沿用系统解析；遇到 TLS 证书错误后解析全部 A/AAAA 并按 IP 轮换建连，保持 SNI/证书主机名校验；失败节点临时降级 300s，退避改为 5/15/45/90s；实测坏 IPv6 节点重试到 IPv4 后完整抓到 1544 条 |
| 37 | 每次抓取失败都无条件发一封告警 | 同一类故障连续多轮会连发多封邮件 | 新增 `snapshots/alert_state.json`，按归一化错误指纹做 6 小时冷却；冷却期内只累计合并次数，冷却到期后的下一封会注明合并轮数；任一轮成功即清零，下一次新故障仍立即告警 |
| 38 | GitHub schedule 延迟 36 分钟～2 小时 50 分送达，ticker 早已成功跑过同一 slot | 3 天内 5 次失败中有 3 次是延迟的重复 cron；同一 slot 先成功后失败，看起来像「成功后误报」 | `main.py` 仅在 `GITHUB_EVENT_NAME=schedule` 且最近一次成功在 2h55m 内时跳过本轮，不抓取、不写状态、不发信；手动 dispatch 与 ticker 不受影响 |
| 39 | 邮件主题时间取 runner 本地时间（UTC） | `[2026-12-20 09:00]` 的抓取在邮件里显示成 `01:02`，被误读成凌晨故障 | `notifier._now_str()` 固定按 UTC+8 生成；主题时间与抓取日志的北京时间一致 |

**队友在 `notifier.py` 里修的一个隐蔽 bug**：QQ 邮箱收到错误授权码时**先回 535 再立刻断连**，`smtplib.login()` 抛的是 `SMTPServerDisconnected`；而 `SMTPException` 继承自 `OSError`，错误分类器会把它误报成「**网络不通或被墙**」——用户填错授权码时会被误导去查网络。已改为手工走 `AUTH LOGIN` 读真实 535，并把 `SMTPServerDisconnected` 排在 `OSError` 之前判断，加了回归用例 `[6b]`。

### 新增的三条（方案 A 落地阶段）

| # | 缺陷 | 后果 | 修复 |
|---|---|---|---|
| 19 | `resolve_repo()` 只靠 `GET /user` 拿用户名 | Actions 里的 `GITHUB_TOKEN` 是 GitHub App 的 installation token，`GET /user` 对它返回 **403**（`Resource not accessible by integration`），工作流第一轮就卡在拉状态 | 改为先读 `GITHUB_REPOSITORY`（Actions 自动注入，格式 `owner/repo`），其次 `GH_REPO`，最后才退到 `GET /user`。前两者都不发网络请求，还少一次往返 |
| 20 | `--once` 在 SMTP 未配置时正常退出 | Actions 显示绿色「成功」但一封邮件都没发——静默失败 | 入口处校验，缺配置直接 `return 2` 并打印缺哪几项 |
| 21 | GitHub API 写操作没有重试 | 移动网络下实测 `POST /git/blobs → The write operation timed out`，一次抖动丢掉整轮状态回写，下轮只能靠旧基线比，容易重复报警 | `_api()` 加退避重试（默认 3 次、基数 2 秒）。只重试网络错误与 5xx；4xx 不重试（请求本身有问题，重试无意义）。实测：网络错误重试 3 次后成功、403 只尝试 1 次 |

## 十二、需要你（用户）提供或确认的凭据

**SMTP 授权码已由你在会话中提供并已写入 `.env`，当前真实发信可用，无需再做任何操作。**

仅在你需要**更换邮箱**或**授权码失效**时才需要重新填：

| 变量 | 填在哪 | 说明 |
|---|---|---|
| `SMTP_USER` | `.env` 第 6 行 | 发件邮箱账号 |
| `SMTP_PASSWORD` | `.env` 第 7 行 | **QQ 邮箱授权码**（16 位小写字母），非登录密码 |
| `SMTP_TO` | `.env` 第 8 行 | 收件邮箱，填你自己的地址（可逗号分隔多个）|

授权码获取：QQ邮箱 → 设置 → 账号 → 开启 POP3/SMTP 服务 → 生成授权码。
填完后验证：`./run.sh test`。

> 注意：`smtp_configured()` 要求 user/password/to **三者齐全**才发信。想临时停发邮件，清空 `SMTP_PASSWORD` 即可（清空 `SMTP_TO` 同样能停，但会让配置检查报「缺 SMTP_TO」）。

### 为固定站点地址：已完成，无需你再做什么

GitHub Pages 已发布完成，永久地址 **https://Gvilful.github.io/hn-tariff-monitor/**，
`GH_TOKEN` 已写入 `.env`（权限 600，已 gitignore），推送已自动化。

| 事项 | 状态 |
|---|---|
| GitHub 账号 | ✅ 已用（`Gvilful`） |
| Personal Access Token | ✅ **fine-grained token**，已写入 `.env` 的 `GH_TOKEN`（93 字符，`github_pat_` 开头），权限只覆盖单个仓库，过期时间 2027-02-27 |
| 仓库 | ✅ `Gvilful/hn-tariff-monitor`（公开，Pages 免费版要求） |
| Pages 源 | ✅ `gh-pages` 分支（`/` 根路径） |
| 每轮自动推送 | ✅ `HN_AUTO_PUBLISH=1`，`hntariff/publish.py` |

**这个 token 的权限范围**（已实测验证）：

| 项目 | 结果 |
|---|---|
| Repository access | ✅ 只勾了 `Gvilful/hn-tariff-monitor` 一个仓库（`/user/repos` 只返回 1 条，说明没有其他仓库授权） |
| Contents | ✅ Read and write（建 blob / tree / commit / 分支全部实测通过） |
| Metadata | ✅ Read-only（自动包含） |
| Pages | ✅ Read and write（已授予，实测 `POST /pages/builds` 返回 **201**） |
| Workflows | ❌ **未授予 —— 需要补上**（见下） |
| Secrets | ❌ **未授予 —— 需要补上**（见下） |
| 越权探测 | ✅ `/user/installations` 被拒（403），确认没有账号级权限 |

### 为启用 GitHub Actions，还需要补两个权限

推 workflow 文件、写仓库 Secrets 都需要额外权限。**实测结论**：

| 操作 | 缺权限时的表现 |
|---|---|
| 推 `.github/workflows/*.yml` | `POST /git/trees → 403`，响应头 `contents=write; contents=write,workflows=write`。**只要树里有这个路径就必 403**，与内容无关 |
| 写仓库 Secrets | `GET /actions/secrets → 403`，响应头 `secrets=read` |

**怎么补**（一次改完两个）：

1. 打开 https://github.com/settings/personal-access-tokens
2. 点开当前这个 token（过期时间 2027-02-27 那个）
3. Permissions → Repository permissions，改两项：
   - **Workflows** → `Read and write`
   - **Secrets** → `Read and write`
4. Update / Save

**补完后执行**：

```bash
./run.sh activate-actions   # 把 deploy/actions/monitor.yml 装到 .github/workflows/
PYTHONPATH=src python3 scripts/set_secrets.py   # 把 SMTP 配置写进仓库 Secrets
```

`deploy/actions/monitor.yml` 是同一份工作流内容，先放在不受该限制的路径下，
等权限到位再就位——这样其余代码不必为权限问题让步。

**关于 `POST /pages` 的 403 —— 这不是 Pages 权限的问题**（2026-11-29 实测确认，避免以后误判）：

| 接口 | 响应头 `x-accepted-github-permissions` | 实测结果 |
|---|---|---|
| `GET /repos/:o/:r/pages` | `pages=read` | **200**（读配置） |
| `POST /repos/:o/:r/pages/builds`（触发构建） | `pages=write` | **201** ✅ 说明 **Pages 读写权限正常** |
| `POST /repos/:o/:r/pages`（**创建**站点） | `pages=write,administration=write` | **403** |
| `PUT /repos/:o/:r/pages`（**改分支**） | `pages=write,administration=write` | **403** |

关键在响应头：`POST` 和 `PUT` 两个写 Pages 配置的接口，GitHub 要求的都是
**`pages=write` + `administration=write`** 的组合，而 fine-grained 权限页里的
Pages 那一项只对应前者、不包含后者。所以「已给 Pages → Read and write 却仍 403」
是正常现象，**不是配置错误，也不要去改 token**。

只有 `POST /pages/builds`（触发构建）真正只需要 `pages=write`，它返回 201 就证明 Pages 权限本身没问题。

项目对此的处理是：**先 `GET` 看现状，已经指向 `gh-pages` 就直接跳过写入**——这样即使没给 Administration 权限，一次正常发布也绝不会被这一步绊住。只有在仓库从没启用过 Pages 时才需要它，那时按脚本提示去 `Settings → Pages` 手动开一次（30 秒，只需一次）即可。

**换成 classic token 的老做法已不推荐**——fine-grained 能精确限定到单仓库，即使泄漏也只影响这一个项目。

**只在你以后想换仓库名或 token 过期时才需要动**：

| 变量 | 填在哪 | 说明 |
|---|---|---|
| `GH_TOKEN` | `.env` | fine-grained token：Repository access 勾本项目，Contents 设 Read and write（见下方「token 怎么生成」） |
| `GH_REPO` | `.env` | 想换仓库时写 `用户名/仓库名`，否则用 `<token 用户名>/hn-tariff-monitor` |
| `HN_AUTO_PUBLISH` | `.env` | 填 `0` 关闭每轮自动推送 |
| `GH_BRANCH` | `.env` | 默认 `gh-pages`，一般不用改 |

#### token 怎么生成（fine-grained）

1. 打开 https://github.com/settings/personal-access-tokens/new
2. Token name 随便填；Expiration 建议 90 天以上
3. **Repository access** → `Only select repositories` → 勾 `hn-tariff-monitor`
4. **Repository permissions**：
   - `Contents` → **Read and write**（必须）
   - `Pages` → Read and write（建议勾上，触发构建要用；注意**创建站点与改分支这两个写操作还额外要求 `Administration: Read and write`**，那一项不必勾——需要时去 `Settings → Pages` 手动点一次即可）
   - `Metadata` → Read-only（自动包含）
   - 其余全部 `No access`
5. Generate 后复制 `github_pat_` 开头那串

写进配置推荐用脚本（先校验、只从 stdin 读、不进 shell 历史）：

```bash
python3 scripts/set_token.py --repo 你的用户名/hn-tariff-monitor
```

换完 token 后重跑一次即可确认：

```bash
./run.sh ghpages      # 幂等：仓库/分支/Pages 都在时会复用，只更新内容
./run.sh checksite    # 五项核对
./run.sh test         # 发测试邮件，按钮指向 github.io 地址
```

> ✅ **换完 token 不用重启监控**。`config.refresh_if_changed()` 会在每轮抓取开始时比对 `.env` 的修改时间，发现变了就重新加载（`GH_TOKEN`、`GH_REPO`、`GH_BRANCH`、`HN_AUTO_PUBLISH`、检查频率、SMTP 配置），下一轮自动用新值。日志里会看到：
>
> ```
> [config] 检测到 .env 有改动，已重新加载（GH_TOKEN 已配置，自动推送 开，收件人 1 个，频率 6.0 小时）
> ```
>
> 想立刻验证而不等下一轮，用 `./run.sh once` 手动跑一次即可。
>
> （只有在你手动改过源码、或想换检查频率之外的启动参数时，才需要按下面的方式重启：
> ```bash
> ps -ef | grep "[h]ntariff.main" | awk '{print $2}' | xargs -r kill
> setsid nohup ./run.sh loop > /tmp/monitor.log 2>&1 < /dev/null &
> ```）

> 脚本走 Git Data API 直接提交，**不需要 git 命令行凭据**，也不会动你的其他仓库。
> 仓库是公开的，但内容只有从移动官网抓来的公示资费数据和前端代码，**不含任何密钥、邮箱或授权码**。
> 若之后要换 token：GitHub → Settings → Developer settings → Personal access tokens 里删旧的、建新的，替换 `.env` 那一行。

**关于 surge.sh（已实测不可用，不建议再试）**

我实测过这条路，在你当前环境下**走不通**，原因有三条，都已验证：

1. **登录链接只有 2 分钟有效期**。`npx surge login --browser` 打印的链接里带一个 `x` 时间戳字段，解码后正好是当前+120 秒；GitHub OAuth 往返一圈就过期了。
2. **安卓手机的 User-Agent 被它直接 403**。同一个链接：桌面 Chrome → HTTP 200；安卓 Chrome → HTTP 403 `Request forbidden by administrative rules`。你用手机点必然失败。
3. **它没有网页注册表单**，`surge.sh/login`、`surge.sh/signup` 全是 404，账号只能在 CLI 里创建，而 CLI 又必须过上面那个 2 分钟窗口。

所以你看到的「GitHub 登录 404」，本质上不是 GitHub 的问题，是**链接在你走完 OAuth 之前就已经失效**（`auth.surge.sh` 对过期/无效 state 一律回 403，手机浏览器有时显示成 404）。

### 备选方案：Cloudflare Pages —— 只有想绑自有域名时才需要

（对应第五节 **A2**；当前 GitHub Pages 已够用，不需要执行这里。）

| # | 需要什么 | 在哪里填 | 怎么确认生效 |
|---|---|---|---|
| 1 | **Cloudflare 账号**（免费注册即可，`dash.cloudflare.com`） | 无需填，注册即用 | 能登录控制台 |
| 2 | **API Token**：`dash.cloudflare.com/profile/api-tokens` → Create Token → Custom token → Permissions 选 `Account` / `Cloudflare Pages` / `Edit` → Account Resources 选你的账号 → 创建后复制（只显示一次） | 项目根目录 `.env` 追加一行 `CLOUDFLARE_API_TOKEN=你的token` | `./run.sh publish` 不再打印「缺少环境变量」且退出码为 0 |
| 3 | **Account ID**：登录 `dash.cloudflare.com` 后看地址栏 `https://dash.cloudflare.com/<这一串>` 或右侧栏 Account ID | 同一个 `.env` 追加 `CLOUDFLARE_ACCOUNT_ID=你的id` | 同上；若填错，脚本会明确提示「账号或 token 无效」而不是含糊报错 |
| 4 | （可选）想用自己的域名而非 `*.pages.dev` | Pages 项目 → Custom domains 绑定，然后在 Cloudflare 加 CNAME | `./run.sh checksite` 显示新域名可达 |

填完执行：

```bash
./run.sh publish      # 成功后会自动写入 deploy/site_url.txt
./run.sh checksite    # 五项核对
./run.sh test         # 发测试邮件，按钮应指向 pages.dev 地址
```

**确认生效的判据**：`./run.sh publish` 末尾会打印 `永久地址：https://<项目名>.pages.dev`，并且 `./run.sh checksite` 五项全为 `✓`。此时重启手机、重启监控进程、重启隧道，该地址都不变。

> 假设说明：若你不想注册 Cloudflare，B 方案的隧道守护（`./run.sh tunnel`）无需任何账号即可用，但域名重启后仍会变——只是配置会自动跟着改，不会留下死链。两者取舍见第五节对比表。

## 十三、端到端验收（隔离环境实测）

在生产数据零污染的前提下（复制 `site/` 与 `snapshots/` 到 `/tmp/e2e`，用 `HN_SNAPSHOT_DIR` / `HN_SITE_DIR` 隔离），模拟一次**同时包含三种变更**的抓取，走完整链路：

| 步骤 | 实际输出 |
|---|---|
| 比对 | `[比对] 新增 1、下架 1、实质变更 2（未变 1543 条）` |
| 下架复核 | `[复核] 出现 1 条疑似下架，再抓一轮确认…` → `1 条下架已二次确认属实` |
| 发信 | `[notify] 变更邮件已发送 → 2***@qq.com（主题：【湖南移动资费变更】新增 1 / 下架 1 / 修改 2 条 - 2026-11-29 17:00）` |
| 建站 | `[build] 站点数据已生成：1546 条资费 / 1 条变更记录` |

站点渲染（jsdom，**JS 错误 0**）：

- `stTotal` = `1,546`、`stChanged` = `1`、最近抓取 `2026-11-29 17:00:00`
- 三组变更全部出现，比较箭头 3 处
- 新增：`湖南端到端测试新增套餐ZZZ` / `资费标准 188元/月`
- 下架：`2027版泛终端守机宝20元档-折扣版10元月包（12个月）` 含完整原字段
- 修改：`国内通用流量 100GB → 888GB`、`资费标准 399元/年 → 999元/月`、`有效期限 12个月 → 36个月`

**结论：从抓取 → 比对 → 复核 → 发信 → 建站 → 页面渲染，全链路一次性跑通，无人工干预。** 测试环境已删除，生产数据未被触碰（`history` 仍为 0、基线仍 1546 条）。
