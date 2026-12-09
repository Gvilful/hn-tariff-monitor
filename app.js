/* ==========================================================================
 * 湖南移动资费监控 · 静态前端
 * 纯原生 JS，无依赖。数据契约：
 *   data/latest.json   站点元信息 / 统计 / 抓取状态
 *   data/current.json  当前在库资费明细
 *   data/history.json  变更记录（数组，正序倒序都可能）
 * ========================================================================== */
(function () {
  "use strict";

  /* ---------------- 常量 ---------------- */

  var PAGE_SIZE = 20;        // 每页条数（分页渲染，保证 DOM 恒定，手机不卡）
  var HISTORY_LIMIT = 60;    // 变更记录最多渲染批次
  var CACHE_BUST = true;     // 监控站点：总是取最新文件
  var HIST_SHOWN = [];       // 当前渲染的变更批次（与条目上的 data-r 对应，弹窗据此取原对象）

  // 字段展示顺序（契约中固定的中文键）
  var FIELD_ORDER = [
    "资费标准", "方案编号", "资费类型", "归属", "适用范围", "适用地区", "销售渠道",
    "上线日期", "下线日期", "有效期限", "在网要求", "退订方式", "违约责任",
    "国内通话", "国内通用流量", "定向流量", "宽带", "移动高清", "权益",
    "超出资费说明", "其他服务内容"
  ];

  // 卡片收起时展示的摘要字段
  var FACT_KEYS = ["适用范围", "国内通用流量", "国内通话", "宽带", "移动高清"];

  // 新增/下架条目上展示的关键字段
  var KEY_KEYS = ["资费标准", "资费类型", "归属", "适用范围", "有效期限"];

  /* ---------------- 小工具 ---------------- */

  function $(id) { return document.getElementById(id); }

  function esc(s) {
    return String(s === null || s === undefined ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function has(v) {
    return v !== null && v !== undefined && String(v).trim() !== "";
  }

  function txt(v) { return has(v) ? String(v).trim() : ""; }

  function fmtNum(n) {
    if (n === null || n === undefined || isNaN(n)) return "—";
    return Number(n).toLocaleString("zh-CN");
  }

  function debounce(fn, wait) {
    var t = null;
    return function () {
      var args = arguments, self = this;
      clearTimeout(t);
      t = setTimeout(function () { fn.apply(self, args); }, wait);
    };
  }

  function toTs(v) {
    if (!has(v)) return 0;
    var s = String(v).trim().replace("T", " ");
    var m = s.match(/^(\d{4})-(\d{1,2})-(\d{1,2})(?:[ ](\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?/);
    if (m) {
      return new Date(
        Number(m[1]), Number(m[2]) - 1, Number(m[3]),
        Number(m[4] || 0), Number(m[5] || 0), Number(m[6] || 0)
      ).getTime();
    }
    var d = Date.parse(s.replace(/-/g, "/"));
    return isNaN(d) ? 0 : d;
  }

  // 资费标准 → 可比较的排序键
  // 返回 { g, v }：g=0 周期性计费（v 为折算月均价），g=1 一次性计费，g=2 无法解析
  // 真实数据里有「元/年」「元/月」「元/季」「元/两年」「元/24个月」「元/次」等多种口径
  function priceKey(s) {
    if (!has(s)) return null;
    var str = String(s);
    var m = str.match(/(\d+(?:\.\d+)?)/);
    if (!m) return null;
    var n = parseFloat(m[1]);
    if (!isFinite(n)) return null;

    var per = str.match(/\/\s*([^\/]*)$/);
    if (!per) return { g: 0, v: n };          // 「78元及以上」这类无周期，按包月看待

    var d = per[1];
    var mm;

    if ((mm = d.match(/^(\d+)\s*个?月/))) return { g: 0, v: n / Number(mm[1]) };
    if (/两年/.test(d)) return { g: 0, v: n / 24 };
    if (/三年/.test(d)) return { g: 0, v: n / 36 };
    if (/半年/.test(d)) return { g: 0, v: n / 6 };
    if (/季/.test(d)) return { g: 0, v: n / 3 };
    if (/年/.test(d)) return { g: 0, v: n / 12 };
    if (/月/.test(d)) return { g: 0, v: n };
    // 「元/天」「元/周」和「元/次」「元/个」一样不是月租口径，
    // 折算成月租会把日租类条目顶到最前面，单独归组更如实
    if (/周|天|日|次|个|笔|单|张|项/.test(d)) return { g: 1, v: n };

    return { g: 0, v: n };
  }

  // 从「2026年11月10日」或「2026-11-10」取排序键
  function dateValue(s) {
    if (!has(s)) return null;
    var str = String(s);
    var m = str.match(/(\d{4})\s*[年\-\/.]\s*(\d{1,2})\s*[月\-\/.]\s*(\d{1,2})/);
    if (!m) {
      var y = str.match(/(\d{4})/);
      return y ? Number(y[1]) * 10000 : null;
    }
    return Number(m[1]) * 10000 + Number(m[2]) * 100 + Number(m[3]);
  }

  /* ---------------- 数据加载 ---------------- */

  function loadJson(file) {
    var url = "./data/" + file;
    if (CACHE_BUST) url += "?t=" + Date.now();

    if (typeof fetch !== "function") {
      return Promise.resolve({
        ok: false,
        error: "当前浏览器不支持 fetch，请升级浏览器后重试"
      });
    }

    // 相对路径按当前文档地址解析，保证部署在子目录时也能取到
    var abs = url;
    try {
      if (typeof URL === "function" && document.baseURI) {
        abs = new URL(url, document.baseURI).href;
      }
    } catch (e) { /* 保留原相对路径 */ }

    return fetch(abs, { cache: "no-store" })
      .then(function (res) {
        if (!res.ok) throw new Error("HTTP " + res.status + " " + res.statusText);
        return res.text();
      })
      .then(function (text) {
        if (!text || !text.trim()) throw new Error("文件为空");
        try {
          return JSON.parse(text);
        } catch (e) {
          throw new Error("JSON 解析失败：" + e.message);
        }
      })
      .then(function (data) {
        return { ok: true, data: data };
      })
      .catch(function (e) {
        return { ok: false, error: e && e.message ? e.message : String(e) };
      });
  }

  /* ---------------- 全局状态 ---------------- */

  var DATA = {
    latest: null,
    items: [],
    history: []
  };

  var S = {
    q: "",
    own: "",
    type: "",
    sort: "default",
    filtered: [],
    page: 1
  };

  /* ---------------- 区段：抓取状态 ---------------- */

  function renderStatus() {
    var L = DATA.latest || {};
    var run = L.last_run || {};
    var ok = run.ok !== false;
    var hasRun = has(run.at) || has(L.updated);
    var at = txt(run.at) || txt(L.updated) || "—";

    var dot = $("statusDot");
    var badge = $("statusBadge");
    var timeEl = $("lastFetch");
    var noteEl = $("lastFetchNote");

    dot.className = "dot " + (hasRun ? (ok ? "live" : "bad") : "unknown");
    badge.className = "status-badge" + (hasRun ? (ok ? "" : " bad") : " unknown");
    badge.textContent = hasRun ? (ok ? "抓取正常" : "抓取失败") : "状态未知";

    timeEl.textContent = at;

    if (!hasRun) {
      noteEl.textContent = "尚未取得抓取记录";
    } else if (ok) {
      noteEl.textContent = "最近一次抓取已完成，数据与官网同步";
    } else {
      noteEl.textContent = "最近一次抓取未成功，以下为上次可用数据";
    }

    // 元信息
    $("metaSource").textContent = txt(L.source) || "中国移动资费公示专区（湖南）";
    var iv = L.interval_hours;
    $("metaInterval").textContent = has(iv) ? ("每 " + iv + " 小时自动检查") : "—";
    $("metaTotal").textContent = has(L.total) ? (fmtNum(L.total) + " 条") : "—";
    $("metaUpdated").textContent = txt(L.updated) || "—";

    // 失败原因
    var errBox = $("runError");
    var msg = txt(run.error);
    if (!ok && !msg) msg = "抓取程序返回失败状态，但未提供错误详情。";
    if (!ok && msg) {
      errBox.innerHTML = "<b>抓取失败原因</b>" + esc(msg);
      errBox.hidden = false;
    } else {
      errBox.innerHTML = "";
      errBox.hidden = true;
    }

    // 数据滞后提醒
    if (hasRun && ok && has(iv)) {
      var t = toTs(L.updated || at);
      var lagH = t ? (Date.now() - t) / 3600000 : 0;
      if (lagH > Number(iv) * 2 + 1) {
        noteEl.textContent = "数据已超过 " + Math.round(lagH) + " 小时未更新，可能抓取任务延迟";
        dot.className = "dot unknown";
        badge.className = "status-badge unknown";
        badge.textContent = "数据滞后";
      }
    }
  }

  function renderStats() {
    var L = DATA.latest || {};
    var st = L.stats || {};

    var total = has(L.total) ? Number(L.total) : (st.personal || 0) + (st.enterprise || 0);
    var personal = has(st.personal) ? Number(st.personal) : null;
    var ent = has(st.enterprise) ? Number(st.enterprise) : null;

    // 兜底：从明细里统计
    if ((personal === null || ent === null) && DATA.items.length) {
      var p = 0, e = 0;
      DATA.items.forEach(function (it) {
        var o = it && it.fields ? txt(it.fields["归属"]) : "";
        if (o.indexOf("政企") >= 0) e++; else if (o.indexOf("个人") >= 0) p++;
      });
      if (personal === null) personal = p;
      if (ent === null) ent = e;
      if (!has(L.total)) total = p + e;
    }

    $("stTotal").textContent = total ? fmtNum(total) : "—";
    $("stPersonal").textContent = personal === null ? "—" : fmtNum(personal);
    $("stEnterprise").textContent = ent === null ? "—" : fmtNum(ent);
    $("stChanged").textContent = fmtNum(DATA.history.length);

    var sub = $("tariffSub");
    var loaded = DATA.items.length;
    sub.textContent = total
      ? ("在库 " + fmtNum(total) + " 条" + (loaded && loaded !== total ? "，已载入明细 " + fmtNum(loaded) + " 条" : ""))
      : "—";
  }

  /* ---------------- 区段：资费一览 ---------------- */

  // 预建检索串，避免每次输入都重新拼接 1600 条字段
  function buildIndex(items) {
    items.forEach(function (it) {
      if (!it || typeof it !== "object") return;
      var f = it.fields || {};
      var buf = [txt(it.name)];
      for (var k in f) {
        if (Object.prototype.hasOwnProperty.call(f, k) && has(f[k])) buf.push(String(f[k]));
      }
      it._hay = buf.join(" ").toLowerCase();
    });
  }

  function matchQuery(it, q) {
    if (!q) return true;
    var hay = it._hay;
    if (hay === undefined) {
      var f = it.fields || {};
      var buf = [txt(it.name)];
      for (var k in f) {
        if (Object.prototype.hasOwnProperty.call(f, k) && has(f[k])) buf.push(String(f[k]));
      }
      hay = it._hay = buf.join(" ").toLowerCase();
    }
    // 支持空格分隔的多关键词（AND）
    var parts = q.split(/\s+/).filter(Boolean);
    for (var i = 0; i < parts.length; i++) {
      if (hay.indexOf(parts[i]) < 0) return false;
    }
    return true;
  }

  function ownOf(it) { return it && it.fields ? txt(it.fields["归属"]) : ""; }
  function typeOf(it) { return it && it.fields ? txt(it.fields["资费类型"]) : ""; }

  // 只应用搜索词（用于统计各筛选按钮的数量）
  function searchOnly() {
    if (!S.q) return DATA.items;
    var out = [];
    for (var i = 0; i < DATA.items.length; i++) {
      if (matchQuery(DATA.items[i], S.q)) out.push(DATA.items[i]);
    }
    return out;
  }

  function countBy(items, get) {
    var c = {};
    for (var i = 0; i < items.length; i++) {
      var v = get(items[i]);
      if (!v) v = "";
      c[v] = (c[v] || 0) + 1;
    }
    return c;
  }

  function renderFilterCounts() {
    var bySearch = searchOnly();
    var ownAll = bySearch.length;
    var ownC = countBy(bySearch, ownOf);

    $("nOwnAll").textContent = ownAll ? fmtNum(ownAll) : "";
    $("nOwnPersonal").textContent = ownC["个人资费"] ? fmtNum(ownC["个人资费"]) : "";
    $("nOwnEnterprise").textContent = ownC["政企资费"] ? fmtNum(ownC["政企资费"]) : "";

    // 类型计数：在「搜索 + 归属」结果内统计
    var base = S.own ? bySearch.filter(function (it) { return ownOf(it) === S.own; }) : bySearch;
    var typeC = countBy(base, typeOf);

    $("nTypeAll").textContent = base.length ? fmtNum(base.length) : "";
    $("nTypePkg").textContent = typeC["套餐"] ? fmtNum(typeC["套餐"]) : "";
    $("nTypeAdd").textContent = typeC["加装包"] ? fmtNum(typeC["加装包"]) : "";
    $("nTypeMkt").textContent = typeC["营销活动"] ? fmtNum(typeC["营销活动"]) : "";

    $("resetBtn").hidden = !(S.q || S.own || S.type || S.sort !== "default");
  }

  function applyFilters() {
    var out = [];
    var q = S.q;
    for (var i = 0; i < DATA.items.length; i++) {
      var it = DATA.items[i];
      if (!it || typeof it !== "object") continue;
      if (S.own && ownOf(it) !== S.own) continue;
      if (S.type && typeOf(it) !== S.type) continue;
      if (q && !matchQuery(it, q)) continue;
      out.push(it);
    }
    sortItems(out);
    S.filtered = out;
    return out;
  }

  function sortItems(arr) {
    var mode = S.sort;
    if (mode === "default") return;

    if (mode === "name") {
      arr.sort(function (a, b) {
        return txt(a.name).localeCompare(txt(b.name), "zh-Hans-CN");
      });
      return;
    }

    if (mode === "price-desc" || mode === "price-asc") {
      var dir = mode === "price-desc" ? -1 : 1;
      arr.sort(function (a, b) {
        var pa = priceKey(a.fields ? a.fields["资费标准"] : "");
        var pb = priceKey(b.fields ? b.fields["资费标准"] : "");
        if (pa === null && pb === null) return 0;
        if (pa === null) return 1;   // 无价格排最后
        if (pb === null) return -1;
        // 分组固定：周期性计费在前、一次性计费在后（不随升降序翻转）
        if (pa.g !== pb.g) return pa.g - pb.g;
        return (pa.v - pb.v) * dir;
      });
      return;
    }

    if (mode === "date-desc" || mode === "date-asc") {
      var d = mode === "date-desc" ? -1 : 1;
      arr.sort(function (a, b) {
        var da = dateValue(a.fields ? a.fields["上线日期"] : "");
        var db = dateValue(b.fields ? b.fields["上线日期"] : "");
        if (da === null && db === null) return 0;
        if (da === null) return 1;
        if (db === null) return -1;
        return (da - db) * d;
      });
    }
  }

  function fieldRows(f) {
    var html = "";
    var used = {};
    var i, k, v;

    for (i = 0; i < FIELD_ORDER.length; i++) {
      k = FIELD_ORDER[i];
      used[k] = true;
      v = txt(f[k]);
      if (!v) continue;
      var hl = (k === "资费标准" || k === "资费类型" || k === "归属") ? " hl" : "";
      html += '<div class="kv-row"><div class="kv-k">' + esc(k) + '</div>' +
        '<div class="kv-v' + hl + '">' + esc(v) + "</div></div>";
    }
    // 契约外的附加字段也展示，不丢信息
    for (k in f) {
      if (!Object.prototype.hasOwnProperty.call(f, k) || used[k]) continue;
      v = txt(f[k]);
      if (!v) continue;
      html += '<div class="kv-row"><div class="kv-k">' + esc(k) + '</div>' +
        '<div class="kv-v">' + esc(v) + "</div></div>";
    }
    return html;
  }

  function cardHtml(it) {
    var f = it.fields || {};
    var own = txt(f["归属"]);
    var type = txt(f["资费类型"]);
    var price = txt(f["资费标准"]);

    var tags = "";
    if (own) {
      tags += '<span class="tag ' + (own.indexOf("政企") >= 0 ? "own-gq" : "") + '">' + esc(own) + "</span>";
    }
    if (type) {
      var tc = type === "加装包" ? " t-jz" : (type === "营销活动" ? " t-yx" : "");
      tags += '<span class="tag' + tc + '">' + esc(type) + "</span>";
    }

    // 价格独立成右侧大字（呈现层：价格是卡片第一视觉；数字大、单位小字）
    var priceHtml = "";
    if (price) {
      var pm = price.match(/^(\d+(?:\.\d+)?)([\s\S]*)$/);
      priceHtml = pm ? (esc(pm[1]) + "<small>" + esc(pm[2]) + "</small>") : esc(price);
    }

    var facts = "";
    for (var i = 0; i < FACT_KEYS.length; i++) {
      var k = FACT_KEYS[i];
      var v = txt(f[k]);
      if (!v) continue;
      if (k === "宽带" && (v === "无" || v === "無" || v === "-")) continue;
      facts += '<span class="ellipsis">' + esc(k.replace("国内通用", "").replace("国内", "")) +
        " <b>" + esc(v) + "</b></span>";
    }

    return '<article class="tcard">' +
      '<div class="tc-head" tabindex="0" role="button" aria-expanded="false">' +
        '<div class="tc-main">' +
          '<div class="tc-name">' + esc(it.name || "（未命名资费）") + "</div>" +
          (tags ? '<div class="tags">' + tags + "</div>" : "") +
          (facts ? '<div class="facts">' + facts + "</div>" : "") +
        "</div>" +
        (priceHtml ? '<div class="tc-side"><div class="tc-price">' + priceHtml + "</div></div>" : "") +
        '<span class="tc-toggle" aria-hidden="true">▼</span>' +
      "</div>" +
      '<div class="detail"><div class="kv">' + fieldRows(f) + "</div></div>" +
    "</article>";
  }

  function renderTariff() {
    var body = $("tariffBody");
    var filtered = S.filtered;

    $("matchCount").textContent = fmtNum(filtered.length);
    $("totalHint").textContent = filtered.length === DATA.items.length
      ? "" : ("· 全库 " + fmtNum(DATA.items.length) + " 条");

    if (!filtered.length) {
      body.innerHTML = '<div class="empty">没有匹配的资费条目，试试减少关键词或切换筛选条件</div>';
      $("tariffMore").innerHTML = "";
      return;
    }

    var totalPages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
    if (S.page > totalPages) S.page = totalPages;
    if (S.page < 1) S.page = 1;

    var start = (S.page - 1) * PAGE_SIZE;
    var pageItems = filtered.slice(start, start + PAGE_SIZE);

    body.innerHTML = '<div class="cards">' + pageItems.map(cardHtml).join("") + "</div>";

    renderPager(totalPages, filtered.length);
  }

  function renderPager(totalPages, total) {
    var more = $("tariffMore");
    if (totalPages <= 1) {
      more.innerHTML = '<div class="more-wrap"><span class="more-hint">共 ' +
        fmtNum(total) + " 条</span></div>";
      return;
    }

    // 页码：首页、末页、当前页 ±1，其余用省略号
    var nums = [];
    var i;
    for (i = 1; i <= totalPages; i++) {
      if (i === 1 || i === totalPages || Math.abs(i - S.page) <= 1) nums.push(i);
    }
    var pageBtns = "";
    var prev = 0;
    for (i = 0; i < nums.length; i++) {
      if (prev && nums[i] - prev > 1) pageBtns += '<span class="pager-gap">…</span>';
      pageBtns += '<button type="button" class="pg-num' + (nums[i] === S.page ? " on" : "") +
        '" data-page="' + nums[i] + '"' + (nums[i] === S.page ? ' aria-current="page"' : "") +
        ">" + nums[i] + "</button>";
      prev = nums[i];
    }

    more.innerHTML = '<div class="more-wrap">' +
      '<div class="pager">' +
        '<button type="button" class="pg-btn" data-page="' + (S.page - 1) + '"' +
          (S.page <= 1 ? " disabled" : "") + ">上一页</button>" +
        pageBtns +
        '<button type="button" class="pg-btn" data-page="' + (S.page + 1) + '"' +
          (S.page >= totalPages ? " disabled" : "") + ">下一页</button>" +
      "</div>" +
      '<span class="more-hint">第 ' + S.page + " / " + totalPages + " 页 · 共 " +
        fmtNum(total) + " 条</span>" +
    "</div>";

    Array.prototype.forEach.call(more.querySelectorAll("button[data-page]"), function (b) {
      b.addEventListener("click", function () {
        if (b.disabled) return;
        var p = Number(b.getAttribute("data-page"));
        if (!isFinite(p)) return;
        S.page = p;
        renderTariff();
        var sec = $("section-tariff");
        if (sec) window.scrollTo({ top: sec.offsetTop - 8, behavior: "smooth" });
      });
    });
  }

  function rerender() {
    applyFilters();
    renderFilterCounts();
    S.page = 1;
    renderTariff();
    // 结果变化时回到列表顶部，避免停在半空
    var sec = $("section-tariff");
    if (sec) {
      var top = sec.offsetTop - 8;
      if (window.scrollY > top + 200) window.scrollTo({ top: top, behavior: "smooth" });
    }
  }

  /* ---------------- 区段：变更记录 ---------------- */

  function normHistory(raw) {
    var list = [];
    if (Array.isArray(raw)) list = raw;
    else if (raw && Array.isArray(raw.records)) list = raw.records;
    else if (raw && Array.isArray(raw.history)) list = raw.history;
    return list.filter(function (r) { return r && typeof r === "object"; });
  }

  function countOf(v) { return Array.isArray(v) ? v.length : 0; }

  function keyFacts(f) {
    var out = "";
    for (var i = 0; i < KEY_KEYS.length; i++) {
      var k = KEY_KEYS[i];
      var v = txt(f ? f[k] : "");
      if (!v) continue;
      out += "<span>" + esc(k) + " <b>" + esc(v) + "</b></span>";
    }
    return out;
  }

  function chgBlock(it, sign, ri, idx) {
    var f = (it && it.fields) || {};
    var facts = keyFacts(f);
    return '<div class="chg-item chg-link" tabindex="0" role="button"' +
      ' data-r="' + ri + '" data-kind="' + (sign === "-" ? "del" : "add") + '" data-i="' + idx + '">' +
      '<div class="chg-name">' + esc(it && it.name ? it.name : "（未命名）") + "</div>" +
      (facts ? '<div class="chg-facts">' + facts + "</div>" : "") +
    "</div>";
  }

  function diffBlock(m, ri, idx) {
    var name = m && m.name ? m.name : "（未命名）";
    var changed = (m && Array.isArray(m.changed)) ? m.changed : [];
    var rows = "";
    var coreN = 0;

    if (!changed.length) {
      rows = '<div class="tl-none">该条目标记为修改，但未记录字段级明细。</div>';
    } else {
      for (var i = 0; i < changed.length; i++) {
        var c = changed[i] || {};
        var field = txt(c.field) || "（未知字段）";
        var from = txt(c.from);
        var to = txt(c.to);
        // level: core=实质变化（价格/流量等），minor=描述性变化
        var lv = txt(c.level).toLowerCase();
        var isMinor = lv === "minor";
        if (!isMinor) coreN++;
        rows += '<div class="diff-row' + (isMinor ? " minor" : "") + '">' +
          '<div class="diff-f">' + esc(field) +
            (isMinor ? '<span class="lv-tag">描述性</span>' : "") + "</div>" +
          '<div class="diff-v">' +
            '<span class="old-val">' + esc(from || "（空）") + "</span>" +
            '<span class="diff-arrow" aria-hidden="true">→</span>' +
            '<span class="new-val">' + esc(to || "（空）") + "</span>" +
          "</div>" +
        "</div>";
      }
    }

    return '<div class="diff-item chg-link" tabindex="0" role="button"' +
      ' data-r="' + ri + '" data-kind="mod" data-i="' + idx + '">' +
      '<div class="diff-name">' + esc(name) +
        (coreN ? "" : (changed.length ? '<span class="lv-none">仅描述性变化</span>' : "")) +
      "</div>" +
      '<div class="diff-rows">' + rows + "</div>" +
    "</div>";
  }

  function historyBodyHtml(rec, ri) {
    var added = Array.isArray(rec.added) ? rec.added : [];
    var removed = Array.isArray(rec.removed) ? rec.removed : [];
    var modified = Array.isArray(rec.modified) ? rec.modified : [];
    var errors = Array.isArray(rec.errors) ? rec.errors : [];
    var html = "";

    if (added.length) {
      html += '<div class="tl-sec">' +
        '<div class="tl-sec-head">新增 ' + added.length + " 条" +
          '<span class="chip add" style="margin-left:2px">新增</span><span class="ln"></span></div>' +
        added.map(function (it, j) { return chgBlock(it, "+", ri, j); }).join("") +
      "</div>";
    }

    if (removed.length) {
      html += '<div class="tl-sec">' +
        '<div class="tl-sec-head">下架 ' + removed.length + " 条" +
          '<span class="chip del" style="margin-left:2px">下架</span><span class="ln"></span></div>' +
        removed.map(function (it, j) { return chgBlock(it, "-", ri, j); }).join("") +
      "</div>";
    }

    if (modified.length) {
      html += '<div class="tl-sec">' +
        '<div class="tl-sec-head">修改 ' + modified.length + " 条" +
          '<span class="chip mod" style="margin-left:2px">字段对比</span><span class="ln"></span></div>' +
        modified.map(function (m, j) { return diffBlock(m, ri, j); }).join("") +
      "</div>";
    }

    if (errors.length) {
      html += '<div class="tl-sec">' +
        '<div class="tl-sec-head">抓取异常 ' + errors.length + " 条" +
          '<span class="ln"></span></div>' +
        errors.map(function (e) {
          return '<div class="tl-none">· ' + esc(e) + "</div>";
        }).join("") +
      "</div>";
    }

    if (!html) {
      html = '<div class="tl-none">本次检查未发现资费变动。</div>';
    }
    return html;
  }

  function renderHistory() {
    var box = $("historyBody");
    var list = DATA.history;

    if (!list.length) {
      box.innerHTML = '<div class="empty">暂无变更记录（已建立基线快照），' +
        "后续检测到新增、下架或字段改动时会自动记录在此。</div>";
      return;
    }

    // 按 ts 倒序（正序/倒序输入都兼容）
    var sorted = list.slice().sort(function (a, b) {
      return (toTs(b.ts) || 0) - (toTs(a.ts) || 0);
    });
    var shown = sorted.slice(0, HISTORY_LIMIT);
    HIST_SHOWN = shown;   // 弹窗据此把 data-r 解析回原对象

    var html = '<div class="timeline">';
    for (var i = 0; i < shown.length; i++) {
      var r = shown[i] || {};
      var na = countOf(r.added);
      var nr = countOf(r.removed);
      var nm = countOf(r.modified);
      var ne = countOf(r.errors);
      var changeCount = na + nr + nm;
      var open = (i === 0 && changeCount > 0);

      var chips = "";
      if (na) chips += '<span class="chip add">新增 ' + na + "</span>";
      if (nr) chips += '<span class="chip del">下架 ' + nr + "</span>";
      if (nm) chips += '<span class="chip mod">修改 ' + nm + "</span>";
      if (ne) chips += '<span class="chip zero">异常 ' + ne + "</span>";
      if (!chips) chips = '<span class="chip zero">无变化</span>';

      html += '<div class="tl-item' + (changeCount ? " has-change" : "") + (i === 0 ? " latest" : "") +
        (open ? " open" : "") + '">' +
        '<div class="tl-head" tabindex="0" role="button" aria-expanded="' + open + '">' +
          '<span class="tl-time">' + esc(txt(r.ts) || "时间未知") + "</span>" +
          (i === 0 ? '<span class="tl-latest">最新</span>' : "") +
          '<span class="tl-arrow" aria-hidden="true"></span>' +
        "</div>" +
        '<div class="tl-summ">' + chips + "</div>" +
        '<div class="tl-body">' + historyBodyHtml(r, i) + "</div>" +
      "</div>";
    }
    html += "</div>";

    if (sorted.length > shown.length) {
      html += '<div class="hist-note">仅显示最近 ' + shown.length + " 批变更，共 " +
        fmtNum(sorted.length) + " 批。</div>";
    }

    box.innerHTML = html;
  }

  /* ---------------- 变更详情弹窗 ---------------- */

  var MODAL_LAST_FOCUS = null;

  // 弹窗类型元数据（chips/section 标题沿用现有命名）
  var KIND_META = {
    add: { label: "新增", chip: "chip add", sec: "新增时字段" },
    del: { label: "下架", chip: "chip del", sec: "下架前字段" },
    mod: { label: "修改", chip: "chip mod", sec: "字段对比（变更前 → 变更后）" }
  };

  function findCurrentItem(name) {
    var items = Array.isArray(DATA.items) ? DATA.items : [];   // 在售数据装载在 DATA.items
    var want = txt(name);
    if (!want) return null;
    for (var i = 0; i < items.length; i++) {
      var it = items[i];
      if (it && txt(it.name) === want) return it;
    }
    return null;
  }

  // 元信息行：只渲染数据里实际存在的键，缺失的整行不显示
  function modalMetaRows(rec) {
    var META = [["ts", "变更时间"], ["source", "数据来源"], ["generated_at", "生成时间"]];
    var rows = "";
    for (var i = 0; i < META.length; i++) {
      var v = rec ? txt(rec[META[i][0]]) : "";
      if (!v) continue;
      rows += '<div class="mrow"><span class="mk">' + esc(META[i][1]) + '</span>' +
        '<span class="mv">' + esc(v) + "</span></div>";
    }
    return rows;
  }

  function modalBodyHtml(rec, kind, item) {
    var k = KIND_META[kind] || KIND_META.mod;
    var html = "";

    var meta = modalMetaRows(rec);
    if (meta) html += '<div class="mrows">' + meta + "</div>";

    // 该次变更的详细内容
    html += '<div class="msec">' + esc(k.sec) + "</div>";

    if (kind === "mod") {
      var changed = (item && Array.isArray(item.changed)) ? item.changed : [];
      if (changed.length) {
        html += '<div class="diff-rows">';
        for (var i = 0; i < changed.length; i++) {
          var c = changed[i] || {};
          var field = txt(c.field) || "（未知字段）";
          var from = txt(c.from);
          var to = txt(c.to);
          var isMinor = txt(c.level).toLowerCase() === "minor";
          html += '<div class="diff-row' + (isMinor ? " minor" : "") + '">' +
            '<div class="diff-f">' + esc(field) +
              (isMinor ? '<span class="lv-tag">描述性</span>' : "") + "</div>" +
            '<div class="diff-v">' +
              '<span class="old-val">' + esc(from || "（空）") + "</span>" +
              '<span class="diff-arrow" aria-hidden="true">→</span>' +
              '<span class="new-val">' + esc(to || "（空）") + "</span>" +
            "</div></div>";
        }
        html += "</div>";
      } else {
        html += '<div class="tl-none">该条目标记为修改，但未记录字段级明细。</div>';
      }
    } else {
      var rowsHtml = fieldRows((item && item.fields) || {});
      html += rowsHtml ? '<div class="detail"><div class="kv">' + rowsHtml + "</div></div>"
                       : '<div class="tl-none">该条目未携带字段数据。</div>';
    }

    // 该资费的当前内容（current.json 里找得到才展示，找不到如实说明）
    html += '<div class="msec">当前内容</div>';
    var cur = findCurrentItem(item && item.name);
    if (cur && cur.fields) {
      var curRows = fieldRows(cur.fields);
      html += curRows ? '<div class="detail"><div class="kv">' + curRows + "</div></div>"
                      : '<div class="tl-none">当前条目未携带字段数据。</div>';
    } else {
      html += '<div class="tl-none">该资费不在当前在售数据中（可能已下架或更名）。</div>';
    }
    return html;
  }

  function openChgModal(rec, kind, item, triggerEl) {
    var mask = $("chgModal");
    if (!mask) return;
    var k = KIND_META[kind] || KIND_META.mod;
    var name = (item && item.name) ? item.name : "（未命名）";
    $("chgModalTitle").innerHTML =
      '<span class="' + k.chip + '">' + esc(k.label) + "</span>" + esc(name);
    $("chgModalBody").innerHTML = modalBodyHtml(rec, kind, item);
    MODAL_LAST_FOCUS = triggerEl || document.activeElement;
    mask.hidden = false;
    document.body.classList.add("modal-open");
    var closeBtn = $("chgModalClose");
    if (closeBtn) closeBtn.focus();
  }

  function closeChgModal() {
    var mask = $("chgModal");
    if (!mask || mask.hidden) return;
    mask.hidden = true;
    document.body.classList.remove("modal-open");
    var back = MODAL_LAST_FOCUS;
    MODAL_LAST_FOCUS = null;
    if (back && back.isConnected && typeof back.focus === "function") back.focus();
  }

  /* ---------------- 交互绑定 ---------------- */

  function bindTariff() {
    var input = $("searchInput");
    var clearBtn = $("clearBtn");

    var onSearch = debounce(function () {
      S.q = txt(input.value).toLowerCase();
      clearBtn.classList.toggle("show", !!input.value);
      rerender();
    }, 220);

    input.addEventListener("input", onSearch);
    input.addEventListener("search", onSearch);

    clearBtn.addEventListener("click", function () {
      input.value = "";
      S.q = "";
      clearBtn.classList.remove("show");
      rerender();
      input.focus();
    });

    $("sortSel").addEventListener("change", function (e) {
      S.sort = e.target.value || "default";
      rerender();
    });

    $("ownRow").addEventListener("click", function (e) {
      var btn = e.target.closest ? e.target.closest(".fbtn") : null;
      if (!btn) return;
      S.own = btn.getAttribute("data-own") || "";
      Array.prototype.forEach.call($("ownRow").querySelectorAll(".fbtn"), function (b) {
        b.classList.toggle("on", b === btn);
      });
      rerender();
    });

    $("typeRow").addEventListener("click", function (e) {
      var btn = e.target.closest ? e.target.closest(".fbtn") : null;
      if (!btn) return;
      S.type = btn.getAttribute("data-type") || "";
      Array.prototype.forEach.call($("typeRow").querySelectorAll(".fbtn"), function (b) {
        b.classList.toggle("on", b === btn);
      });
      rerender();
    });

    $("resetBtn").addEventListener("click", function () {
      S.q = ""; S.own = ""; S.type = ""; S.sort = "default";
      input.value = "";
      clearBtn.classList.remove("show");
      $("sortSel").value = "default";
      Array.prototype.forEach.call(document.querySelectorAll("#ownRow .fbtn"), function (b) {
        b.classList.toggle("on", (b.getAttribute("data-own") || "") === "");
      });
      Array.prototype.forEach.call(document.querySelectorAll("#typeRow .fbtn"), function (b) {
        b.classList.toggle("on", (b.getAttribute("data-type") || "") === "");
      });
      rerender();
    });

    // 卡片展开（事件委托，兼容动态追加的卡片）
    $("tariffBody").addEventListener("click", function (e) {
      var head = e.target.closest ? e.target.closest(".tc-head") : null;
      if (!head) return;
      var card = head.parentNode;
      if (!card) return;
      var open = card.classList.toggle("open");
      head.setAttribute("aria-expanded", open ? "true" : "false");
    });

    $("tariffBody").addEventListener("keydown", function (e) {
      if (e.key !== "Enter" && e.key !== " ") return;
      var head = e.target.closest ? e.target.closest(".tc-head") : null;
      if (!head) return;
      e.preventDefault();
      head.click();
    });
  }

  function bindHistory() {
    $("historyBody").addEventListener("click", function (e) {
      var head = e.target.closest ? e.target.closest(".tl-head") : null;
      if (!head && e.target.closest) head = e.target.closest(".tl-head");
      if (!head) {
        // 点击头部区域之外的标题行也能展开
        var itemEl = e.target.closest ? e.target.closest(".tl-item") : null;
        if (!itemEl) return;
        if (e.target.closest(".tl-body")) return;
        head = itemEl.querySelector(".tl-head");
        if (!head) return;
      }
      var item = head.closest(".tl-item");
      if (!item) return;
      var open = item.classList.toggle("open");
      head.setAttribute("aria-expanded", open ? "true" : "false");
    });

    $("historyBody").addEventListener("keydown", function (e) {
      if (e.key !== "Enter" && e.key !== " ") return;
      var head = e.target.closest ? e.target.closest(".tl-head") : null;
      if (!head) return;
      e.preventDefault();
      head.click();
    });
  }

  function bindModal() {
    var mask = $("chgModal");
    if (!mask) return;

    // 点遮罩空白处关闭（点在卡片内容上不关）
    mask.addEventListener("click", function (e) {
      if (e.target === mask) closeChgModal();
    });

    var closeBtn = $("chgModalClose");
    if (closeBtn) closeBtn.addEventListener("click", closeChgModal);

    document.addEventListener("keydown", function (e) {
      if (mask.hidden) return;
      if (e.key === "Escape") { e.preventDefault(); closeChgModal(); return; }
      if (e.key === "Tab") {
        // 焦点圈定在弹窗内（当前只有关闭按钮可聚焦）
        var f = mask.querySelectorAll("button, [href], input, select, textarea, [tabindex]:not([tabindex='-1'])");
        if (!f.length) return;
        var first = f[0], last = f[f.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
      }
    });

    // 变更记录条目 → 弹窗。委托监听；data-r/kind/i 是渲染时写下的数组下标，
    // 直接解析回当时那条对象，同一资费多条记录互不串扰。
    var box = $("historyBody");
    var openFromEl = function (el) {
      if (!el || !box.contains(el)) return;
      var ri = parseInt(el.getAttribute("data-r"), 10);
      var idx = parseInt(el.getAttribute("data-i"), 10);
      var kind = el.getAttribute("data-kind") || "mod";
      var rec = HIST_SHOWN[ri];
      if (!rec) return;
      var arr = kind === "add" ? rec.added : (kind === "del" ? rec.removed : rec.modified);
      if (!Array.isArray(arr)) return;
      var item = arr[idx];
      if (!item) return;
      openChgModal(rec, kind, item, el);
    };
    box.addEventListener("click", function (e) {
      var el = e.target.closest ? e.target.closest(".chg-link") : null;
      if (!el) return;
      e.preventDefault();
      openFromEl(el);
    });
    box.addEventListener("keydown", function (e) {
      if (e.key !== "Enter" && e.key !== " ") return;
      var el = e.target.closest ? e.target.closest(".chg-link") : null;
      if (!el) return;
      e.preventDefault();
      openFromEl(el);
    });
  }

  function bindChrome() {
    // 回到顶部
    var toTop = $("toTop");
    var onScroll = function () {
      toTop.classList.toggle("show", window.scrollY > 500);
    };
    window.addEventListener("scroll", onScroll, { passive: true });
    toTop.addEventListener("click", function () {
      window.scrollTo({ top: 0, behavior: "smooth" });
    });

    // 分区导航高亮
    var links = Array.prototype.slice.call(document.querySelectorAll("#nav a"));
    links.forEach(function (a) {
      a.addEventListener("click", function (ev) {
        ev.preventDefault();
        var id = a.getAttribute("href");
        var target = document.querySelector(id);
        if (target) {
          window.scrollTo({ top: target.offsetTop - 8, behavior: "smooth" });
        }
        links.forEach(function (x) { x.classList.toggle("on", x === a); });
      });
    });

    // 刷新
    var btn = $("refreshBtn");
    btn.addEventListener("click", function () {
      if (btn.disabled) return;
      btn.disabled = true;
      btn.classList.add("spin");
      boot(true).then(function () {
        btn.disabled = false;
        btn.classList.remove("spin");
      });
    });
  }

  /* ---------------- 启动 ---------------- */

  function showFatal(msg) {
    var box = $("tariffBody");
    if (box) {
      box.innerHTML = '<div class="error"><b>数据加载失败</b>' + esc(msg) +
        '<br>请确认 data/latest.json、data/current.json、data/history.json 是否已生成。</div>';
    }
  }

  function boot(isRefresh) {
    if (!isRefresh) {
      // 首次：绑定 UI，占位提示已经写在 HTML 里
      bindTariff();
      bindHistory();
      bindModal();
      bindChrome();
    }

    // 用 Promise.all 并行取三份数据；单份失败不影响其余部分渲染
    return Promise.all([
      loadJson("latest.json"),
      loadJson("current.json"),
      loadJson("history.json")
    ]).then(function (res) {
      var latest = res[0], current = res[1], history = res[2];

      /* ---- latest ---- */
      if (latest.ok && latest.data && typeof latest.data === "object") {
        DATA.latest = latest.data;
      } else {
        DATA.latest = null;
      }

      /* ---- current ---- */
      var items = [];
      if (current.ok) {
        var cd = current.data;
        if (Array.isArray(cd)) items = cd;
        else if (cd && Array.isArray(cd.items)) items = cd.items;
        else if (cd && Array.isArray(cd.data)) items = cd.data;
      }
      DATA.items = items.filter(function (it) { return it && typeof it === "object"; });
      buildIndex(DATA.items);

      /* ---- history ---- */
      DATA.history = history.ok ? normHistory(history.data) : [];

      /* ---- 渲染 ---- */
      renderStatus();
      renderStats();

      if (!latest.ok) {
        var lerr = $("runError");
        lerr.innerHTML = "<b>latest.json 读取失败</b>" + esc(latest.error || "未知错误");
        lerr.hidden = false;
        $("statusDot").className = "dot bad";
        $("statusBadge").className = "status-badge bad";
        $("statusBadge").textContent = "数据缺失";
        $("lastFetch").textContent = "—";
        $("lastFetchNote").textContent = "无法读取监控元信息文件";
      }

      if (!current.ok) {
        showFatal("current.json 读取失败：" + (current.error || "未知错误"));
      } else if (!DATA.items.length) {
        $("tariffBody").innerHTML = '<div class="empty">当前没有在库资费数据。</div>';
        $("matchCount").textContent = "0";
        $("tariffMore").innerHTML = "";
      } else {
        rerender();
      }

      if (!history.ok) {
        $("historyBody").innerHTML = '<div class="error"><b>history.json 读取失败</b>' +
          esc(history.error || "未知错误") + "</div>";
      } else {
        renderHistory();
      }

      // 自测/调试钩子
      window.__HN__ = {
        latest: DATA.latest,
        itemCount: DATA.items.length,
        historyCount: DATA.history.length,
        errors: {
          latest: latest.ok ? null : latest.error,
          current: current.ok ? null : current.error,
          history: history.ok ? null : history.error
        }
      };
    }).catch(function (e) {
      // 兜底：任何意外异常都不要白屏
      showFatal(e && e.message ? e.message : String(e));
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () { boot(false); });
  } else {
    boot(false);
  }
})();
