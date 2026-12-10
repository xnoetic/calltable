/* calltable 叫号大屏: a split-flap board fed by /api/state, with a ticket console in the foreground.
   Zero dependencies; needs engine.js (Hall.Engine). Query flags: demo=1, freeze=<s>, q=0|1|2, chrome=0. */
(function () {
'use strict';
const BOOT = window.__HALL__ || {};
const Q = new URLSearchParams(location.search);
const DEMO = Q.get('demo') === '1';
const FREEZE = DEMO ? (parseFloat(Q.get('freeze')) || 0) : 0;
const $ = (id) => document.getElementById(id);
const F_FLAP = '"Bahnschrift","DIN Alternate","DIN Condensed","Roboto Condensed","Arial Narrow",sans-serif';
const F_UI = '"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",system-ui,sans-serif';
const F_MONO = '"Cascadia Mono","Consolas","SF Mono",ui-monospace,monospace';
const ls = {
  get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode: keep it for this page only */ } },
};

/* ------------------------------------------------------------------ words */
const ST = {
  queued: { zh: '排队中' }, running: { zh: '运行中' },
  succeeded: { zh: '成功', stamp: '通过', ink: '#0a7a55' }, failed: { zh: '失败', stamp: '失败', ink: '#c22525' },
  timeout: { zh: '超时', stamp: '超时', ink: '#8f5c12' }, error: { zh: '错误', stamp: '错误', ink: '#8f1d1d' },
  cancelled: { zh: '已取消', stamp: '已取消', ink: '#555a61' },
};
const isDone = (s) => s !== 'queued' && s !== 'running';
const p2 = (n) => String(n).padStart(2, '0');
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
const lerp = (a, b, k) => a + (b - a) * k;
const easeOut = (x) => 1 - Math.pow(1 - x, 3);
const smooth = (x) => x * x * (3 - 2 * x);
function no6(id) { const m = /([0-9a-z]+)$/i.exec(String(id || '')); return (m ? m[1] : String(id || '')).slice(-6).toUpperCase(); }
/* five flap cells */
function dur5(s) {
  if (s == null || !isFinite(s) || s < 0) return ' --  ';
  s = Math.floor(s);
  if (s < 6000) return p2(Math.floor(s / 60)) + ':' + p2(s % 60);
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60);
  return h < 10 ? h + 'H' + p2(m) + 'M' : String(Math.min(h, 9999)).padStart(4) + 'H';
}
function eta5(s) {
  if (s == null || !isFinite(s)) return ' --  ';
  if (s < 60) return '~' + p2(Math.max(1, Math.round(s))) + 'S ';
  const m = Math.round(s / 60);
  return m < 100 ? '~' + p2(m) + 'M ' : '~' + p2(Math.min(99, Math.round(m / 60))) + 'H ';
}
function human(s) {
  if (s == null || !isFinite(s)) return '未知';
  s = Math.max(0, Math.round(s));
  if (s < 60) return s + ' 秒';
  const m = Math.floor(s / 60);
  return m < 60 ? m + ' 分 ' + p2(s % 60) + ' 秒' : Math.floor(m / 60) + ' 小时 ' + p2(m % 60) + ' 分';
}
function dayStamp(ts) { const d = new Date(ts * 1000); return d.getFullYear() + '/' + d.getMonth() + '/' + d.getDate(); }
function clockOf(ts) { const d = new Date(ts * 1000); return p2(d.getHours()) + ':' + p2(d.getMinutes()) + ':' + p2(d.getSeconds()); }
function when(ts, now) {
  if (!ts) return '—';
  const d = new Date(ts * 1000), day = dayStamp(ts) === dayStamp(now) ? '' : (d.getMonth() + 1) + '月' + d.getDate() + '日 ';
  return day + clockOf(ts);
}

/* ------------------------------------------------------------------ model */
function hostOf(h) {
  const sys = h.system || {}, slots = h.slots || {}, used = h.used || {};
  const mem = sys.mem_total_gb != null && sys.mem_free_gb != null
    ? Math.round(sys.mem_total_gb - sys.mem_free_gb) + '/' + Math.round(sys.mem_total_gb) + 'G' : '';
  return { name: String(h.name || ''), os: String(h.os || ''), online: !!h.online, draining: !!h.draining, diskLow: !!h.disk_low,
    onDemand: !!h.on_demand, heavy: [used.heavy || 0, slots.heavy || 0], light: [used.light || 0, slots.light || 0],
    queue: h.queue || 0, mem, load: sys.load1 != null ? Number(sys.load1).toFixed(1) : '' };
}
function rowOf(j) {
  const q = j.queue || {};
  let time;
  if (j.status === 'running') time = { since: j.started || j.created || 0 };
  else if (j.status === 'queued') time = { text: eta5(q.wait_seconds) };
  else time = { text: j.started && j.finished ? dur5(j.finished - j.started) : ' --  ' };
  return { id: j.id, no: no6(j.id), project: j.project || '', label: j.label || '', agent: j.agent || j.submitter || '',
    host: j.host || '', status: j.status, time, job: j };
}
function derive(state) {
  const now = state.server_time || Date.now() / 1000, today = dayStamp(now);
  const ahead = (j) => (j.queue && j.queue.ahead != null ? j.queue.ahead : (j.ahead || 0));
  const running = (state.running || []).slice().sort((a, b) => (a.started || 0) - (b.started || 0));
  const queued = (state.queued || []).slice().sort((a, b) => ahead(a) - ahead(b) || (a.created || 0) - (b.created || 0));
  const jobs = state.jobs || [];
  const recent = jobs.filter((j) => isDone(j.status)).sort((a, b) => (b.finished || b.created || 0) - (a.finished || a.created || 0));
  const count = (set) => jobs.filter((j) => set.indexOf(j.status) >= 0 && dayStamp(j.finished || j.created || 0) === today).length;
  const hosts = (state.hosts || []).map(hostOf);
  const byId = new Map();
  for (const j of jobs) byId.set(j.id, j);
  for (const j of queued) byId.set(j.id, j);
  for (const j of running) byId.set(j.id, j);
  return { now, version: state.version || '', hosts, byId,
    live: running.concat(queued).map(rowOf), recent: recent.map(rowOf),
    stats: { running: running.length, queued: queued.length, ok: count(['succeeded']), bad: count(['failed', 'timeout', 'error']),
      online: hosts.filter((h) => h.online).length, hosts: hosts.length } };
}
const MAX_PAGES = 8;
function paginate(m, rows) {
  const pages = clamp(Math.ceil((m.live.length + Math.min(2, m.recent.length)) / rows), 1, MAX_PAGES);
  const live = m.live.slice(0, pages * rows);
  m.pages = pages; m.hiddenLive = m.live.length - live.length;
  m.all = live.concat(m.recent.slice(0, pages * rows - live.length));
}
const hostSig = (hosts) => hosts.map((h) => h.name + ':' + h.heavy[1] + ':' + h.light[1]).join('|');

/* ----------------------------------------------------------------- layout */
const CW = 1.0, CH = 1.56, PX = 1.08, PY = 1.92, GAP = 0.8, PAD = 1.3, HEAD = 1.7, SIDE = 1.5, FOV = 23.5;
const TH = Math.tan(FOV * Math.PI / 360);
const DEMO_LOOP = 24, PULSE = Math.PI * 2 / 3;   /* lamp breathing: 3 s, a whole number of beats per demo loop */
const PLATE_W = 21.38;
function layoutFor(w, h, nHosts) {
  const asp = w / Math.max(h, 1), wide = asp >= 1.25;
  const fields = wide ? [
    { key: 'no', zh: '号', en: 'NO.', n: 6 }, { key: 'project', zh: '项目', en: 'PROJECT', n: 9 },
    { key: 'label', zh: '标签', en: 'LABEL', n: 10 }, { key: 'agent', zh: '提交人', en: 'BY', n: 11 },
    { key: 'host', zh: '窗口', en: 'HOST', n: 8 }, { key: 'status', zh: '状态', en: 'STATUS', tile: 4.3 },
    { key: 'time', zh: '用时', en: 'TIME', n: 5 },
  ] : [
    { key: 'no', zh: '号', en: 'NO.', n: 6 }, { key: 'project', zh: '项目', en: 'PROJECT', n: 8 },
    { key: 'host', zh: '窗口', en: 'HOST', n: 8 }, { key: 'status', zh: '状态', en: 'STATUS', tile: 4.3 },
    { key: 'time', zh: '用时', en: 'TIME', n: 5 },
  ];
  let x = 0;
  for (const f of fields) { f.w = f.tile || (f.n - 1) * PX + CW; f.x = x; x += f.w + GAP; }
  const FW = x - GAP, WI = FW + PAD * 2, fullW = WI + SIDE * 2;
  for (const f of fields) f.x -= FW / 2;
  const perRow = wide ? (nHosts > 3 ? 4 : 3) : 2, cap = perRow * (wide ? 2 : 3);
  const shown = clamp(nHosts, 1, cap), hostRows = Math.ceil(shown / perRow);
  const PW = (fullW - 3) / perRow, ps = Math.min(1, PW / PLATE_W), plateH = 4.1 * ps;
  const TOP = wide ? 4.6 : 9.4, BOT = 1.1 + hostRows * plateH, ROOM = wide ? 4 : 10;
  const rows = clamp(Math.floor(((fullW + 9) / asp - 7 - ROOM - TOP - BOT - HEAD - 0.5) / PY), 8, wide ? 12 : 24);
  const HI = rows * PY + HEAD + 0.5;
  return { wide, fields, FW, WI, fullW, perRow, cap, shown, hostRows, PW, ps, plateH, TOP, BOT, ROOM, rows, HI,
    cy: (TOP - BOT) / 2, fullH: HI + TOP + BOT, key: [wide ? 'w' : 't', rows, perRow, hostRows].join('.') };
}

