// 用**线上真实数据**跑一遍前端，确认站点在 GitHub Pages 上渲染正常。
// 与 /tmp/hnt/verify_e2e.js 的区别：那个用本地构造的假变更，这个直接拉线上 JSON。
//
// 三条关键设计（都是踩过坑的）：
//   1) 断言不写死条数。资费条数会随源站上下架变化（2026-12-01 就因为源站下架 9 条
//      从 1546 变成 1537），写死 "1,546" 会在数据真实变化时误报失败。
//      改为：先读线上 latest.json 拿到当前真值，再和页面渲染出的数字比对。
//   2) 数据用 node 原生 fetch 预取，再喂给 jsdom。实测在 jsdom 里 fetch 821KB 的
//      current.json 要 8~12 秒（偶尔 20 秒都不返回），而 node 原生 fetch 只要 0.7~3 秒，
//      瓶颈在 jsdom 处理 body，不在网络。预取后渲染是纯内存操作，秒级完成且稳定。
//   3) 不能只等 stTotal 出数字。stTotal 来自 latest.json（很小），而资费卡片要等
//      current.json 渲染完才有。只等 stTotal 会在慢网下拿到「卡片 0 张」。
//      改为：等 window.__HN__ 出现且 itemCount > 0（app.js 在全部渲染完成后才挂这个钩子）。
// 优先使用项目内依赖；保留旧路径仅为兼容历史离线环境。
let JSDOM;
try {
  ({ JSDOM } = require('jsdom'));
} catch (e) {
  ({ JSDOM } = require('/tmp/hnt/node_modules/jsdom'));
}
const fs = require('fs');
const path = require('path');

const SITE = path.resolve(__dirname, '..', 'site');
const BASE = (process.env.HN_VERIFY_BASE || 'https://gvilful.github.io/hn-tariff-monitor/').replace(/\/?$/, '/');

const html = fs.readFileSync(path.join(SITE, 'index.html'), 'utf8');
const appjs = fs.readFileSync(path.join(SITE, 'app.js'), 'utf8');

const errors = [];

// 原生 fetch 拉一个资源，失败重试；返回纯文本
async function grab(file, tries = 4) {
  let lastErr;
  for (let i = 1; i <= tries; i++) {
    try {
      const r = await fetch(BASE + 'data/' + file + '?t=' + Date.now(), {
        cache: 'no-store',
        headers: { 'User-Agent': 'hn-tariff-verify' },
      });
      if (!r.ok) throw new Error('HTTP ' + r.status + ' ' + r.statusText);
      const txt = await r.text();
      if (!txt || !txt.trim()) throw new Error('文件为空');
      return txt;
    } catch (e) {
      lastErr = e;
      if (i < tries) await new Promise((r) => setTimeout(r, 600 * i));
    }
  }
  throw new Error('拉取 ' + file + ' 失败（重试 ' + tries + ' 次）：' + lastErr.message);
}

(async () => {
  // ---- 预取线上三份真实数据 ----
  let latestTxt, currentTxt, historyTxt;
  try {
    [latestTxt, currentTxt, historyTxt] = await Promise.all([
      grab('latest.json'),
      grab('current.json'),
      grab('history.json'),
    ]);
  } catch (e) {
    console.log(e.message);
    process.exit(1);
  }

  const truth = JSON.parse(latestTxt);
  const wantTotal = truth.total;
  const CUR = { 'current.json': currentTxt, 'history.json': historyTxt, 'latest.json': latestTxt };

  const dom = new JSDOM(html, {
    url: BASE,
    runScripts: 'outside-only',   // 关键：resources:'usable' 加载不起脚本，必须手动 eval
    pretendToBeVisual: true,
  });
  const w = dom.window;
  w.addEventListener('error', (e) => errors.push('window.onerror: ' + (e.message || e)));

  // 站内 fetch 直接从预取的文本返回，形状与 app.js 的用法一致（ok/status/statusText/text）
  w.fetch = (u) => {
    const name = String(u).split('/').pop().split('?')[0];
    const body = CUR[name];
    if (body === undefined) {
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found', text: () => Promise.resolve('') });
    }
    return Promise.resolve({ ok: true, status: 200, statusText: 'OK', text: () => Promise.resolve(body) });
  };

  w.eval(appjs);

  // 等全部渲染完成：__HN__ 出现且 itemCount > 0
  const deadline = Date.now() + 20000;
  let ready = false;
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 200));
    if (w.__HN__ && w.__HN__.itemCount > 0) { ready = true; break; }
  }
  if (!ready) errors.push('等待 20s 仍未渲染出资费卡片（渲染失败或异常）');
  await new Promise((r) => setTimeout(r, 300));   // 让分页/变更区收尾

  const d = w.document;
  const g = (id) => (d.getElementById(id) || {}).textContent;
  const t = (s) => (s || '').trim();

  console.log('=== 线上站点渲染结果 ===');
  const total = t(g('stTotal'));
  const changed = t(g('stChanged'));
  const when = t(g('lastFetch'));
  console.log('  资费总数  :', total, '（线上真值 ' + wantTotal + '）');
  console.log('  变更记录  :', changed);
  console.log('  最近抓取  :', when);
  console.log('  数据更新  :', t(g('metaUpdated')));
  console.log('  来源      :', t(g('metaSource')));
  console.log('  卡片数量  :', d.querySelectorAll('.tcard').length);
  console.log('  匹配提示  :', t(g('matchCount')));
  console.log('  加载更多  :', t(g('tariffMore')));

  const dot = d.getElementById('statusDot');
  const dotCls = dot ? (dot.className || dot.getAttribute('class') || '') : '';
  console.log('  状态点    :', dotCls || '(无)');
  console.log('  状态徽标  :', t(g('statusBadge')));
  console.log('  状态说明  :', t(g('lastFetchNote')));

  console.log('\n  JS 错误   :', errors.length ? errors : '无 ✓');

  // ---- 断言：全部对线上真值，不写死数字 ----
  const num = (s) => Number(String(s).replace(/[^\d]/g, ''));
  const cards = d.querySelectorAll('.tcard').length;
  const shown = num(total);
  const pagerText = t(g('tariffMore'));
  // 从分页文案里取「共 N 条」，确认全量数据都进了前端索引（不只是首屏 20 条）
  const pagerMatch = pagerText.match(/共\s*([\d,]+)\s*条/);
  const pagerTotal = pagerMatch ? Number(pagerMatch[1].replace(/,/g, '')) : null;

  const checks = [
    ['总数与线上真值一致', shown === wantTotal, shown + ' vs ' + wantTotal],
    ['卡片已渲染', cards > 0, cards + ' 张'],
    ['分页总数与线上一致', pagerTotal === wantTotal, String(pagerTotal)],
    ['无 JS 错误', errors.length === 0, errors.join('; ')],
    ['抓取时间有值', !!when && /\d{4}-\d{2}-\d{2}/.test(when), when || ''],
    ['抓取状态正常', dotCls === 'dot live', dotCls || '(无)'],
  ];

  console.log('\n=== 断言 ===');
  let allOk = true;
  for (const [name, ok, detail] of checks) {
    if (!ok) allOk = false;
    console.log('  ' + name + '  :', ok ? '✓' : '✗ (' + detail + ')');
  }

  // 变更区不应白屏
  const hist = d.getElementById('historyBody');
  console.log('  变更区子节点    :', hist ? hist.children.length + ' 个' : '(无该节点)');

  process.exit(allOk ? 0 : 1);
})();