/* ------------------------------------------------------------------ scene */
const CHARS = ' ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-+:.~/#';
const TILES = [
  { key: '', text: '', bg: ['#141416', '#0c0c0e'], fg: '#fff' },
  { key: 'queued', text: '排队中', bg: ['#f7b733', '#e9a213'], fg: '#1a1204' },
  { key: 'running', text: '运行中', bg: ['#276fdc', '#1b5cc4'], fg: '#ffffff' },
  { key: 'succeeded', text: '成功', bg: ['#0a8459', '#0a7850'], fg: '#ffffff' },
  { key: 'failed', text: '失败', bg: ['#d93636', '#c22525'], fg: '#ffffff' },
  { key: 'timeout', text: '超时', bg: ['#a06a16', '#8f5c12'], fg: '#ffffff' },
  { key: 'cancelled', text: '已取消', bg: ['#666c73', '#555a61'], fg: '#ffffff' },
  { key: 'error', text: '错误', bg: ['#8f1d1d', '#771616'], fg: '#ffffff' },
];
const tileOf = (k) => Math.max(0, TILES.findIndex((t) => t.key === k));
function rr(ctx, x, y, w, h, r) { ctx.beginPath(); ctx.roundRect(x, y, w, h, r); }
function fitText(ctx, text, x, y, maxW) {
  const m = ctx.measureText(text).width, k = Math.min(1, maxW / Math.max(m, 1));
  ctx.save(); ctx.translate(x, y); ctx.scale(k, 1); ctx.fillText(text, 0, 0); ctx.restore();
}
function card(ctx, w, h, bg0, bg1) {
  const g = ctx.createLinearGradient(0, 0, 0, h);
  g.addColorStop(0, bg0); g.addColorStop(0.495, bg1); g.addColorStop(0.505, bg0); g.addColorStop(1, bg1);
  ctx.fillStyle = g; rr(ctx, 3, 3, w - 6, h - 6, Math.min(w, h) * 0.07); ctx.fill();
}
function split(ctx, w, h) {
  ctx.fillStyle = 'rgba(0,0,0,.55)'; ctx.fillRect(0, h / 2 - 6, w, 12);
  ctx.clearRect(0, h / 2 - 3, w, 6);
  ctx.clearRect(0, h / 2 - 13, 8, 26); ctx.clearRect(w - 8, h / 2 - 13, 8, 26);
}
const LOGO = ['M11 8h12a2 2 0 0 1 2 2v3.4a2.8 2.8 0 0 0 0 5.6V24a2 2 0 0 1-2 2H11a2 2 0 0 1-2-2v-5a2.8 2.8 0 0 0 0-5.6V10a2 2 0 0 1 2-2Z',
  'M18.6 13.2h5.2M18.6 17h5.2M18.6 20.8h3.2', 'M14.7 9.4v15.2'];
function tearSeed(no) { let s = 7; for (const c of String(no)) s = (s * 31 + c.charCodeAt(0)) >>> 0; return s; }
function drawTicket(ctx, w, h, t) {
  const TEAR = 432;
  ctx.fillStyle = '#f9f6ef'; rr(ctx, 0, 0, w, h, 16); ctx.fill();
  ctx.globalCompositeOperation = 'destination-out';
  ctx.beginPath(); ctx.arc(0, TEAR, 17, 0, 7); ctx.fill(); ctx.beginPath(); ctx.arc(w, TEAR, 17, 0, 7); ctx.fill();
  ctx.globalCompositeOperation = 'source-over';
  ctx.textAlign = 'center'; ctx.textBaseline = 'alphabetic';
  ctx.fillStyle = '#6b6f76'; ctx.font = '700 28px ' + F_UI; ctx.letterSpacing = '8px'; ctx.fillText('calltable 号票', w / 2 + 4, 56); ctx.letterSpacing = '0px';
  ctx.fillStyle = '#14171c'; ctx.font = '700 104px ' + F_FLAP; fitText(ctx, '#' + t.no, w / 2, 166, w - 40);
  ctx.fillStyle = '#2a2e35'; ctx.font = '600 40px ' + F_UI; fitText(ctx, t.project + (t.label ? ' · ' + t.label : ''), w / 2, 232, w - 40);
  if (t.stamp) { ctx.fillStyle = '#353a42'; ctx.font = '600 34px ' + F_UI; fitText(ctx, t.line1 + ' · ' + t.line2, w / 2, 284, w - 36); }
  else {
    ctx.fillStyle = '#14171c'; ctx.font = '700 48px ' + F_UI; fitText(ctx, t.line1, w / 2, 318, w - 40);
    ctx.fillStyle = '#353a42'; ctx.font = '600 34px ' + F_UI; fitText(ctx, t.line2, w / 2, 376, w - 40);
  }
  ctx.strokeStyle = '#b9b4a8'; ctx.lineWidth = 3; ctx.setLineDash([12, 12]); ctx.beginPath(); ctx.moveTo(34, TEAR); ctx.lineTo(w - 34, TEAR); ctx.stroke(); ctx.setLineDash([]);
  ctx.fillStyle = '#2a2e35'; let x = 58, seed = tearSeed(t.no);
  while (x < w - 62) { seed = (seed * 1103515245 + 12345) >>> 0; const b = 3 + ((seed >>> 16) % 3) * 3; ctx.fillRect(x, 462, b, 82); x += b + 5 + ((seed >>> 20) % 2) * 3; }
  ctx.fillStyle = '#5b6068'; ctx.font = '500 19px ' + F_MONO; fitText(ctx, t.id, w / 2, 578, w - 30);
  if (t.stamp) {
    const s = ST[t.stamp] || ST.error;
    ctx.save(); ctx.translate(w * 0.5, 358); ctx.rotate(t.angle); ctx.globalAlpha = 0.92;
    ctx.strokeStyle = ctx.fillStyle = s.ink; ctx.lineWidth = 11; rr(ctx, -140, -56, 280, 112, 20); ctx.stroke();
    ctx.font = '900 ' + (s.stamp.length > 2 ? 66 : 80) + 'px ' + F_UI; ctx.textBaseline = 'middle'; ctx.letterSpacing = '8px'; ctx.fillText(s.stamp, 4, 4);
    ctx.restore();
  }
}
const sub = (a, b) => [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
const cross = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
const norm = (v) => { const l = Math.hypot(v[0], v[1], v[2]) || 1; return [v[0] / l, v[1] / l, v[2] / l]; };
function basis(eye, tgt) { const f = norm(sub(tgt, eye)), r = norm(cross(f, [0, 1, 0])); return { f, r, u: cross(r, f) }; }

function makeScene(stage, L, hosts, qual) {
  const canvas = document.createElement('canvas');
  canvas.setAttribute('aria-hidden', 'true');
  stage.replaceChildren(canvas);
  const eng = new Hall.Engine(canvas, { samples: qual.samples, shadowSize: qual.shadow, scale: qual.scale });
  const { fields, WI, fullW, fullH, HI, TOP, BOT, cy } = L, ROWS = L.rows;
  const rowY = (r) => HI / 2 - HEAD - PY * r - CH / 2 - 0.25;
  const S = { eng, canvas, L, rows: ROWS, sig: hostSig(hosts.slice(0, L.cap)), calm: false, time: 0, mouse: { x: 0, y: 0, sx: 0, sy: 0 } };

  /* ------------------------------------------------------------- lights */
  const env = eng.env;
  env.key = { dir: [-0.22, 0.82, 0.52], color: [1.0, 0.93, 0.82], power: 3.2 };
  env.fill = { dir: [0.7, -0.2, 0.7], color: [0.55, 0.65, 1.0], power: 0.22 };
  env.sky = [0.05, 0.052, 0.06]; env.ground = [0.012, 0.011, 0.010]; env.amb = 1.0;
  env.boxes = [
    { dir: [0.0, 0.95, 0.3], size: 16, color: [1.0, 0.94, 0.85], power: 2.6 },
    { dir: [-0.8, 0.25, 0.55], size: 9, color: [0.7, 0.8, 1.0], power: 1.0 },
  ];
  const spotY = HI / 2 + TOP + 14, sx = fullW * 0.27;
  const conLight = { pos: [0, 0, 60], radius: 30, color: [1.0, 0.9, 0.76], power: 1.5 };
  env.points = [
    { pos: [-sx, spotY, 30], dir: [0.05, -0.74, -0.67], cone: 34, radius: 70, color: [1.0, 0.86, 0.66], power: 4.2 },
    { pos: [0, spotY + 1, 32], dir: [0.0, -0.72, -0.69], cone: 34, radius: 70, color: [1.0, 0.88, 0.7], power: 4.0 },
    { pos: [sx, spotY, 30], dir: [-0.05, -0.74, -0.67], cone: 34, radius: 70, color: [1.0, 0.86, 0.66], power: 4.2 },
    conLight,
  ];
  env.fog = { color: [0.012, 0.012, 0.014], density: 0.0016, start: 90, emisCut: 0.9 };
  env.bg = { top: [0.012, 0.012, 0.014], bottom: [0.006, 0.006, 0.007], glow: [0, 0, 0], gx: 0.5, gy: 0.5, gr: 0.4, ga: 1 };
  env.shadow = { center: [0, cy - 4, 10], radius: Math.max(fullW, fullH) * 0.5 + 22, depth: 260, soft: 2.6, bias: 0.06, zbias: 0.0006 };
  eng.post.exposure = 1.0; eng.post.bloom = 0.55; eng.post.threshold = 1.7; eng.post.vignette = 0.5; eng.post.grain = 0.022; eng.post.ca = 0.008;
  eng.post.dof = { on: qual.dof, focus: 84, aperture: 5, maxBlur: 12, step: 1.0 };

  /* ----------------------------------------------------------- textures */
  const GW = 128, GH = 200, GLYPHS = 128, BASE = CHARS.length;
  const glyphs = eng.texArray(GW, GH, GLYPHS), extra = new Map();
  function drawGlyph(i, ch) {
    glyphs.draw(i, (ctx, w, h) => {
      card(ctx, w, h, i ? '#1b1b1e' : '#141416', i ? '#111113' : '#0c0c0e');
      ctx.fillStyle = '#f6f1e4'; ctx.textAlign = 'center';
      if (ch.codePointAt(0) > 0x2e7f) {
        ctx.textBaseline = 'middle'; ctx.font = '600 ' + Math.round(h * 0.54) + 'px ' + F_UI;
        fitText(ctx, ch, w / 2, h / 2 + 5, w * 0.9);
      } else {
        ctx.textBaseline = 'alphabetic'; ctx.font = '600 ' + Math.round(h * 0.74) + 'px ' + F_FLAP;
        try { ctx.fontStretch = 'condensed'; } catch (e) { /* older canvas: regular width */ }
        fitText(ctx, ch, w / 2, h / 2 + ctx.measureText('H').actualBoundingBoxAscent / 2, w * 0.8);
      }
      split(ctx, w, h);
    });
  }
  for (let i = 0; i < BASE; i++) drawGlyph(i, CHARS[i]);
  const flaps = [];
  /* characters outside the reel (CJK labels, underscores…) get a card painted on demand */
  function glyphOf(ch) {
    const k = CHARS.indexOf(ch);
    if (k >= 0) return k;
    if (extra.has(ch)) return extra.get(ch);
    let layer = BASE + extra.size;
    if (layer >= GLYPHS) {
      const used = new Set();
      for (const f of flaps) { used.add(f.cur); if (f.t >= 0) used.add(f.next); for (const q of f.q) used.add(q); }
      let victim = null;
      for (const [c, l] of extra) if (!used.has(l)) { victim = c; layer = l; break; }
      if (victim == null) return CHARS.indexOf('#');
      extra.delete(victim);
    }
    extra.set(ch, layer); drawGlyph(layer, ch);
    return layer;
  }
  const TW = 552, THH = 200;
  const tiles = eng.texArray(TW, THH, TILES.length);
  TILES.forEach((t, i) => tiles.draw(i, (ctx, w, h) => {
    card(ctx, w, h, t.bg[0], t.bg[1]);
    ctx.fillStyle = t.fg; ctx.textBaseline = 'middle'; ctx.font = '700 ' + Math.round(h * 0.52) + 'px ' + F_UI;
    if (t.text) {
      const chars = t.text.split(''), sp = chars.length === 2 ? 44 : 14;
      const tw = chars.reduce((s, c) => s + ctx.measureText(c).width, 0) + sp * (chars.length - 1);
      let x = w / 2 - tw / 2; ctx.textAlign = 'left';
      for (const c of chars) { ctx.fillText(c, x, h / 2 + 4); x += ctx.measureText(c).width + sp; }
    }
    split(ctx, w, h);
  }));
  const plates = eng.texArray(1024, 256, 1 + L.shown);
  function drawLogo(version) {
    plates.draw(0, (ctx) => {
      ctx.strokeStyle = '#f3eee2'; ctx.lineJoin = 'round'; ctx.lineCap = 'round';
      ctx.save(); ctx.translate(22, 36); ctx.scale(5.6, 5.6);
      ctx.lineWidth = 1.7; ctx.stroke(new Path2D(LOGO[0]));
      ctx.lineWidth = 1.5; ctx.stroke(new Path2D(LOGO[1]));
      ctx.setLineDash([1.6, 2.6]); ctx.lineWidth = 1.2; ctx.stroke(new Path2D(LOGO[2])); ctx.restore();
      ctx.fillStyle = '#f3eee2'; ctx.textBaseline = 'alphabetic';
      ctx.font = '700 132px ' + F_UI; ctx.fillText('calltable', 196, 150);
      ctx.fillStyle = '#a39e92'; ctx.font = '500 40px ' + F_UI;
      fitText(ctx, '取号 · 排队 · 叫号    验证任务队列' + (version ? ' · hub v' + version : ''), 204, 222, 800);
    });
  }
  drawLogo('');
  function drawPlate(i, h, more) {
    plates.draw(1 + i, (ctx) => {
      ctx.textBaseline = 'alphabetic';
      if (!h) {
        ctx.fillStyle = '#a39e92'; ctx.font = '600 56px ' + F_UI;
        ctx.fillText(more ? '另有 ' + more + ' 个窗口未显示' : '尚未注册执行器', 92, 146);
        return;
      }
      ctx.fillStyle = '#f3eee2'; ctx.font = '600 96px ' + F_FLAP;
      try { ctx.fontStretch = 'condensed'; } catch (e) { /* regular width */ }
      fitText(ctx, h.name.toUpperCase(), 92, 112, 500);
      ctx.fillStyle = '#a39e92'; ctx.font = '500 34px ' + F_UI;
      fitText(ctx, [h.os, h.onDemand ? '按需' : '', h.mem ? '内存 ' + h.mem : '', h.load ? 'load ' + h.load : ''].filter(Boolean).join(' · '), 96, 168, 500);
      const flag = !h.online ? '离线' : h.diskLow ? '磁盘告急' : h.draining ? '排空中' : '';
      ctx.fillText('排队 ' + h.queue, 96, 220);
      if (flag) { ctx.fillStyle = h.online ? '#ffb84d' : '#ff7a6b'; ctx.font = '600 34px ' + F_UI; ctx.fillText(flag, 260, 220); }
      ctx.font = '600 28px ' + F_UI; ctx.fillStyle = '#b8b2a5';
      ctx.fillText('HEAVY  ' + h.heavy[0] + '/' + h.heavy[1], 620, 70);
      if (h.light[1]) ctx.fillText('LIGHT  ' + h.light[0] + '/' + h.light[1], 620, 184);
    });
  }
  const labels = eng.texArray(512, 64, 16), LBL = {};
  function label(name, zh, en) {
    const i = LBL[name] != null ? LBL[name] : (LBL[name] = Object.keys(LBL).length);
    labels.draw(i, (ctx) => {
      ctx.textBaseline = 'middle'; ctx.fillStyle = '#d9d3c5'; ctx.font = '600 40px ' + F_UI; ctx.fillText(zh, 4, 34);
      const zw = ctx.measureText(zh).width; ctx.fillStyle = '#948f84'; ctx.font = '600 30px ' + F_UI;
      ctx.letterSpacing = '4px'; ctx.fillText(en, 4 + zw + 18, 36);
    });
    return i;
  }
  fields.forEach((f) => label(f.key, f.zh, f.en));
  [['s_run', '运行中', 'RUNNING'], ['s_q', '排队', 'QUEUED'], ['s_ok', '今日成功', 'PASSED'], ['s_bad', '今日异常', 'FAILED'],
    ['s_clock', 'HUB', 'TIME'], ['c_take', '取号', 'TAKE'], ['c_stamp', '盖章', 'STAMP']].forEach((s) => label(s[0], s[1], s[2]));
  LBL.note = Object.keys(LBL).length;
  function drawNote(text, warn) {
    labels.draw(LBL.note, (ctx, w) => {
      ctx.textBaseline = 'middle'; ctx.textAlign = 'right'; ctx.fillStyle = warn ? '#ffb84d' : '#a39e92';
      ctx.font = '600 34px ' + F_UI; fitText(ctx, text, w - 4, 35, w - 12);
    });
  }
  drawNote('', false);
  const tickets = eng.texArray(384, 600, 2);

  /* ------------------------------------------------------------ objects */
  const board = eng.group();
  const M_FRAME = { color: '#17181a', metal: 1, rough: 0.42, grain: 0.05 };
  const M_DARK = { color: '#070708', rough: 0.9 };
  const M_RAIL = { color: '#222326', metal: 1, rough: 0.5 };
  eng.mesh(eng.rbox(fullW - 0.4, fullH - 0.4, 1.0, 0), M_DARK, board).pos(0, cy, -1.1);
  eng.mesh(eng.rbox(fullW, TOP, 3.4, 0.32), M_FRAME, board).pos(0, HI / 2 + TOP / 2, 0.1);
  eng.mesh(eng.rbox(fullW, BOT, 3.4, 0.32), M_FRAME, board).pos(0, -HI / 2 - BOT / 2, 0.1);
  eng.mesh(eng.rbox(SIDE, fullH, 3.4, 0.32), M_FRAME, board).pos(-WI / 2 - SIDE / 2, cy, 0.1);
  eng.mesh(eng.rbox(SIDE, fullH, 3.4, 0.32), M_FRAME, board).pos(WI / 2 + SIDE / 2, cy, 0.1);
  const railGeo = eng.rbox(WI - 0.5, 0.1, 0.7, 0);
  for (let r = 0; r <= ROWS; r++) eng.mesh(railGeo, M_RAIL, board).pos(0, rowY(r) + CH / 2 + (PY - CH) / 2, -0.2);
  for (const s of [-1, 1]) eng.mesh(eng.cyl(0.28, 80, 0, 20), { color: '#3a3b3f', metal: 1, rough: 0.35 }, board).pos(s * (fullW / 2 - 6), HI / 2 + TOP - 0.2, -0.3);
  eng.mesh(eng.plane(640, 420), { color: '#222327', rough: 0.95, grain: 0.1 }, eng.root).pos(0, 0, -7);
  const screw = eng.cyl(0.22, 0.08, 0.04, 16);
  for (const a of [-1, 1]) for (const b of [-1, 1])
    eng.mesh(screw, { color: '#6b6c70', metal: 1, rough: 0.3 }, board).pos(a * (fullW / 2 - 0.75), cy + b * (fullH / 2 - 0.75), 1.8).rot(Math.PI / 2, 0, 0);
  const decalM = (tex, layer, more) => Object.assign({ tex, layer, blend: 'blend', color: '#ffffff', rough: 0.6, cast: false }, more || {});
  const ZF = 1.82;
  fields.forEach((f) => eng.mesh(eng.plane(8, 1.0), decalM(labels, LBL[f.key]), board).pos(f.x + 4, HI / 2 - HEAD / 2 - 0.12, -0.5));
  /* the lit bar that marks the row under the pointer or the keyboard focus */
  const ptrGeo = eng.rbox(0.16, CH * 0.82, 0.12, 0.05), ptrs = [];
  for (let r = 0; r < ROWS; r++) ptrs.push(eng.mesh(ptrGeo, { color: '#2a2113', rough: 0.3, emis: 0, cast: false }, board).pos(-WI / 2 + 0.44, rowY(r), 0.05));
  let hot = -1;
  S.hover = (r) => {
    if (r === hot) return;
    if (hot >= 0) ptrs[hot].inst.set('color', '#2a2113').set('emis', 0);
    hot = r;
    if (hot >= 0) ptrs[hot].inst.set('color', '#ffab1a').set('emis', 4.5);
  };

  /* -------------------------------------------------------------- flaps */
  function Flap(parent, geo, tex, x, y, h, n) {
    const m = { tex, blend: 'cut', double: true, rough: 0.66, color: '#ffffff', layer: 0, cast: false };
    this.top = eng.mesh(geo, Object.assign({}, m, { uv: [0, 0.5, 1, 0.5] }), parent).pos(x, y, 0);
    this.bot = eng.mesh(geo, Object.assign({}, m, { uv: [0, 0, 1, 0.5] }), parent).pos(x, y - h / 2, 0);
    this.flap = eng.mesh(geo, Object.assign({}, m, { uv: [0, 0.5, 1, 0.5], back: 0 }), parent).pos(x, y, 0.04).hide(true);
    this.cur = 0; this.next = 0; this.q = []; this.t = -1; this.delay = 0; this.n = n; this.dur = 0.07;
    flaps.push(this);
  }
  Flap.prototype.go = function (target, delay, maxSteps) {
    if (S.calm) {   /* reduced motion: the card simply shows the new face */
      this.q.length = 0; this.t = -1; this.cur = target;
      this.top.inst.set('layer', target); this.bot.inst.set('layer', target); this.flap.rot(0, 0, 0).hide(true);
      return;
    }
    const last = this.q.length ? this.q[this.q.length - 1] : (this.t >= 0 ? this.next : this.cur);
    if (target === last) return;
    const n = this.n, cap = maxSteps || 9;
    if (target < n && last < n) {
      const steps = Math.min((target - last + n) % n, cap);
      for (let s = steps - 1; s >= 0; s--) this.q.push((target - s + n * 4) % n);
    } else {
      for (let s = Math.min(cap, 4) - 1; s > 0; s--) this.q.push(1 + (target * 7 + s * 5) % (n - 1));
      this.q.push(target);
    }
    if (this.t < 0 && this.delay <= 0) this.delay = delay || 0;
  };
  Flap.prototype.tick = function (dt) {
    if (this.t < 0) {
      if (!this.q.length) return;
      if (this.delay > 0) { this.delay -= dt; return; }
      this.next = this.q.shift(); this.t = 0;
      this.top.inst.set('layer', this.next); this.flap.inst.set('layer', this.cur).set('back', this.next); this.flap.hide(false);
    }
    this.t += dt / this.dur;
    if (this.t >= 1) {
      this.bot.inst.set('layer', this.next); this.cur = this.next; this.t = -1; this.flap.rot(0, 0, 0).hide(true);
      return;
    }
    this.flap.rot(Math.PI * Math.pow(this.t, 1.7), 0, 0);
  };
  const gGeo = eng.plane(CW, CH / 2, 1, true), tGeo = eng.plane(4.3, CH / 2, 1, true);
  const rowCells = [];
  for (let r = 0; r < ROWS; r++) {
    const row = {};
    for (const f of fields) {
      if (f.tile) row[f.key] = [new Flap(board, tGeo, tiles, f.x + f.w / 2, rowY(r), CH, TILES.length)];
      else { row[f.key] = []; for (let i = 0; i < f.n; i++) row[f.key].push(new Flap(board, gGeo, glyphs, f.x + CW / 2 + i * PX, rowY(r), CH, BASE)); }
    }
    rowCells.push(row);
  }
  function setCells(cells, text, t0, maxSteps, stagger) {
    const chars = Array.from(String(text == null ? '' : text).toUpperCase());
    for (let i = 0; i < cells.length; i++) cells[i].go(glyphOf(chars[i] || ' '), (t0 || 0) + i * (stagger == null ? 0.016 : stagger), maxSteps || 10);
  }
  /* d: { no, project, label, agent, host, status, time } or null for an empty row */
  S.setRow = (r, d, t0) => {
    const row = rowCells[r]; let col = 0;
    for (const f of fields) {
      if (f.tile) { row[f.key][0].go(d ? tileOf(d.status) : 0, t0 + col * 0.016, 7); col += 4; continue; }
      setCells(row[f.key], d ? d[f.key] : '', t0 + col * 0.016, 10); col += f.n;
    }
  };
  S.setTime = (r, text) => setCells(rowCells[r].time, text, 0, 1, 0);

  /* header: logo, counters, clock */
  const K = 1.25, sGeo = eng.plane(CW * K, CH * K / 2, 1, true);
  const head = eng.group(board).pos(0, 0, 1.84);
  function statBlock(x, y, key, n) {
    const cells = [];
    eng.mesh(eng.rbox(n * PX * K + 0.5, CH * K + 0.5, 0.5, 0.1), M_DARK, head).pos(x + (n - 1) * PX * K / 2, y, -0.32);
    for (let i = 0; i < n; i++) cells.push(new Flap(head, sGeo, glyphs, x + i * PX * K, y, CH * K, BASE));
    eng.mesh(eng.plane(7.2, 0.9), decalM(labels, LBL[key]), head).pos(x + 2.98, y - CH * K / 2 - 0.9, 0);
    return cells;
  }
  let cRun, cQ, cOk, cBad, cClock;
  const noteAt = (x, y) => eng.mesh(eng.plane(7.2, 0.9), decalM(labels, LBL.note), head).pos(x + 7 * PX * K + 0.63 - 3.6, y - CH * K / 2 - 0.9, 0.01);
  if (L.wide) {
    const y = HI / 2 + TOP / 2 + 0.45, cx = fullW / 2 - 12.2;
    eng.mesh(eng.plane(15.2, 3.8), decalM(plates, 0), board).pos(-fullW / 2 + 9.4, HI / 2 + TOP / 2 - 0.05, ZF);
    cRun = statBlock(-13.0, y, 's_run', 3); cQ = statBlock(-5.6, y, 's_q', 3); cOk = statBlock(1.8, y, 's_ok', 3); cBad = statBlock(9.2, y, 's_bad', 3);
    cClock = statBlock(cx, y, 's_clock', 8); noteAt(cx, y);
  } else {
    const ya = HI / 2 + 7.1, yb = HI / 2 + 2.9, cx = fullW / 2 - 11.05, x0 = -WI / 2 + 1.0;
    eng.mesh(eng.plane(12.16, 3.04), decalM(plates, 0), board).pos(-fullW / 2 + 7.5, HI / 2 + 6.6, ZF);
    cRun = statBlock(x0, yb, 's_run', 3); cQ = statBlock(x0 + 9.4, yb, 's_q', 3); cOk = statBlock(x0 + 18.8, yb, 's_ok', 3); cBad = statBlock(x0 + 28.2, yb, 's_bad', 3);
    cClock = statBlock(cx, ya, 's_clock', 8); noteAt(cx, ya);
  }
  const n3 = (n) => p2(Math.min(n, 999)).padStart(3);
  S.setStats = (st, t0) => {
    setCells(cRun, n3(st.running), t0, 10, 0.02); setCells(cQ, n3(st.queued), t0 + 0.1, 10, 0.02);
    setCells(cOk, n3(st.ok), t0 + 0.2, 10, 0.02); setCells(cBad, n3(st.bad), t0 + 0.3, 10, 0.02);
  };
  S.setClock = (text, single) => setCells(cClock, text, 0, single ? 1 : 10, single ? 0 : 0.02);
  let noteKey = '';
  S.setNote = (text, warn) => { const k = text + (warn ? '!' : ''); if (k !== noteKey) { noteKey = k; drawNote(text, warn); } };
  let logoKey = '';
  S.setVersion = (v) => { if (v !== logoKey) { logoKey = v; drawLogo(v); } };

  /* host plates along the bottom bar */
  const lensGeo = eng.sphere(0.34, 24), bezelGeo = eng.cyl(0.46, 0.16, 0.06, 28), lensS = eng.sphere(0.24, 20), bezelS = eng.cyl(0.33, 0.14, 0.05, 24);
  const lamps = [];
  function lamp(parent, x, y, small) {
    eng.mesh(small ? bezelS : bezelGeo, { color: '#2c2d31', metal: 1, rough: 0.3 }, parent).pos(x, y, 0).rot(Math.PI / 2, 0, 0);
    const l = { node: eng.mesh(small ? lensS : lensGeo, { color: '#4a3210', rough: 0.12, emis: 0, cast: false }, parent).pos(x, y, 0.13).scl(1, 1, 0.5), on: false, key: '' };
    lamps.push(l); return l;
  }
  function setLamp(l, on, color) {
    const k = (on ? '1' : '0') + color;
    if (k === l.key) return;
    l.key = k; l.on = on; l.node.inst.set('color', on ? color : '#4a3210').set('emis', on ? 5.2 : 0);
  }
  const hostUI = [];
  for (let i = 0; i < L.shown; i++) {
    const row = Math.floor(i / L.perRow), inRow = Math.min(L.perRow, L.shown - row * L.perRow), col = i - row * L.perRow;
    const g = eng.group(board).pos((col - (inRow - 1) / 2) * L.PW, -HI / 2 - 0.55 - L.plateH * (row + 0.5), ZF).scl(L.ps);
    const overflow = hosts.length > L.cap && i === L.shown - 1, h = overflow ? null : hosts[i];
    eng.mesh(eng.rbox(PLATE_W - 0.8, 3.8, 0.3, 0.16), { color: '#0e0f10', metal: 1, rough: 0.55 }, g).pos(0, 0, -0.1);
    eng.mesh(eng.plane(16, 4), decalM(plates, 1 + i), g).pos(-PLATE_W / 2 + 8.2, 0, 0.07);
    const ui = { overflow, key: '', online: null, heavy: [], light: [] };
    if (h) {
      const lx = -PLATE_W / 2 + 10.1;
      ui.online = lamp(g, -PLATE_W / 2 + 1.0, 0.82, true);
      for (let s = 0; s < Math.min(h.heavy[1], 5); s++) ui.heavy.push(lamp(g, lx + 4.3 + s * 1.15, 1.0, false));
      for (let s = 0; s < Math.min(h.light[1], 7); s++) ui.light.push(lamp(g, lx + 4.2 + s * 0.86, -0.78, true));
    }
    hostUI.push(ui);
  }
  S.setHosts = (list) => {
    hostUI.forEach((ui, i) => {
      const h = ui.overflow ? null : list[i], more = ui.overflow ? list.length - (L.shown - 1) : 0;
      const k = h ? JSON.stringify(h) : 'more' + more;
      if (k !== ui.key) { ui.key = k; drawPlate(i, h, more); }
      if (!h) return;
      setLamp(ui.online, true, !h.online ? '#ff5a4a' : (h.draining || h.diskLow) ? '#ffab1a' : '#35e08a');
      ui.heavy.forEach((l, s) => setLamp(l, s < h.heavy[0], '#ffab1a'));
      ui.light.forEach((l, s) => setLamp(l, s < h.light[0], '#ffab1a'));
    });
  };

  /* --------------------------------------- foreground: the ticket console */
  const TILT = 0.7, TKW = 3.6, TKH = 5.625, TX = -2.2, SY = -2.9, BX = 3.0, BY = -1.9, RX = 3.0, RY = 1.55, RZ = 0.22;
  const MARK_Y = SY + (1 - 358 / 600) * TKH, HOVER = 2.5, CONTACT = 0.3;
  const con = eng.group();
  const M_HEAD = { color: '#1a1b1e', metal: 1, rough: 0.4, grain: 0.05 };
  eng.mesh(eng.rbox(8.4, 18, 4.6, 0.7), M_HEAD, con).pos(0, -11.2, -1.6);
  const deck = eng.group(con).rot(-TILT, 0, 0);
  eng.mesh(eng.rbox(11.6, 7.8, 2.6, 0.55), M_HEAD, deck).pos(0, 0, -1.3);
  eng.mesh(eng.rbox(10.6, 6.9, 0.2, 0.25), { color: '#2b2c30', metal: 1, rough: 0.34, grain: 0.04 }, deck).pos(0, 0, 0.06);
  eng.mesh(eng.rbox(TKW + 0.7, 0.2, 0.1, 0.03), { color: '#040404', rough: 0.9, cast: false }, deck).pos(TX, SY, 0.14);
  const tk = eng.mesh(eng.plane(TKW, TKH, 24, true), { tex: tickets, layer: 0, blend: 'cut', double: true, color: '#d6d1c6', rough: 0.9, bend: 0.03 }, deck)
    .pos(TX, SY, 0.2).hide(true);
  eng.mesh(eng.cyl(1.12, 0.2, 0.08, 36), { color: '#77797e', metal: 1, rough: 0.3 }, deck).pos(BX, BY, 0.16).rot(Math.PI / 2, 0, 0);
  const btn = eng.mesh(eng.cyl(0.86, 0.5, 0.22, 36), { color: '#f2641a', rough: 0.28, emis: 0.3 }, deck).pos(BX, BY, 0.18).rot(Math.PI / 2, 0, 0);
  eng.mesh(eng.plane(3.2, 0.4), decalM(labels, LBL.c_take), deck).pos(BX + 0.55, BY - 1.42, 0.17);
  eng.mesh(eng.plane(3.2, 0.4), decalM(labels, LBL.c_stamp), deck).pos(RX + 0.55, RY + 1.28, 0.17);
  eng.mesh(eng.rbox(3.4, 1.85, 0.1, 0.04), { color: '#0c0c0d', rough: 0.9 }, deck).pos(RX, RY, 0.17);
  const stp = eng.group(deck).pos(RX, RY, RZ);
  const die = eng.mesh(eng.rbox(2.8, 1.25, 0.3, 0.08), { color: '#3a3b3f', rough: 0.7 }, stp).pos(0, 0, 0.15);
  eng.mesh(eng.rbox(3.0, 1.45, 0.7, 0.22), { color: '#7a4a2a', rough: 0.45, grain: 0.2 }, stp).pos(0, 0, 0.62);
  eng.mesh(eng.lathe([[0, 0], [0.9, 0], [0.62, 0.5], [0.5, 2.0], [0.8, 3.0], [1.25, 3.8], [1.35, 4.5], [1.0, 5.2], [0, 5.4]], 32),
    { color: '#8a552f', rough: 0.4, grain: 0.18 }, stp).pos(0, 0, 0.9).rot(Math.PI / 2, 0, 0).scl(0.6);

  /* one moment at a time: a new number prints, or a finished one gets its stamp */
  let mo = null, gap = 0, shake = 0, focusMix = 0;
  const END = 3.3, OUT = 0.42;
  S.busy = () => !!mo || gap > 0;
  S.play = (m) => {
    const angle = -0.16 + (tearSeed(m.ticket.no) % 7) * 0.03;
    tickets.draw(0, (ctx, w, h) => drawTicket(ctx, w, h, Object.assign({}, m.ticket, { stamp: '' })));
    if (m.kind === 'stamp') {
      tickets.draw(1, (ctx, w, h) => drawTicket(ctx, w, h, Object.assign({ angle }, m.ticket)));
      die.inst.set('color', (ST[m.ticket.stamp] || ST.error).ink);
    }
    mo = { kind: m.kind, t: 0, angle, hit: false };
    tk.inst.set('layer', S.calm && m.kind === 'stamp' ? 1 : 0);
  };
  function moment(dt) {
    if (gap > 0) gap -= dt;
    shake *= Math.exp(-dt * 9);
    const pulse = S.calm ? 0 : 0.1 * Math.sin(S.time * PULSE);
    if (!mo) { btn.pos(BX, BY, 0.18); btn.inst.set('emis', 0.3 + pulse); return; }
    mo.t += dt;
    const t = mo.t, take = mo.kind === 'take';
    /* paper feeds up out of the slot, top edge first */
    const e = S.calm ? 1 : Math.max(0.02, easeOut(clamp((t - (take ? 0.12 : 0)) / (take ? 0.95 : 0.45), 0, 1)));
    tk.hide(false).scl(1, e, 1); tk.inst.set('uv', [0, 1 - e, 1, e]);
    const x = S.calm ? 0 : clamp((t - END) / OUT, 0, 1);
    tk.pos(TX, SY - 7.6 * x * x, 0.2 + 0.9 * x);
    btn.pos(BX, BY, 0.18 - (take && t < 0.16 && !S.calm ? 0.14 : 0));
    btn.inst.set('emis', take && t < 1.1 ? 1.7 : 0.3 + pulse);
    if (!take && !S.calm) {
      const T0 = 0.5, T1 = 0.64, T2 = 0.78, T3 = 1.15, T4 = 1.75;
      let px = RX, py = RY, pz = RZ, rz = 0;
      if (t < T0) { const a = smooth(t / T0); px = lerp(RX, TX, a); py = lerp(RY, MARK_Y, a); pz = lerp(RZ, HOVER, easeOut(clamp(t / 0.32, 0, 1))); rz = -mo.angle * a; }
      else if (t < T1) { const a = (t - T0) / (T1 - T0); px = TX; py = MARK_Y; pz = lerp(HOVER, CONTACT, a * a); rz = -mo.angle; }
      else if (t < T2) { px = TX; py = MARK_Y; pz = CONTACT; rz = -mo.angle; }
      else if (t < T3) { px = TX; py = MARK_Y; pz = lerp(CONTACT, HOVER, easeOut((t - T2) / (T3 - T2))); rz = -mo.angle; }
      else if (t < T4) { const a = smooth((t - T3) / (T4 - T3)); px = lerp(TX, RX, a); py = lerp(MARK_Y, RY, a); pz = lerp(HOVER, RZ, a * a); rz = -mo.angle * (1 - a); }
      stp.pos(px, py, pz).rot(0, 0, rz);
      if (!mo.hit && t >= T1) { mo.hit = true; tk.inst.set('layer', 1); shake = 1; }
    }
    if (t > END + (S.calm ? 0 : OUT)) { tk.hide(true); stp.pos(RX, RY, RZ).rot(0, 0, 0); mo = null; gap = 0.35; }
  }

  /* ------------------------------------------------------------- camera */
  let dist = 100, eye0 = [0, 0, 100], tgt = [0, 0, 0], conP = [0, 0, 50], aspNow = 0;
  function fit() {
    const asp = eng.w / Math.max(eng.h, 1);
    if (asp === aspNow) return;
    aspNow = asp;
    dist = Math.max((fullH + 7 + L.ROOM) / 2 / TH, (fullW + 9) / 2 / (TH * asp));
    const c = cy - (L.wide ? 3 : 5);
    eye0 = [-dist * (L.wide ? 0.16 : 0.07), c - dist * 0.13, dist * 0.98]; tgt = [L.wide ? 0.6 : 0.2, c - 0.6, 0];
    /* the console sits in the lower right of the frame, a little over half way to the board */
    const b = basis(eye0, tgt), d = dist * 0.55, hh = d * TH, hw = hh * asp, s = Math.min(hh / 11.8, hw / 9.5) * (L.wide ? 0.92 : 0.62);
    const ox = hw - 6.4 * s, oy = -hh + 3.1 * s;
    conP = [0, 1, 2].map((i) => eye0[i] + b.f[i] * d + b.r[i] * ox + b.u[i] * oy);
    con.pos(conP[0], conP[1], conP[2]).rot(0, Math.atan2(eye0[0] - conP[0], eye0[2] - conP[2]) + 0.22, 0).scl(s);
    conLight.pos = [conP[0] - 5 * s, conP[1] + 9 * s, conP[2] + 9 * s]; conLight.radius = 30 * s;
  }
  S.tick = (dt) => {
    S.time += dt;
    for (let i = 0; i < flaps.length; i++) flaps[i].tick(dt);
    if (!S.calm) for (const l of lamps) if (l.on) l.node.inst.set('emis', 5.0 + Math.sin(S.time * PULSE + l.node.p[0]) * 0.5);
    moment(dt);
    focusMix += ((mo && !S.calm ? 1 : 0) - focusMix) * (1 - Math.exp(-dt * (mo ? 5 : 2.5)));
  };
  S.view = (dt, frozen) => {
    eng.resize(); fit();
    const m = S.mouse, calm = S.calm || frozen;
    m.sx += (m.x - m.sx) * 0.05; m.sy += (m.y - m.sy) * 0.05;
    const zoom = calm ? 1 : 1 + 0.1 * (1 - easeOut(clamp(S.time / 2.4, 0, 1)));
    const drift = calm ? 0 : Math.sin(S.time * (DEMO ? Math.PI * 2 / DEMO_LOOP : 0.17)) * 1.6, k = calm ? 0 : shake;
    eng.cam.fov = FOV; eng.cam.near = 4; eng.cam.far = 700;
    eng.cam.eye = [
      tgt[0] + (eye0[0] - tgt[0]) * zoom + drift + (calm ? 0 : m.sx * 10) + Math.sin(S.time * 67) * 0.1 * k,
      tgt[1] + (eye0[1] - tgt[1]) * zoom - (calm ? 0 : m.sy * 3) + Math.cos(S.time * 53) * 0.14 * k,
      tgt[2] + (eye0[2] - tgt[2]) * zoom];
    eng.cam.target = tgt;
    const dof = eng.post.dof, e = eng.cam.eye;
    dof.on = qual.dof && !S.calm;
    dof.focus = lerp(Math.hypot(e[0] - tgt[0], e[1] - tgt[1], e[2]), Math.hypot(e[0] - conP[0], e[1] - conP[1], e[2] - conP[2]), smooth(focusMix));
    dof.aperture = lerp(5, 3.4, focusMix);
  };
  /* pointer → board row (or -1) */
  S.pick = (px, py) => {
    const rc = canvas.getBoundingClientRect(), nx = (px - rc.left) / rc.width * 2 - 1, ny = 1 - (py - rc.top) / rc.height * 2;
    const e = eng.cam.eye, b = basis(e, eng.cam.target), asp = rc.width / Math.max(rc.height, 1);
    const d = [0, 1, 2].map((i) => b.f[i] + b.r[i] * nx * TH * asp + b.u[i] * ny * TH);
    if (d[2] > -1e-6) return -1;
    const k = -e[2] / d[2], x = e[0] + d[0] * k, y = e[1] + d[1] * k;
    if (Math.abs(x) > WI / 2) return -1;
    const r = Math.floor((rowY(0) + PY / 2 - y) / PY);
    return r >= 0 && r < ROWS ? r : -1;
  };
  /* board row → CSS box for the keyboard focus outline; the board sits at an angle, so the box is sheared along the row */
  S.rowRect = (r) => {
    const m = eng.vp, rc = canvas.getBoundingClientRect(), ya = rowY(r) + PY / 2 - 0.1, yb = rowY(r) - PY / 2 + 0.1;
    const at = (x, y) => {
      const w = m[3] * x + m[7] * y + m[15];
      return [((m[0] * x + m[4] * y + m[12]) / w * 0.5 + 0.5) * rc.width, (0.5 - (m[1] * x + m[5] * y + m[13]) / w * 0.5) * rc.height];
    };
    const tl = at(-WI / 2, ya), tr = at(WI / 2, ya), bl = at(-WI / 2, yb), br = at(WI / 2, yb);
    const x = Math.min(tl[0], bl[0]), w = Math.max(tr[0], br[0]) - x;
    return { x: rc.left + x, y: rc.top + tl[1], w, h: (bl[1] - tl[1] + br[1] - tr[1]) / 2, skew: Math.atan2(tr[1] - tl[1], Math.max(w, 1)) };
  };
  S.dispose = () => { S.disposed = true; eng.stop(); };
  eng.resize(); fit();
  S.setHosts(hosts);
  return S;
}

/* -------------------------------------------------------------- demo data */
const DEMO_BASE = new Date(2026, 10, 25, 13, 49, 25).getTime() / 1000;
function demoState(t) {
  const B = DEMO_BASE, step = t < 3 ? 0 : t < 8.5 ? 1 : t < 15 ? 2 : 3;
  const tag = (ts) => { const d = new Date(ts * 1000); return d.getFullYear() + p2(d.getMonth() + 1) + p2(d.getDate()) + p2(d.getHours()) + p2(d.getMinutes()) + p2(d.getSeconds()); };
  const mk = (hex, at, project, label, host, agent, more) => Object.assign({ id: 'job-' + tag(B + at) + '-' + hex, project, label, host,
    slot: 'heavy', submitter: 'dev', agent, status: 'queued', exit_code: null, created: B + at, started: null, finished: null,
    cmd: ['python', 'bin/ci-local'], sha: '' }, more || {});
  const run = (at) => ({ status: 'running', started: B + at });
  const fin = (status, code, from, to) => ({ status, exit_code: code, started: B + from, finished: B + to });
  const r1 = mk('70dd97', -402, 'webapp', 'unit', 'runner-a', 'claude-code', step >= 3 ? fin('failed', 1, -360, 15) : run(-360));
  const r2 = mk('e5feba', -282, 'api', 'full gate', 'runner-a', 'codex', step >= 2 ? fin('succeeded', 0, -240, 8.5) : run(-240));
  const r3 = mk('8e6f03', -565, 'webapp', 'e2e', 'cloudrun', 'claude-code', run(-540));
  const q1 = mk('0353ce', -168, 'docs-site', 'lint+types', 'runner-a', 'codex', step >= 2 ? run(8.5) : null);
  const q2 = mk('51bedd', -108, 'webapp', '', 'runner-a', 'claude-code', step >= 3 ? run(15) : null);
  const q3 = mk('d860ea', -48, 'api', 'unit', 'runner-a', 'codex');
  const q4 = mk('ae3550', -12, 'webapp', 'e2e', 'runner-a', 'claude-code');
  const n1 = mk('c41a7e', 3, 'billing', 'full gate', 'runner-a', 'claude-code');
  const old = [
    mk('d6cb4d', -1560, 'api', '', 'cloudrun', 'claude-code', fin('succeeded', 0, -1500, -1020)),
    mk('0d961f', -1300, 'api', '', 'runner-a', 'codex', fin('cancelled', -15, -1200, -1080)),
    mk('347a3f', -2000, 'api', '', 'runner-a', '', fin('failed', 1, -1900, -1540)),
    mk('65ce0c', -2700, 'webapp', 'full gate', 'runner-a', 'claude-code', fin('succeeded', 0, -2600, -1880)),
    mk('771f54', -3300, 'docs-site', '', 'runner-a', 'claude-code', fin('succeeded', 0, -3200, -2960)),
    mk('2ff8d2', -4800, 'docs-site', '', 'cloudrun', 'claude-code', fin('timeout', 124, -4700, -3500)),
  ];
  for (let i = 0; i < 11; i++) old.push(mk((0xa1b2c3 + i * 0x1f3d7).toString(16).slice(-6), -6000 - i * 700, ['webapp', 'api', 'docs-site'][i % 3], '', 'runner-a', 'codex', fin('succeeded', 0, -5900 - i * 700, -5500 - i * 700)));
  const all = [r1, r2, r3, q1, q2, q3, q4].concat(step >= 1 ? [n1] : [], old);
  const running = all.filter((j) => j.status === 'running'), queued = all.filter((j) => j.status === 'queued');
  const waits = [[16, 20, 32, 47, 52], [16, 20, 32, 47, 52], [4, 16, 31, 36], [9, 24, 29]][step];
  queued.forEach((j, i) => { j.queue = { ahead: i, wait_seconds: waits[i] * 60 + 28, runtime_seconds: [240, 690, 900, 690, 1200][i % 5] }; });
  const used = (name) => running.filter((j) => j.host === name).length;
  return { server_time: B + t, version: '0.3.0', running, queued, jobs: all, hosts: [
    { name: 'runner-a', os: 'linux', online: true, slots: { heavy: 2, light: 1 }, used: { heavy: used('runner-a') }, queue: queued.length,
      system: { mem_free_gb: 26, mem_total_gb: 64, load1: 3.4 } },
    { name: 'runner-b', os: 'windows', online: true, slots: { heavy: 1, light: 2 }, used: {}, queue: 0, system: { mem_free_gb: 11, mem_total_gb: 32, load1: 1.2 } },
    { name: 'cloudrun', os: 'linux', online: true, on_demand: true, slots: { heavy: 2, light: 4 }, used: { heavy: used('cloudrun') }, queue: 0,
      system: { mem_free_gb: 4, mem_total_gb: 16, load1: 1.8 } },
  ] };
}

/* -------------------------------------------------------------------- app */
const QUAL = [
  { samples: 4, shadow: 4096, scale: 1, dof: true },
  { samples: 4, shadow: 2048, scale: 1, dof: false },
  { samples: 2, shadow: 2048, scale: 0.7, dof: false },
];
const pinned = Q.has('q');
let level = clamp(parseInt(Q.get('q'), 10) || 0, 0, QUAL.length - 1);
let scene = null, model = null, lastState = null, known = null, lastSeen = 0, page = 0, pageT = 0, lastSec = -1;
let offset = 0, okAt = 0, failAt = 0, authNeeded = false, hoverRow = -1, focusId = '', cardId = '', dead = false, frozen = false;
let calm = ls.get('calltable_hall_calm'), classic = '/';
const mq = window.matchMedia ? matchMedia('(prefers-reduced-motion: reduce)') : null;
const isCalm = () => (calm === '1' || calm === '0' ? calm === '1' : !!(mq && mq.matches));
const moments = [], demo = { t: 0, step: -1 };
const perf = { n: 0, sum: 0, wait: 3, lost: 0 };
const nowHub = () => (DEMO ? DEMO_BASE + demo.t : Date.now() / 1000 + offset);
const token = () => BOOT.token || ls.get('calltable_token') || '';

function timeText(row) { return row.time.since != null ? dur5(nowHub() - row.time.since) : row.time.text; }
function cells(row) { return { no: row.no, project: row.project, label: row.label, agent: row.agent, host: row.host, status: row.status, time: timeText(row) }; }
function paint(t0) {
  if (!scene || !model) return;
  const rows = scene.rows;
  page = clamp(page, 0, model.pages - 1);
  for (let r = 0; r < rows; r++) { const d = model.all[page * rows + r]; scene.setRow(r, d ? cells(d) : null, (t0 || 0) + r * 0.09); }
  scene.setStats(model.stats, t0 || 0);
  scene.setHosts(model.hosts);
  scene.setVersion(model.version);
  note();
}
function note() {
  if (!scene) return;
  const stale = !DEMO && failAt > okAt && okAt > 0;
  if (stale) scene.setNote('连接中断 ' + dur5(Date.now() / 1000 - okAt), true);
  else if (model && model.pages > 1) scene.setNote('第 ' + (page + 1) + '/' + model.pages + ' 页', false);
  else scene.setNote('', false);
}
function ticketOf(j, kind) {
  const q = j.queue || {}, t = { no: no6(j.id), id: j.id, project: j.project || '', label: j.label || '', stamp: '' };
  if (kind === 'stamp') { t.stamp = ST[j.status] ? j.status : 'error'; t.line1 = j.started && j.finished ? '用时 ' + dur5(j.finished - j.started).trim() : '未开始'; t.line2 = j.host || ''; }
  else if (j.status === 'running') { t.line1 = '已叫号'; t.line2 = '窗口 ' + (j.host || ''); }
  else { t.line1 = '前面 ' + (q.ahead || 0) + ' 个'; t.line2 = q.wait_seconds != null ? '预计 ≈ ' + Math.max(1, Math.round(q.wait_seconds / 60)) + ' 分钟' : '预计等待未知'; }
  return t;
}
function pushMoment(kind, j) {
  moments.push({ kind, ticket: ticketOf(j, kind) });
  while (moments.length > 4) { const i = moments.findIndex((m) => m.kind === 'take'); moments.splice(i < 0 ? 0 : i, 1); }
}
function detect(m, baseline) {
  const next = new Map();
  for (const j of m.byId.values()) {
    next.set(j.id, j.status);
    if (baseline || !known) continue;
    const was = known.get(j.id);
    if (was === undefined) {
      if (!isDone(j.status)) { if ((j.created || 0) > lastSeen - 10) pushMoment('take', j); }
      else if ((j.finished || 0) > lastSeen) pushMoment('stamp', j);
    }
    else if (isDone(j.status) && !isDone(was)) pushMoment('stamp', j);
  }
  known = next; lastSeen = m.now;
}
function onState(state, baseline) {
  lastState = state;
  const m = derive(state);
  detect(m, baseline);
  if (baseline) moments.length = 0;
  const first = !model;
  model = m;
  if (!scene || scene.sig !== hostSig(m.hosts.slice(0, scene.L.cap)) || scene.L.key !== layoutFor(innerWidth, innerHeight, m.hosts.length).key) rebuild();
  if (!scene) { paginate(model, 10); mirror(); return; }
  paginate(model, scene.rows);
  if (focusId) { const i = model.all.findIndex((r) => r.id === focusId); if (i >= 0) page = Math.floor(i / scene.rows); }
  paint(first ? 0.35 : 0);
  mirror();
  if (cardId) renderCard();
}

/* ---- hub connection ---- */
function status() {
  const el = $('status'), txt = $('status-text');
  let kind = 'ok', text;
  if (DEMO) text = '演示数据，未连接 hub';
  else if (authNeeded) { kind = 'warn'; text = '需要访问令牌'; }
  else if (failAt > okAt) { kind = 'bad'; text = okAt ? '连接中断，显示的是 ' + human(Date.now() / 1000 - okAt) + '前的数据' : '连接不上 hub'; }
  else if (!okAt) { kind = 'wait'; text = '正在连接 hub…'; }
  else text = '已连接' + (model && model.version ? ' · hub v' + model.version : '');
  el.dataset.kind = kind; $('token-open').hidden = !authNeeded;
  if (txt.textContent !== text) txt.textContent = text;
}
async function poll() {
  try {
    const res = await fetch('/api/state', { headers: { Authorization: 'Bearer ' + token() }, cache: 'no-store' });
    if (res.status === 401) { authNeeded = true; if (!scene) rebuild(); askToken(); return; }
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const state = await res.json();
    authNeeded = false; okAt = Date.now() / 1000;
    offset = (state.server_time || okAt) - okAt;
    onState(state, false);
  } catch (e) { failAt = Date.now() / 1000; if (!scene) rebuild(); note(); }
  finally { status(); }
}
function askToken() {
  const dlg = $('tokendlg');
  if (!dlg.open) { dlg.showModal(); $('token-input').focus(); }
}

/* ---- the frame loop ---- */
function sim(dt) {
  if (DEMO) {
    demo.t += dt;
    let baseline = false;
    if (demo.t >= DEMO_LOOP) { demo.t -= DEMO_LOOP; demo.step = -1; baseline = true; }
    const step = demo.t < 3 ? 0 : demo.t < 8.5 ? 1 : demo.t < 15 ? 2 : 3;
    if (step !== demo.step) { const first = demo.step < 0; demo.step = step; onState(demoState(demo.t), first || baseline); }
  }
  if (!scene) return;
  const now = nowHub(), sec = Math.floor(now);
  if (sec !== lastSec) {
    const single = lastSec >= 0; lastSec = sec;
    if (scene.time > 0.3 || single) scene.setClock(clockOf(now), single); else lastSec = -1;
    if (model) for (let r = 0; r < scene.rows; r++) { const d = model.all[page * scene.rows + r]; if (d && d.time.since != null) scene.setTime(r, timeText(d)); }
    note();
    if (!DEMO) status();
  }
  if (model && model.pages > 1 && !focusId && hoverRow < 0 && !cardId) {
    pageT += dt;
    if (pageT > 9) { pageT = 0; page = (page + 1) % model.pages; paint(0); }
  } else pageT = 0;
  if (moments.length && !scene.busy()) scene.play(moments.shift());
  scene.tick(dt);
}
function loop(t, dt, raw) {
  if (FREEZE) { if (!frozen) { frozen = true; for (let i = 0; i < FREEZE * 60; i++) sim(1 / 60); } }
  else sim(dt);
  if (!scene) return;
  scene.calm = isCalm();
  scene.view(dt, !!FREEZE);
  focusBox();
  /* slow machine: drop depth of field first, then resolution */
  if (!pinned && !FREEZE && raw < 0.25) {
    if (perf.wait > 0) perf.wait -= raw;
    else { perf.sum += raw; if (++perf.n >= 120) { const avg = perf.sum / perf.n; perf.n = 0; perf.sum = 0; if (avg > 0.03 && level < QUAL.length - 1) { level++; setTimeout(rebuild, 0); } } }
  }
}
function fallback(err) {
  dead = true;
  if (scene) { scene.dispose(); scene = null; }
  document.body.classList.add('flat');
  $('flat-note').hidden = false;
  if (err && window.console) console.warn('calltable hall: 3D view unavailable:', err);
}
function rebuild() {
  if (dead) return;
  if (scene) { scene.dispose(); scene = null; }
  const hosts = model ? model.hosts : [];
  const L = layoutFor(innerWidth, innerHeight, hosts.length);
  let s;
  try { s = makeScene($('stage'), L, hosts, QUAL[level]); } catch (e) { fallback(e); return; }
  scene = s; perf.n = 0; perf.sum = 0; perf.wait = 3; lastSec = -1; hoverRow = -1;
  s.calm = isCalm();
  s.eng.onerror = fallback;
  const c = s.canvas;
  c.addEventListener('webglcontextlost', (e) => {
    e.preventDefault();
    if (s.disposed) return;
    const now = Date.now();
    if (now - perf.lost < 15000) { fallback(new Error('WebGL context lost twice')); return; }
    perf.lost = now; setTimeout(rebuild, 600);
  });
  c.addEventListener('pointermove', (e) => { hoverRow = rowAt(e); s.hover(focusRow() >= 0 ? focusRow() : hoverRow); c.style.cursor = hoverRow >= 0 ? 'pointer' : ''; });
  c.addEventListener('pointerleave', () => { hoverRow = -1; s.hover(focusRow()); c.style.cursor = ''; });
  c.addEventListener('click', (e) => { const r = rowAt(e); if (r >= 0) openCard(model.all[page * s.rows + r].id); });
  if (model) { paginate(model, s.rows); paint(0.35); mirror(); }
  s.eng.run(loop);
}
function rowAt(e) {
  if (!scene || !model) return -1;
  const r = scene.pick(e.clientX, e.clientY);
  return r >= 0 && model.all[page * scene.rows + r] ? r : -1;
}
function focusRow() {
  if (!focusId || !scene || !model) return -1;
  const i = model.all.findIndex((r) => r.id === focusId);
  return i >= 0 && Math.floor(i / scene.rows) === page ? i % scene.rows : -1;
}
function focusBox() {
  const box = $('focusbox'), r = focusRow();
  if (r < 0 || !scene) { box.hidden = true; return; }
  const q = scene.rowRect(r);
  box.hidden = false;
  box.style.transform = 'translate(' + Math.round(q.x - 3) + 'px,' + Math.round(q.y - 2) + 'px) skewY(' + q.skew.toFixed(4) + 'rad)';
  box.style.width = Math.round(q.w + 6) + 'px'; box.style.height = Math.round(q.h + 4) + 'px';
}

/* ---- the text twin: what screen readers and keyboards use, and the page itself when WebGL2 is missing ---- */
function el(tag, text, cls) { const e = document.createElement(tag); if (text != null) e.textContent = text; if (cls) e.className = cls; return e; }
let mirrorKey = '';
function mirror() {
  if (!model) return;
  const st = model.stats, rows = model.all || [];
  const sum = '运行中 ' + st.running + '，排队 ' + st.queued + '，今日成功 ' + st.ok + '，今日异常 ' + st.bad + '；在线窗口 ' + st.online + '/' + st.hosts
    + (model.hiddenLive ? '；另有 ' + model.hiddenLive + ' 个排队任务未列出' : '');
  if ($('live').textContent !== sum) $('live').textContent = sum;
  const key = rows.map((r) => r.id + r.status + r.time.text).join('|') + '#' + JSON.stringify(model.hosts);
  if (key === mirrorKey) return;
  mirrorKey = key;
  const active = document.activeElement, keep = active && active.dataset ? active.dataset.id : '';
  const body = $('mrows'); body.replaceChildren();
  for (const r of rows) {
    const tr = el('tr'), th = el('th'); th.scope = 'row';
    const b = el('button', r.no, 'mrow'); b.type = 'button'; b.dataset.id = r.id;
    b.setAttribute('aria-label', '号票 ' + r.no + '，' + (ST[r.status] ? ST[r.status].zh : r.status) + '，查看详情');
    th.appendChild(b); tr.appendChild(th);
    for (const v of [r.project, r.label || '—', r.agent || '—', r.host]) tr.appendChild(el('td', v));
    const chip = el('td'); chip.appendChild(el('span', ST[r.status] ? ST[r.status].zh : r.status, 'chip st-' + r.status)); tr.appendChild(chip);
    tr.appendChild(el('td', r.status === 'running' ? '已运行 ' + human(model.now - r.time.since) : r.status === 'queued'
      ? '预计等待 ' + human((r.job.queue || {}).wait_seconds) : (r.job.started && r.job.finished ? human(r.job.finished - r.job.started) : '—')));
    body.appendChild(tr);
  }
  if (!rows.length) { const tr = el('tr'), td = el('td', '队列是空的。用 ct run 提交一条验证任务，它会出现在这里。'); td.colSpan = 7; tr.appendChild(td); body.appendChild(tr); }
  const ul = $('mhosts'); ul.replaceChildren();
  for (const h of model.hosts) {
    ul.appendChild(el('li', h.name + '（' + h.os + '）：' + (h.online ? '在线' : '离线') + (h.draining ? '，排空中' : '') + (h.diskLow ? '，磁盘告急' : '')
      + '，重槽 ' + h.heavy[0] + '/' + h.heavy[1] + '，轻槽 ' + h.light[0] + '/' + h.light[1] + '，排队 ' + h.queue));
  }
  if (!model.hosts.length) ul.appendChild(el('li', '还没有执行器注册到这个 hub。'));
  if (keep) { const b = body.querySelector('button[data-id="' + (window.CSS && CSS.escape ? CSS.escape(keep) : keep) + '"]'); if (b) b.focus(); }
}

/* ---- the detail card ---- */
function renderCard() {
  const j = model && model.byId.get(cardId);
  if (!j) return;   /* fell off the hub's recent list: keep showing what we had */
  const now = model.now, q = j.queue || {}, s = ST[j.status] || { zh: j.status };
  $('card-no').textContent = '#' + no6(j.id);
  const chip = $('card-status'); chip.textContent = s.zh; chip.className = 'chip st-' + j.status;
  $('card-exit').textContent = isDone(j.status) && j.exit_code != null ? '退出码 ' + j.exit_code : '';
  const rows = [['项目', j.project || '—'], ['标签', j.label || '—'], ['窗口', (j.host || '—') + (j.slot ? ' · ' + j.slot : '')],
    ['提交人', [j.submitter, j.agent].filter(Boolean).join(' · ') || '—'], ['取号', when(j.created, now)]];
  if (j.status === 'queued') rows.push(['排队', '前面 ' + (q.ahead || 0) + ' 个，预计等待 ' + human(q.wait_seconds)]);
  if (j.started) rows.push(['开始', when(j.started, now)]);
  if (j.finished) rows.push(['结束', when(j.finished, now)]);
  if (j.started) rows.push(['用时', human((j.finished || now) - j.started)]);
  if (j.cmd && j.cmd.length) rows.push(['命令', j.cmd.join(' ')]);
  const dl = $('card-facts'); dl.replaceChildren();
  for (const r of rows) { dl.appendChild(el('dt', r[0])); dl.appendChild(el('dd', r[1], r[0] === '命令' ? 'mono' : '')); }
  $('card-id').textContent = j.id;
  if ($('card').open) tear();
  const link = $('card-open'); link.hidden = DEMO; link.href = classic + '#/job/' + encodeURIComponent(j.id);
}
function openCard(id) {
  cardId = id; renderCard();
  const dlg = $('card');
  if (!dlg.open) dlg.showModal();
  tear();
}
/* the two notches sit on the dashed tear line, wherever the facts above push it */
function tear() { $('card').querySelector('.tk').style.setProperty('--tear', ($('card-tear').offsetTop + 1) + 'px'); }

/* ---- recording: one clean clip of the canvas, without the page chrome ---- */
let recording = false;
function record() {
  if (recording || !scene || !window.MediaRecorder) return;
  const type = ['video/mp4;codecs=avc1.640028', 'video/mp4', 'video/webm;codecs=vp9', 'video/webm'].find((t) => MediaRecorder.isTypeSupported(t));
  if (!type) { $('rec-text').textContent = '这个浏览器录不了'; return; }
  const secs = DEMO ? DEMO_LOOP : 12, rec = new MediaRecorder(scene.canvas.captureStream(60), { mimeType: type, videoBitsPerSecond: 16e6 }), chunks = [];
  rec.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
  rec.onstop = () => {
    recording = false; $('rec').setAttribute('aria-pressed', 'false'); $('rec-text').textContent = '录一段';
    const a = el('a'); a.href = URL.createObjectURL(new Blob(chunks, { type })); a.download = 'calltable-hall.' + (type.indexOf('mp4') > 0 ? 'mp4' : 'webm');
    document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 4000);
  };
  if (DEMO) { demo.t = 0; demo.step = -1; }
  recording = true; $('rec').setAttribute('aria-pressed', 'true');
  let left = secs; $('rec-text').textContent = '录制中 ' + left + ' 秒';
  const tick = setInterval(() => { left--; if (left > 0 && recording) $('rec-text').textContent = '录制中 ' + left + ' 秒'; else clearInterval(tick); }, 1000);
  rec.start();
  setTimeout(() => { if (rec.state !== 'inactive') rec.stop(); }, secs * 1000 + 250);
}

/* ---- wiring ---- */
function boot() {
  if (Q.get('chrome') === '0') document.body.classList.add('bare');
  if (DEMO) document.body.classList.add('demo');
  classic = '/' + location.search.replace(/[?&](demo|freeze|q|chrome)=[^&]*/g, '').replace(/^&/, '?');
  $('to-classic').href = classic; $('flat-classic').href = classic;
  const calmBtn = $('calm');
  const syncCalm = () => { calmBtn.setAttribute('aria-pressed', String(isCalm())); document.body.classList.toggle('calm', isCalm()); };
  calmBtn.addEventListener('click', () => { calm = isCalm() ? '0' : '1'; ls.set('calltable_hall_calm', calm); syncCalm(); paint(0); });
  if (mq && mq.addEventListener) mq.addEventListener('change', syncCalm);
  syncCalm();
  const fs = $('fs');
  if (!document.documentElement.requestFullscreen) fs.hidden = true;
  fs.addEventListener('click', () => { if (document.fullscreenElement) document.exitFullscreen(); else document.documentElement.requestFullscreen().catch(() => {}); });
  document.addEventListener('fullscreenchange', () => fs.setAttribute('aria-pressed', String(!!document.fullscreenElement)));
  if (!window.MediaRecorder || !HTMLCanvasElement.prototype.captureStream) $('rec').hidden = true;
  $('rec').addEventListener('click', record);

  addEventListener('pointermove', (e) => { if (scene) { scene.mouse.x = e.clientX / innerWidth - 0.5; scene.mouse.y = e.clientY / innerHeight - 0.5; } });
  let rz = 0;
  addEventListener('resize', () => { clearTimeout(rz); rz = setTimeout(() => {
    if (scene && !recording && scene.L.key !== layoutFor(innerWidth, innerHeight, model ? model.hosts.length : 0).key) rebuild();
  }, 250); });

  const body = $('mrows');
  body.addEventListener('focusin', (e) => {
    const id = e.target.dataset && e.target.dataset.id;
    if (!id) return;
    focusId = id;
    if (scene && model) { const i = model.all.findIndex((r) => r.id === id); if (i >= 0 && Math.floor(i / scene.rows) !== page) { page = Math.floor(i / scene.rows); paint(0); } scene.hover(focusRow()); }
  });
  body.addEventListener('focusout', () => { focusId = ''; if (scene) scene.hover(hoverRow); });
  body.addEventListener('click', (e) => { const b = e.target.closest('button[data-id]'); if (b) openCard(b.dataset.id); });
  body.addEventListener('keydown', (e) => {
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
    const list = Array.from(body.querySelectorAll('button[data-id]')), i = list.indexOf(document.activeElement);
    const to = list[i + (e.key === 'ArrowDown' ? 1 : -1)];
    if (to) { e.preventDefault(); to.focus(); }
  });

  const dlg = $('card');
  dlg.addEventListener('close', () => { cardId = ''; });
  dlg.addEventListener('click', (e) => { if (e.target === dlg) dlg.close(); });
  $('card-close').addEventListener('click', () => dlg.close());
  $('card-copy').addEventListener('click', () => {
    const done = () => { $('card-copy').textContent = '已复制'; setTimeout(() => { $('card-copy').textContent = '复制编号'; }, 1600); };
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(cardId).then(done, () => {});
  });
  $('token-open').addEventListener('click', askToken);
  $('token-form').addEventListener('submit', (e) => {
    e.preventDefault();
    const v = $('token-input').value.trim();
    if (!v) return;
    ls.set('calltable_token', v); $('token-input').value = ''; $('tokendlg').close(); poll();
  });

  if (!window.Hall) fallback(new Error('renderer missing'));
  status();
  if (DEMO) { demo.step = 0; onState(demoState(0), true); return; }
  poll();
  setInterval(() => { if (!document.hidden && !authNeeded) poll(); }, 3000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden && !authNeeded) poll(); });
}
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot); else boot();
})();
