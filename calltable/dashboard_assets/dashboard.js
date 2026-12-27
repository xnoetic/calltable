(function () {
  'use strict';

  const BOOT = window.__CT_BOOT__ || { token: '', beszel: '' };
  const REDUCED = window.matchMedia('(prefers-reduced-motion: reduce)');

  /* ---------------------------------------------------------------- state */
  const app = {
    conn: 'connecting',       // connecting | online | offline | auth
    sse: 'idle',              // idle | connecting | open | backoff | unsupported
    sseAbort: null,
    sseRetryMs: 1000,
    sseTimer: null,
    sseLastId: '',
    pollBusy: false,
    pollTimer: null,
    stateRefreshTimer: null,
    hadData: false,
    lastState: null,
    filterStatus: 'all',      // all | running | failed | succeeded
    filterQuery: '',
    openJobId: null,
    openHostModal: null,
    prevJobs: new Map(),      // id -> status
    prevHosts: new Map(),     // name -> { online, status, disk_low, draining }
    feed: [],
    feedSeen: new Set(),
    feedBooted: false,
  };

  const detail = {
    id: null,
    // 面板每换一个任务或关闭就加一；在途请求凭它认出自己是不是已经过期。
    gen: 0,
    busyGen: -1,
    logGen: -1,
    follow: true,
    logOffset: 0,
    logText: '',
    samples: [],
    job: null,
    missing: false,
    cancelStage: 'idle',      // idle | confirm | busy
    cancelMsg: '',
    copyDone: false,
    copyTimer: null,
    dlMsg: {},                // name -> status text
  };

  /* --------------------------------------------------------------- helpers */
  function $(id) { return document.getElementById(id); }

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  }

  function setText(el, text) {
    if (!el) return;
    const next = text == null ? '' : String(text);
    if (el.textContent !== next) el.textContent = next;
  }

  function shortId(id) {
    return String(id || '').replace(/^job-/, '');
  }

  function compactId(id) {
    const s = shortId(id);
    const m = s.match(/^\d{14}-([0-9a-fA-F]{4,})$/);
    return m ? '#' + m[1] : s;
  }

  // 只接受 http(s) 地址。给了 base 就按它解析相对地址并返回完整地址
  // （监控地址可以写同机反代的相对路径）；javascript: 之类的一律返回空。
  function safeHttpUrl(u, base) {
    const s = String(u == null ? '' : u).trim();
    if (!s) return '';
    try {
      const parsed = base ? new URL(s, base) : new URL(s);
      if (parsed.protocol === 'http:' || parsed.protocol === 'https:') return base ? parsed.href : s;
    } catch (e) {}
    return '';
  }

  function extractRefNumber(u) {
    const s = safeHttpUrl(u);
    if (!s) return '';
    let parsed;
    try { parsed = new URL(s); } catch (e) { return ''; }
    const path = (parsed.pathname || '').replace(/\/+$/, '');
    let m = path.match(/\/(?:issues|issue|pull|pulls|merge_requests|pull-requests|pr|mr)\/(\d+)(?:\/|$)/i);
    if (m) return '#' + m[1];
    m = path.match(/\/(?:issue|issues|browse|ticket|tickets)\/([A-Za-z][A-Za-z0-9]*-\d+)(?:\/|$)/i);
    if (m) return m[1].toUpperCase();
    m = path.match(/\/([A-Z][A-Z0-9]{1,15}-\d+)(?:\/|$)/);
    if (m) return m[1];
    m = path.match(/\/(\d+)$/);
    if (m) return '#' + m[1];
    const keys = ['id', 'issue', 'pr', 'ticket'];
    for (let i = 0; i < keys.length; i++) {
      const val = (parsed.searchParams.get(keys[i]) || '').trim();
      if (!val) continue;
      if (/^\d+$/.test(val)) return '#' + val;
      if (/^[A-Za-z][A-Za-z0-9]*-\d+$/.test(val)) return val.toUpperCase();
    }
    return '';
  }

  function refLinkHtml(url, kindLabel) {
    const safe = safeHttpUrl(url);
    if (!safe) return '<span class="ref-empty">–</span>';
    const num = extractRefNumber(safe) || '链接';
    return '<a class="ref-link" href="' + esc(safe) + '" target="_blank" rel="noopener noreferrer" title="' +
      esc(safe) + '" aria-label="' + esc((kindLabel ? kindLabel + ' ' : '') + num) + '">' +
      esc(num) + '</a>';
  }

  function drawerRefHtml(url) {
    const safe = safeHttpUrl(url);
    if (!safe) return '–';
    const num = extractRefNumber(safe);
    const lead = num ? '<span class="drawer-ref-num">' + esc(num) + '</span> ' : '';
    return '<a class="drawer-ref-link" href="' + esc(safe) + '" target="_blank" rel="noopener noreferrer">' +
      lead + '<span class="drawer-ref-url">' + esc(safe) + '</span></a>';
  }

  function jobSummary(job) {
    if (!job) return '';
    const bits = [];
    const issueNum = extractRefNumber(job.issue_url);
    const prNum = extractRefNumber(job.pr_url);
    if (job.issue_url) bits.push('Issue ' + (issueNum || '链接'));
    if (job.pr_url) bits.push('PR ' + (prNum || '链接'));
    const desc = String(job.description || '').trim();
    const note = String(job.note || '').trim();
    const legacy = String(job.label || '').trim();
    if (desc) bits.push(desc);
    else if (!bits.length && !note && legacy) bits.push(legacy);
    if (note && !desc) bits.push(note);
    return bits.join(' · ');
  }

  function jobDescNoteHtml(job) {
    const desc = String((job && job.description) || '').trim();
    const note = String((job && job.note) || '').trim();
    const legacy = String((job && job.label) || '').trim();
    const hasRef = Boolean((job && job.issue_url) || (job && job.pr_url));
    const main = desc || (!hasRef && !note ? legacy : '');
    if (!main && !note) return '<span class="ref-empty">–</span>';
    let out = '';
    if (main) {
      out += '<div class="cell-desc" title="' + esc(main) + '">' + esc(main) + '</div>';
    }
    if (note) {
      out += '<div class="cell-note" title="' + esc(note) + '">' +
        '<span class="note-k">备注</span>' + esc(note) + '</div>';
    }
    return out;
  }

  function fmtDur(sec) {
    if (sec == null || isNaN(sec)) return '–';
    sec = Math.max(0, Math.round(sec));
    if (sec < 60) return sec + 's';
    const m = Math.floor(sec / 60), s = sec % 60;
    if (m < 60) return m + 'm' + String(s).padStart(2, '0') + 's';
    const h = Math.floor(m / 60);
    if (h < 24) return h + 'h' + String(m % 60).padStart(2, '0') + 'm';
    return Math.floor(h / 24) + 'd' + (h % 24) + 'h';
  }

  function fmtEst(sec) {
    return sec == null ? '未知' : fmtDur(sec);
  }

  function fmtBytes(n) {
    if (!n) return '0 B';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return n.toFixed(i ? 1 : 0) + ' ' + units[i];
  }

  function fmtClock(tsOrDate) {
    const d = tsOrDate instanceof Date ? tsOrDate : new Date(tsOrDate * 1000);
    const p = function (v) { return String(v).padStart(2, '0'); };
    return p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
  }

  function fmtTime(ts) {
    if (!ts) return '–';
    const d = new Date(ts * 1000);
    const p = function (v) { return String(v).padStart(2, '0'); };
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) +
      ' ' + fmtClock(d);
  }

  function fmtAgo(ts) {
    if (!ts) return '–';
    const d = Math.max(0, Date.now() / 1000 - ts);
    if (d < 5) return '刚刚';
    if (d < 90) return Math.round(d) + 's前';
    if (d < 3600) return Math.round(d / 60) + 'm前';
    if (d < 86400) return Math.round(d / 3600) + 'h前';
    return Math.round(d / 86400) + 'd前';
  }

  // 看的人这边今天零点（unix 秒）。「今日」的数由 hub 从这一刻数起。
  function dayStart() {
    return Math.floor(new Date().setHours(0, 0, 0, 0) / 1000);
  }

  // 终态列表和 calltable/states.py 一致（tests/test_states.py 检查）。
  const FAILURES = ['failed', 'timeout', 'error'];
  const TERMINAL = ['succeeded', ...FAILURES, 'cancelled'];

  function isFailure(status) {
    return FAILURES.includes(status);
  }

  function isTerminal(status) {
    return TERMINAL.includes(status);
  }

  const STATUS = {
    queued:    { label: '排队', cls: 'st-queued',  lvl: 'WAIT', lvlCls: 'lvl-warn' },
    running:   { label: '运行', cls: 'st-running', lvl: 'RUN',  lvlCls: 'lvl-run'  },
    succeeded: { label: '成功', cls: 'st-ok',      lvl: 'OK',   lvlCls: 'lvl-ok'   },
    failed:    { label: '失败', cls: 'st-bad',     lvl: 'FAIL', lvlCls: 'lvl-bad'  },
    timeout:   { label: '超时', cls: 'st-warn',    lvl: 'TIME', lvlCls: 'lvl-warn' },
    cancelled: { label: '取消', cls: 'st-warn',    lvl: 'CANC', lvlCls: 'lvl-warn' },
    error:     { label: '错误', cls: 'st-bad',     lvl: 'ERR',  lvlCls: 'lvl-bad'  },
  };

  function statusMeta(st) {
    return STATUS[st] || { label: st || '未知', cls: '', lvl: 'INFO', lvlCls: 'lvl-info' };
  }

  function statusBadge(st, exitCode) {
    const m = statusMeta(st);
    const showCode = (st === 'failed' || st === 'error') &&
      exitCode != null && exitCode !== '' && exitCode !== 0;
    const code = showCode ? ' ' + esc(exitCode) : '';
    return '<span class="st-badge ' + m.cls + '"><i class="st-dot" aria-hidden="true"></i>' +
      esc(m.label) + code + '</span>';
  }

  /* ----------------------------------------------------------------- theme */
  const THEME_ICONS = {
    auto: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="3.5" y="4.5" width="17" height="12" rx="2"/><path d="M8.5 20h7M12 16.5V20"/></svg>',
    dark: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5Z"/></svg>',
    light: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 3v2M12 19v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M3 12h2M19 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>',
  };
  const THEME_LABELS = { auto: '自动', dark: '暗色', light: '亮色' };

  function currentThemePref() {
    try {
      const t = localStorage.getItem('calltable_theme');
      return (t === 'dark' || t === 'light') ? t : 'auto';
    } catch (e) { return 'auto'; }
  }

  function applyTheme(pref) {
    if (pref === 'dark' || pref === 'light') {
      document.documentElement.dataset.theme = pref;
      try { localStorage.setItem('calltable_theme', pref); } catch (e) {}
    } else {
      delete document.documentElement.dataset.theme;
      try { localStorage.removeItem('calltable_theme'); } catch (e) {}
      pref = 'auto';
    }
    const ico = $('theme-ico');
    if (ico) ico.innerHTML = THEME_ICONS[pref];
    setText($('theme-lbl'), THEME_LABELS[pref]);
    const btn = $('theme-btn');
    if (btn) btn.setAttribute('aria-label', '主题：' + THEME_LABELS[pref]);
  }

  function cycleTheme() {
    const order = ['auto', 'dark', 'light'];
    const cur = currentThemePref();
    applyTheme(order[(order.indexOf(cur) + 1) % order.length]);
  }

  /* ------------------------------------------------------------------ rail */
  function applyRail(open) {
    const ws = $('workspace');
    const btn = $('rail-btn');
    if (ws) ws.dataset.rail = open ? 'open' : 'collapsed';
    if (btn) btn.setAttribute('aria-pressed', open ? 'true' : 'false');
    try { localStorage.setItem('calltable_rail', open ? 'open' : 'collapsed'); } catch (e) {}
  }

  /* ----------------------------------------------------------------- token */
  const TOKEN_KEY = 'calltable_token';

  function readToken(area) {
    // 隐私模式或禁用了存储时这里会抛：当作没存。
    try { return window[area].getItem(TOKEN_KEY) || ''; } catch (e) { return ''; }
  }

  function writeToken(area, value) {
    try {
      if (value) window[area].setItem(TOKEN_KEY, value);
      else window[area].removeItem(TOKEN_KEY);
    } catch (e) {}
  }

  // 地址里带来的令牌只用来启动：记在这个标签页里（刷新还能用），然后从地址栏
  // 拿掉，截图、复制链接、加书签时不会把它带出去。
  function takeTokenFromAddress() {
    if (BOOT.token) writeToken('sessionStorage', BOOT.token);
    let url;
    try { url = new URL(location.href); } catch (e) { return; }
    if (!url.searchParams.has('token')) return;
    url.searchParams.delete('token');
    try {
      history.replaceState(history.state, '', url.pathname + url.search + url.hash);
    } catch (e) {}
  }

  function tok() {
    return BOOT.token || readToken('sessionStorage') || readToken('localStorage');
  }

  // 手动输入的令牌长期记在这个浏览器里，并且盖过地址带来的那一个：
  // 只换一处的话，刷新后用的还是旧的。空值表示忘掉。
  function rememberToken(value) {
    BOOT.token = '';
    writeToken('sessionStorage', value);
    writeToken('localStorage', value);
  }

  /* ------------------------------------------------------------------- api */

  function showTokenBox(focus) {
    const box = $('tokenbox');
    if (!box) return;
    box.hidden = false;
    if (focus) {
      const inp = $('tokeninput');
      if (inp) { inp.focus(); inp.select(); }
    }
  }

  function hideTokenBox() {
    const box = $('tokenbox');
    if (box) box.hidden = true;
  }

  function api(path, opts) {
    opts = opts || {};
    const headers = Object.assign({}, opts.headers || {});
    const t = tok();
    if (t) headers['Authorization'] = 'Bearer ' + t;
    opts.headers = headers;
    return fetch(path, opts).then(function (r) {
      if (r.status === 401) {
        setConn('auth', '需令牌');
        showTokenBox(false);
        stopSSE();
        throw new Error('unauthorized');
      }
      if (!r.ok) throw new Error(r.status + ' ' + r.statusText);
      return r;
    });
  }

  function setConn(state, label) {
    app.conn = state;
    const el = $('conn');
    if (!el) return;
    el.dataset.state = state;
    const defaults = { connecting: '连接中', online: '在线', offline: '离线', auth: '需令牌' };
    setText(el.querySelector('.conn-txt'), label || defaults[state] || state);
  }

  function setSseState(state) {
    app.sse = state;
    const labels = {
      idle: '轮询',
      connecting: '连接中',
      open: 'SSE',
      backoff: '重连中',
      unsupported: '轮询',
    };
    setText($('sse-state'), labels[state] || '轮询');
    setText($('foot-chan'), state === 'open' ? 'SSE · 3s 校准' : '3s 轮询');
  }

  /* ------------------------------------------------------------------- sse */
  function stopSSE() {
    clearTimeout(app.sseTimer);
    app.sseTimer = null;
    if (app.sseAbort) {
      app.sseAbort.abort();
      app.sseAbort = null;
    }
    if (app.sse !== 'unsupported') setSseState('idle');
  }

  function scheduleSSE() {
    if (document.hidden || app.conn === 'auth' || app.sse === 'unsupported') return;
    clearTimeout(app.sseTimer);
    setSseState('backoff');
    const delay = app.sseRetryMs;
    app.sseRetryMs = Math.min(20000, Math.round(app.sseRetryMs * 1.8));
    app.sseTimer = setTimeout(startSSE, delay);
  }

  function handleSseFrame(eventType, id, dataStr) {
    if (id) app.sseLastId = id;
    if (!dataStr) return;
    let payload;
    try { payload = JSON.parse(dataStr); } catch (e) { return; }
    const job = payload && payload.job;
    if (!job || !job.id) return;
    const ts = payload.created_at ? (Date.parse(payload.created_at) / 1000) : (Date.now() / 1000);
    const key = 'sse:' + (payload.event_id || (eventType + ':' + job.id + ':' + job.status));
    let lvl = 'INFO', lvlCls = 'lvl-info', text = '';
    const summary = jobSummary(job);
    const tag = job.project + ' ' + compactId(job.id) + (summary ? ' · ' + summary : '');
    if (eventType === 'job.queued') {
      lvl = 'WAIT'; lvlCls = 'lvl-warn';
      text = tag + ' @ ' + (job.host || '');
    } else if (eventType === 'job.started') {
      lvl = 'RUN'; lvlCls = 'lvl-run';
      text = tag + ' @ ' + (job.host || '');
    } else if (eventType === 'job.requeued') {
      lvl = 'WARN'; lvlCls = 'lvl-warn';
      text = tag + ' 放回队列';
    } else if (eventType === 'job.finished') {
      const m = statusMeta(job.status);
      lvl = m.lvl; lvlCls = m.lvlCls;
      const dur = job.started && job.finished ? ' (' + fmtDur(job.finished - job.started) + ')' : '';
      text = tag + dur;
    } else {
      text = compactId(job.id) + ' ' + eventType;
    }
    pushFeed({ key: key, ts: ts, lvl: lvl, lvlCls: lvlCls, text: text, jobId: job.id });
    clearTimeout(app.stateRefreshTimer);
    app.stateRefreshTimer = setTimeout(function () {
      refreshState();
      if (app.openJobId === job.id) refreshDetail(true);
    }, 160);
  }

  function startSSE() {
    if (document.hidden || app.conn === 'auth') return;
    if (typeof AbortController === 'undefined' || !window.ReadableStream || !window.TextDecoder) {
      setSseState('unsupported');
      return;
    }
    if (app.sse === 'open' || app.sse === 'connecting') return;
    stopSSE();
    setSseState('connecting');
    const ctrl = new AbortController();
    app.sseAbort = ctrl;
    const headers = {};
    const t = tok();
    if (t) headers['Authorization'] = 'Bearer ' + t;
    if (app.sseLastId) headers['Last-Event-ID'] = app.sseLastId;

    fetch('/api/events', { headers: headers, signal: ctrl.signal }).then(function (resp) {
      if (resp.status === 401) {
        setConn('auth', '需令牌');
        showTokenBox(false);
        stopSSE();
        return;
      }
      if (!resp.ok || !resp.body) throw new Error('sse ' + resp.status);
      app.sseRetryMs = 1000;
      setSseState('open');
      const reader = resp.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let buf = '';
      let evType = 'message', evId = '', evData = [];

      function pump() {
        return reader.read().then(function (chunk) {
          if (chunk.done) {
            if (app.sseAbort === ctrl) scheduleSSE();
            return;
          }
          buf += decoder.decode(chunk.value, { stream: true });
          const lines = buf.split(/\r?\n/);
          buf = lines.pop() || '';
          lines.forEach(function (line) {
            if (line === '') {
              if (evData.length) handleSseFrame(evType, evId, evData.join('\n'));
              evType = 'message'; evId = ''; evData = [];
            } else if (line[0] === ':') {
              return;
            } else {
              const idx = line.indexOf(':');
              const field = idx < 0 ? line : line.slice(0, idx);
              const val = idx < 0 ? '' : line.slice(idx + 1).replace(/^ /, '');
              if (field === 'event') evType = val;
              else if (field === 'id') evId = val;
              else if (field === 'data') evData.push(val);
            }
          });
          return pump();
        });
      }
      return pump();
    }).catch(function (err) {
      if (err && err.name === 'AbortError') return;
      if (app.sseAbort === ctrl) {
        app.sseAbort = null;
        scheduleSSE();
      }
    });
  }

  /* ------------------------------------------------------------------ feed */
  // 见过的动态只记最近这么多条。页面常开几天，不封顶就一直涨。
  const FEED_SEEN_MAX = 2000;

  function markSeen(key) {
    app.feedSeen.add(key);
    if (app.feedSeen.size <= FEED_SEEN_MAX) return;
    // Set 按加入的先后遍历：从最早的删起，一次多删一些，不用每条都删。
    for (const old of app.feedSeen) {
      if (app.feedSeen.size <= FEED_SEEN_MAX - 200) break;
      app.feedSeen.delete(old);
    }
  }

  function pushFeed(entry) {
    if (entry.key && app.feedSeen.has(entry.key)) return;
    if (entry.key) markSeen(entry.key);
    app.feed.unshift(entry);
    if (app.feed.length > 80) app.feed.length = 80;
    renderFeed();
  }

  function diffFeedFromState(state) {
    const hosts = state.hosts || [];
    const allJobs = (state.jobs || []).concat(state.queued || []);
    const byId = new Map();
    allJobs.forEach(function (j) { byId.set(j.id, j); });

    if (!app.feedBooted) {
      app.feedBooted = true;
      const seed = [];
      hosts.forEach(function (h) {
        const info = hostStatusInfo(h);
        app.prevHosts.set(h.name, { online: !!h.online, status: info.status, disk_low: !!h.disk_low, draining: !!h.draining });
        if (info.paused) {
          seed.push({ key: 'init:od:' + h.name + ':' + info.status, ts: h.last_seen || state.server_time,
            lvl: info.feedLvl, lvlCls: info.feedCls, text: h.name + ' ' + info.shortLabel, hostName: h.name });
        } else if (!h.online) {
          seed.push({ key: 'init:off:' + h.name, ts: h.last_seen || state.server_time,
            lvl: 'ERR', lvlCls: 'lvl-bad', text: h.name + ' 离线', hostName: h.name });
        } else if (h.disk_low) {
          seed.push({ key: 'init:disk:' + h.name, ts: h.last_seen || state.server_time,
            lvl: 'WARN', lvlCls: 'lvl-warn', text: h.name + ' 磁盘紧张', hostName: h.name });
        } else if (h.draining) {
          seed.push({ key: 'init:drain:' + h.name, ts: h.last_seen || state.server_time,
            lvl: 'WARN', lvlCls: 'lvl-warn', text: h.name + ' 排空中', hostName: h.name });
        }
      });
      const recent = Array.from(byId.values()).sort(function (a, b) {
        return (b.finished || b.started || b.created || 0) - (a.finished || a.started || a.created || 0);
      }).slice(0, 14);
      recent.forEach(function (j) {
        app.prevJobs.set(j.id, j.status);
        const m = statusMeta(j.status);
        const ts = j.finished || j.started || j.created || state.server_time;
        const dur = (j.started && j.finished) ? ' (' + fmtDur(j.finished - j.started) + ')' : '';
        const summary = jobSummary(j);
        seed.push({
          key: 'init:job:' + j.id + ':' + j.status,
          ts: ts,
          lvl: m.lvl,
          lvlCls: m.lvlCls,
          text: j.project + ' ' + compactId(j.id) + (summary ? ' · ' + summary : '') + dur,
          jobId: j.id,
        });
      });
      byId.forEach(function (j) { app.prevJobs.set(j.id, j.status); });
      seed.sort(function (a, b) { return (b.ts || 0) - (a.ts || 0); });
      seed.forEach(function (item) {
        if (!app.feedSeen.has(item.key)) {
          markSeen(item.key);
          app.feed.push(item);
        }
      });
      renderFeed();
      return;
    }

    hosts.forEach(function (h) {
      const prev = app.prevHosts.get(h.name);
      const info = hostStatusInfo(h);
      const cur = { online: !!h.online, status: info.status, disk_low: !!h.disk_low, draining: !!h.draining };
      if (prev) {
        if (prev.status !== cur.status) {
          const recovered = info.available && !prev.online;
          pushFeed({
            key: 'host:st:' + h.name + ':' + cur.status + ':' + Math.floor(Date.now() / 5000),
            ts: state.server_time || Date.now() / 1000,
            lvl: recovered ? 'OK' : info.feedLvl,
            lvlCls: recovered ? 'lvl-ok' : info.feedCls,
            text: h.name + ' ' + (recovered ? (info.onDemand ? '恢复可用' : '恢复在线') : info.shortLabel),
            hostName: h.name,
          });
        }
        if (!prev.disk_low && cur.disk_low) {
          pushFeed({
            key: 'host:disk:' + h.name + ':' + Math.floor(Date.now() / 10000),
            ts: state.server_time || Date.now() / 1000,
            lvl: 'WARN', lvlCls: 'lvl-warn',
            text: h.name + ' 磁盘紧张', hostName: h.name,
          });
        }
      }
      app.prevHosts.set(h.name, cur);
    });

    byId.forEach(function (j) {
      const prev = app.prevJobs.get(j.id);
      if (prev && prev !== j.status && app.sse !== 'open') {
        const m = statusMeta(j.status);
        const dur = (j.started && j.finished) ? ' (' + fmtDur(j.finished - j.started) + ')' : '';
        const summary = jobSummary(j);
        pushFeed({
          // 带上开始时间：放回队列后重跑的那一次不该被当成已经报过。
          key: 'poll:job:' + j.id + ':' + j.status + ':' + (j.started || 0),
          ts: j.finished || j.started || j.created || Date.now() / 1000,
          lvl: m.lvl, lvlCls: m.lvlCls,
          text: j.project + ' ' + compactId(j.id) + (summary ? ' · ' + summary : '') + dur,
          jobId: j.id,
        });
      }
      app.prevJobs.set(j.id, j.status);
    });
    // 只留这一轮还在的任务，否则见过的每个任务号都永远留着。
    app.prevJobs.forEach(function (_, id) {
      if (!byId.has(id)) app.prevJobs.delete(id);
    });
  }

  function renderFeed() {
    const box = $('feed');
    if (!box) return;
    if (!app.feed.length) {
      box.innerHTML = '<div class="feed-empty">暂无动态</div>';
      return;
    }
    box.innerHTML = app.feed.map(function (item) {
      const link = item.jobId || item.hostName;
      const attrs = item.jobId
        ? ' data-open-job="' + esc(item.jobId) + '"'
        : (item.hostName ? ' data-focus-host="' + esc(item.hostName) + '"' : '');
      const tag = link ? 'button' : 'div';
      const typeAttr = link ? ' type="button"' : '';
      return '<' + tag + typeAttr + ' class="feed-item' + (link ? ' is-link' : '') + '"' + attrs +
        ' title="' + esc(item.text) + '">' +
        '<span class="feed-ts num">' + esc(fmtClock(item.ts || Date.now() / 1000)) + '</span>' +
        '<span class="feed-lvl ' + esc(item.lvlCls) + '">' + esc(item.lvl) + '</span>' +
        '<span class="feed-txt">' + esc(item.text) + '</span>' +
        '</' + tag + '>';
    }).join('');
  }

  /* ------------------------------------------------------------------ kpis */
  function patchKpis(state) {
    const hosts = state.hosts || [];
    const online = hosts.filter(function (h) { return h.online; }).length;
    const running = (state.running || []).length;
    const queued = (state.queued || []).length;
    // 页面手里只有最近 100 条任务，一天超过 100 个时从列表里数是错的：用 hub 数的。
    const today = state.today || {};
    const okToday = today.succeeded || 0;
    const badToday = (today.failed || 0) + (today.timeout || 0) + (today.error || 0);

    const elRun = $('kpi-running');
    setText(elRun, running);
    elRun.parentElement.dataset.tone = running ? 'run' : '';

    const elQueue = $('kpi-queued');
    setText(elQueue, queued);
    elQueue.parentElement.dataset.tone = queued ? 'warn' : '';

    const elHosts = $('kpi-hosts');
    setText(elHosts, online + '/' + hosts.length);
    const hasSevereOffline = hosts.some(function (h) { return hostStatusInfo(h).severe; });
    elHosts.parentElement.dataset.tone = !hosts.length ? ''
      : (hasSevereOffline ? 'bad' : (online < hosts.length ? 'warn' : 'ok'));

    const elToday = $('kpi-today');
    if (badToday > 0) {
      elToday.innerHTML = esc(okToday) + '<span class="kpi-sep">/</span><span class="kpi-bad">' + esc(badToday) + '</span>';
      elToday.parentElement.dataset.tone = 'bad';
    } else {
      setText(elToday, okToday);
      elToday.parentElement.dataset.tone = okToday ? 'ok' : '';
    }
  }

  /* ---------------------------------------------------------------- alerts */
  function patchAlerts(state, errMsg) {
    const bar = $('alertbar');
    if (!bar) return;
    const items = [];
    let severe = false;

    if (errMsg) {
      severe = true;
      items.push('<span class="alert-item">' + esc(errMsg) + '</span>');
    }
    if (state && state.hosts) {
      state.hosts.forEach(function (h) {
        const info = hostStatusInfo(h);
        if (info.paused) {
          if (info.status === 'disabled') return;
          const cr = onDemandState(h);
          const extra = (info.status === 'over_budget' && cr && cr.month_spend_usd != null && cr.monthly_budget_usd != null)
            ? ' (' + fmtUsd(cr.month_spend_usd) + '/' + fmtUsd(cr.monthly_budget_usd) + ')'
            : '';
          items.push('<span class="alert-item"><button type="button" class="alert-link" data-focus-host="' +
            esc(h.name) + '">' + esc(h.name) + '</button> ' + esc(info.shortLabel) + esc(extra) + '</span>');
        } else if (!h.online) {
          severe = true;
          items.push('<span class="alert-item"><button type="button" class="alert-link" data-focus-host="' +
            esc(h.name) + '">' + esc(h.name) + '</button> 离线</span>');
        } else if (h.disk_low) {
          severe = true;
          const r = (h.system && h.system.disk_reason) ? ' (' + h.system.disk_reason + ')' : '';
          items.push('<span class="alert-item"><button type="button" class="alert-link" data-focus-host="' +
            esc(h.name) + '">' + esc(h.name) + '</button> 盘紧' + esc(r) + '</span>');
        } else if (h.draining) {
          items.push('<span class="alert-item"><button type="button" class="alert-link" data-focus-host="' +
            esc(h.name) + '">' + esc(h.name) + '</button> 排空中</span>');
        }
      });
    }

    const html = items.length
      ? '<span class="tag ' + (severe ? 'tag-bad' : 'tag-warn') + '">' +
        (severe ? '告警' : '注意') + '</span>' +
        items.join('<span class="sep" aria-hidden="true">·</span>')
      : '';
    bar.hidden = !items.length;
    bar.classList.toggle('is-warn', !!items.length && !severe);
    // 里面有按钮：内容没变就不重建，否则焦点每 3 秒丢一次。
    if (bar.dataset.sig !== html) {
      bar.innerHTML = html;
      bar.dataset.sig = html;
    }
  }

  /* ----------------------------------------------------------------- hosts */
  const ON_DEMAND_STATUS = {
    ready: {
      shortLabel: '在线',
      idleText: '按需待命',
      tag: '',
      tagCls: '',
      bannerTone: '',
      feedLvl: 'OK',
      feedCls: 'lvl-ok',
    },
    over_budget: {
      shortLabel: '预算已用完',
      idleText: '本月预算已用完 · 下月 1 日恢复',
      tag: '预算已用完',
      tagCls: 'tag-warn',
      bannerTone: 'warn',
      feedLvl: 'WARN',
      feedCls: 'lvl-warn',
    },
    cooling_down: {
      shortLabel: '冷却中',
      idleText: '拉起冷却中 · 暂不接新任务',
      tag: '冷却中',
      tagCls: 'tag-warn',
      bannerTone: 'warn',
      feedLvl: 'WARN',
      feedCls: 'lvl-warn',
    },
    disabled: {
      shortLabel: '已停用',
      idleText: '已停用 · 暂不接新任务',
      tag: '已停用',
      tagCls: 'tag-muted',
      bannerTone: 'muted',
      feedLvl: 'INFO',
      feedCls: 'lvl-info',
    },
  };

  function fmtUsd(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return '';
    return '$' + n.toFixed(2);
  }

  function onDemandStatus(host) {
    if (!host || !host.on_demand) return '';
    const raw = String(host.status || '');
    if (ON_DEMAND_STATUS[raw]) return raw;
    return host.online ? 'ready' : '';
  }

  function hostStatusInfo(host) {
    const od = onDemandStatus(host);
    if (od) {
      const base = ON_DEMAND_STATUS[od];
      return {
        onDemand: true,
        status: od,
        available: od === 'ready',
        paused: od !== 'ready',
        severe: false,
        shortLabel: base.shortLabel,
        idleText: base.idleText,
        tag: base.tag,
        tagCls: base.tagCls,
        bannerTone: base.bannerTone,
        feedLvl: base.feedLvl,
        feedCls: base.feedCls,
      };
    }
    const online = !!(host && host.online);
    return {
      onDemand: !!(host && host.on_demand),
      status: online ? 'online' : 'offline',
      available: online,
      paused: false,
      severe: !online,
      shortLabel: online ? '在线' : '离线',
      idleText: online ? '空闲' : '离线',
      tag: online ? '' : '离线',
      tagCls: online ? '' : 'tag-bad',
      bannerTone: online ? '' : 'bad',
      feedLvl: online ? 'OK' : 'ERR',
      feedCls: online ? 'lvl-ok' : 'lvl-bad',
    };
  }

  // 旧 hub（0.3）只有 cloudrun 字段，没有 provider_display，也只支持 Cloud Run。
  function onDemandState(host) {
    return host.provider_state || host.cloudrun || null;
  }

  function onDemandLabel(host) {
    return '按需 ' + (host.provider_display || host.provider || 'Cloud Run');
  }

  function onDemandNoticeText(host) {
    const info = hostStatusInfo(host);
    if (!info.paused) return '';
    const cr = onDemandState(host);
    if (info.status === 'over_budget') {
      const spendPart = (cr && cr.month_spend_usd != null && cr.monthly_budget_usd != null)
        ? '本月估算 ' + fmtUsd(cr.month_spend_usd) + ' / ' + fmtUsd(cr.monthly_budget_usd) + ' · '
        : '本月预算已用完 · ';
      const policyPart = (cr && cr.on_budget_exceeded === 'fail')
        ? '直投任务将直接失败，下月 1 日（UTC）恢复'
        : '新任务继续排队，下月 1 日（UTC）恢复';
      return spendPart + policyPart;
    }
    if (info.status === 'cooling_down') {
      const bits = ['拉起冷却中，暂时不接新任务'];
      if (cr && cr.cooldown_until) {
        const rem = Math.max(0, cr.cooldown_until - Date.now() / 1000);
        if (rem > 0) bits.push('约 ' + fmtDur(rem) + ' 后恢复');
      }
      if (cr && cr.cooldown_reason) bits.push(cr.cooldown_reason);
      return bits.join(' · ');
    }
    if (info.status === 'disabled') {
      return '配置中已停用，暂时不接新任务';
    }
    return '';
  }

  function slotCellsHtml(used, limit) {
    const cap = Math.max(0, Number(limit) || 0);
    const cur = Math.max(0, Number(used) || 0);
    const full = cap > 0 && cur >= cap;
    const count = cap <= 12 ? cap : 12;
    const lit = cap <= 12 ? Math.min(cur, cap) : (cap ? Math.min(12, Math.round(cur / cap * 12)) : 0);
    let out = '';
    for (let i = 0; i < count; i++) {
      const cls = i < lit ? (full ? 'cell full' : 'cell on') : 'cell';
      out += '<i class="' + cls + '" aria-hidden="true"></i>';
    }
    return out;
  }

  function hostStateClass(host) {
    const info = hostStatusInfo(host);
    if (info.paused) {
      if (info.status === 'disabled') return 'state-disabled';
      return (host.running || []).length > 0 ? 'state-warn' : 'state-paused';
    }
    if (!host.online) return 'state-offline';
    if (host.disk_low) return 'state-bad';
    const slots = host.slots || {};
    const used = host.used || {};
    const anyFull = Object.keys(slots).some(function (k) { return slots[k] > 0 && (used[k] || 0) >= slots[k]; });
    if (host.draining || anyFull) return 'state-warn';
    if ((host.running || []).length > 0) return 'state-run';
    return 'state-idle';
  }

  function hostSummaryLine(host) {
    if (host.on_demand) {
      const bits = [];
      const cr = onDemandState(host);
      if (cr && cr.month_spend_usd != null && cr.monthly_budget_usd != null) {
        bits.push('按需 · ' + fmtUsd(cr.month_spend_usd) + '/' + fmtUsd(cr.monthly_budget_usd));
      } else {
        bits.push(cr && cr.month_spend_usd != null
          ? onDemandLabel(host) + ' · ' + fmtUsd(cr.month_spend_usd) : onDemandLabel(host));
      }
      if ((host.locks || []).length) bits.push('锁 ' + host.locks.join(','));
      return bits.slice(0, 2).join(' · ');
    }
    const sys = host.system || {};
    const bits = [];
    if ((host.locks || []).length) bits.push('锁 ' + host.locks.join(','));
    if (sys.disk_free_gb != null) bits.push('盘余 ' + sys.disk_free_gb + 'G');
    if (sys.mem_free_gb != null && sys.mem_total_gb) bits.push('内存 ' + sys.mem_free_gb + '/' + sys.mem_total_gb + 'G');
    if (sys.load1 != null && sys.load1 !== '') bits.push('load ' + sys.load1);
    if (!bits.length) bits.push('心跳 ' + fmtAgo(host.last_seen));
    return bits.slice(0, 2).join(' · ');
  }

  function hostTelemetryRows(host, group) {
    const sys = host.system || {};
    const info = hostStatusInfo(host);
    const rows = [];
    const add = function (k, v, wide) {
      if (v == null || v === '') return;
      rows.push({ k: k, html: esc(v), wide: !!wide });
    };
    if (host.on_demand) {
      const cr = onDemandState(host);
      add('模式', onDemandLabel(host));
      add('状态', info.shortLabel);
      if (cr && cr.month_spend_usd != null && cr.monthly_budget_usd != null) {
        add('本月估算', fmtUsd(cr.month_spend_usd) + ' / ' + fmtUsd(cr.monthly_budget_usd));
      }
      if (cr && cr.month_spend_usd != null && cr.monthly_budget_usd == null) {
        add('本月估算', fmtUsd(cr.month_spend_usd) + '（不封顶）');
      }
      if (cr && cr.on_budget_exceeded && cr.monthly_budget_usd != null) {
        add('超限策略', cr.on_budget_exceeded === 'fail' ? '直接失败' : '继续排队');
      }
      if (host.last_seen) add('最近活动', fmtAgo(host.last_seen));
    } else {
      add('OS', host.os || '–');
      add('版本', host.version ? 'v' + host.version : '–');
      add('心跳', fmtAgo(host.last_seen));
    }
    if (group) add('分组', group);
    if (host.worker && (!host.on_demand || (host.running || []).length)) add('Worker', host.worker);
    if (!host.on_demand || (host.running || []).length) {
      if (sys.disk_free_gb != null) {
        const runs = sys.disk_runs_gb != null
          ? ' / runs ' + (sys.disk_runs_partial ? '≥' : '') + sys.disk_runs_gb + 'G'
          : '';
        add('磁盘', '余 ' + sys.disk_free_gb + 'G' + runs);
      }
      if (sys.mem_free_gb != null) add('内存', sys.mem_free_gb + ' / ' + (sys.mem_total_gb || '?') + 'G');
      if (sys.load1 != null && sys.load1 !== '') add('Load', String(sys.load1));
    }
    if ((host.locks || []).length) add('锁', host.locks.join(', '), true);
    if ((host.labels || []).length) add('标签', host.labels.join(', '), true);
    if (host.note) add('备注', host.note, true);
    if (!rows.length) add('状态', info.shortLabel);
    return rows;
  }

  function hostTagsHtml(host, group, inModal) {
    const info = hostStatusInfo(host);
    const tags = [];
    if (group) tags.push('<span class="tag">' + esc(group) + '</span>');
    if (host.on_demand && (inModal || !info.paused)) tags.push('<span class="tag">按需</span>');
    if (info.paused) tags.push('<span class="tag ' + esc(info.tagCls) + '">' + esc(info.tag) + '</span>');
    else if (!host.online) tags.push('<span class="tag tag-bad">离线</span>');
    else if (host.disk_low) tags.push('<span class="tag tag-bad">盘紧</span>');
    else if (host.draining) tags.push('<span class="tag tag-warn">排空</span>');
    if (info.paused && host.draining) tags.push('<span class="tag tag-warn">排空</span>');
    if (host.queue) tags.push('<span class="tag tag-warn">排 ' + esc(host.queue) + '</span>');
    if ((host.locks || []).length) tags.push('<span class="tag tag-run">锁 ' + esc(host.locks.length) + '</span>');
    return tags.join('');
  }

  function hostSlotRowsHtml(host, maxRows) {
    const slotNames = Object.keys(host.slots || {});
    if (!slotNames.length) return '<div class="kv-k">无槽位</div>';
    const shown = maxRows ? slotNames.slice(0, maxRows) : slotNames;
    return shown.map(function (sName) {
      const lim = host.slots[sName];
      const used = (host.used || {})[sName] || 0;
      const rowCls = lim > 0 && used >= lim ? ' is-full' : (used > 0 ? ' is-active' : '');
      return '<div class="slot-row' + rowCls + '">' +
        '<span class="slot-name" title="' + esc(sName) + '">' + esc(sName) + '</span>' +
        '<span class="slot-cells">' + slotCellsHtml(used, lim) + '</span>' +
        '<span class="slot-frac num">' + esc(used) + '/' + esc(lim) + '</span>' +
        '</div>';
    }).join('');
  }

  function hostRunItemHtml(j) {
    // 时长不写在这里：这段 HTML 同时是签名，带上它就每 3 秒重建一次按钮。
    const summary = jobSummary(j);
    return '<button type="button" class="host-run-btn" data-open-job="' + esc(j.id) + '" title="' +
      esc(j.id + (summary ? ' · ' + summary : '')) + '">' +
      '<span class="host-run-id">' + esc(compactId(j.id)) + '</span>' +
      '<span class="host-run-proj">' + esc(j.project || '') + '</span>' +
      '<span class="host-run-lbl">' + esc(summary) + '</span>' +
      '<span class="host-run-dur num" data-live-start="' + esc(j.started || '') + '">' +
        (j.started ? '' : '–') + '</span>' +
      '</button>';
  }

  function buildHostBay(name) {
    const el = document.createElement('article');
    el.className = 'host-bay';
    el.dataset.host = name;
    el.innerHTML =
      '<div class="host-main">' +
        '<div class="host-head">' +
          '<i class="host-led" aria-hidden="true"></i>' +
          '<span class="host-name"></span>' +
          '<span class="host-tags"></span>' +
        '</div>' +
        '<div class="slot-rows"></div>' +
        '<div class="host-runs"></div>' +
      '</div>' +
      '<button type="button" class="host-foot-btn" data-open-host="' + esc(name) + '">' +
        '<span class="host-foot-sum"></span>' +
        '<span class="host-foot-more"><span class="host-foot-lbl">详情</span><span class="fold-caret" aria-hidden="true"></span></span>' +
      '</button>';
    return el;
  }

  function renderHostModal(hostName) {
    const dlg = $('host-modal');
    if (!dlg || !hostName || !app.lastState) return;
    const hosts = app.lastState.hosts || [];
    const host = hosts.find(function (h) { return h.name === hostName; });
    if (!host) {
      closeHostModal();
      return;
    }
    const groups = app.lastState.groups || {};
    let group = '';
    Object.keys(groups).forEach(function (g) {
      if ((groups[g] || []).indexOf(host.name) >= 0) group = g;
    });

    const info = hostStatusInfo(host);
    const stCls = hostStateClass(host);
    const led = $('hm-led');
    led.className = 'host-led ' + (
      stCls === 'state-run' ? 'modal-led-run' :
      (stCls === 'state-warn' || stCls === 'state-paused') ? 'modal-led-warn' :
      stCls === 'state-disabled' ? 'modal-led-muted' :
      (stCls === 'state-bad' || stCls === 'state-offline') ? 'modal-led-bad' : 'modal-led-ok'
    );
    setText($('hm-title'), host.name);
    $('hm-tags').innerHTML = hostTagsHtml(host, group, true);

    const runs = host.running || [];
    const queuedForHost = (app.lastState.queued || []).filter(function (j) {
      return j.host === host.name || (j.targets || []).indexOf(host.name) >= 0;
    });
    const sys = host.system || {};

    function block(key, cls, html, after) {
      const banner = cls.indexOf('banner') === 0;
      return {
        key: key,
        sig: cls + '|' + html,
        make: function () {
          const el = document.createElement(banner ? 'div' : 'section');
          if (banner) el.style.marginTop = '0';
          return el;
        },
        fill: function (el) { el.className = cls; el.innerHTML = html; if (after) after(el); },
      };
    }

    const blocks = [];
    const odNotice = onDemandNoticeText(host);
    if (odNotice) {
      blocks.push(block('notice',
        'banner ' + (info.bannerTone === 'muted' ? 'banner-alert is-muted' : 'banner-alert is-warn'),
        '<span class="tag ' + esc(info.tagCls || 'tag-warn') + '">' + esc(info.tag || info.shortLabel) + '</span>' +
        '<span class="alert-item">' + esc(odNotice) + '</span>'));
    }
    if (host.disk_low && sys.disk_reason) {
      blocks.push(block('disk', 'banner banner-alert',
        '<span class="tag tag-bad">盘紧</span><span class="alert-item">' + esc(sys.disk_reason) + '</span>'));
    }

    blocks.push(block('slots', 'modal-sec',
      '<div class="modal-sec-head"><span>槽位</span><span class="mono">' +
        esc(Object.keys(host.slots || {}).length) + ' 组</span></div>' +
      '<div class="slot-rows" style="margin-top:0">' + hostSlotRowsHtml(host, 0) + '</div>'));

    blocks.push(block('runs', 'modal-sec',
      '<div class="modal-sec-head"><span>运行中</span><span class="mono">' + esc(runs.length) + '</span></div>' +
      (runs.length
        ? '<div class="modal-runs">' + runs.map(hostRunItemHtml).join('') + '</div>'
        : '<div class="kv-k">无运行中任务</div>')));

    if (queuedForHost.length) {
      // 已等时长同样不进签名：按任务号记下起点，建好之后填进去。
      const since = {};
      queuedForHost.forEach(function (j) { since[j.id] = liveSince(j.queued_seconds); });
      blocks.push(block('queued', 'modal-sec',
        '<div class="modal-sec-head"><span>排队中</span><span class="mono">' + esc(queuedForHost.length) + '</span></div>' +
        '<div class="modal-runs">' + queuedForHost.map(function (j) {
          const summary = jobSummary(j);
          return '<button type="button" class="host-run-btn" style="border-left-color:var(--warn)" data-open-job="' +
            esc(j.id) + '" title="' + esc(j.id + (summary ? ' · ' + summary : '')) + '">' +
            '<span class="host-run-id" style="color:var(--warn)">' + esc(compactId(j.id)) + '</span>' +
            '<span class="host-run-proj">' + esc(j.project || '') + '</span>' +
            '<span class="host-run-lbl">' + esc(summary) + '</span>' +
            '<span class="host-run-dur num" data-wait-for="' + esc(j.id) + '"></span>' +
            '</button>';
        }).join('') + '</div>',
        function (el) {
          el.querySelectorAll('[data-wait-for]').forEach(function (span) {
            span.dataset.liveStart = since[span.dataset.waitFor] || '';
          });
        }));
    }

    // 遥测的外框不变，里面按行更新：心跳时间每次都在变，别的行不该跟着动。
    blocks.push(block('telemetry', 'modal-sec',
      '<div class="modal-sec-head"><span>' + (host.on_demand ? '主机信息' : '系统遥测') + '</span><span class="mono">' +
        esc(info.shortLabel) + '</span></div>' +
      '<div class="modal-kv-grid"></div>'));

    const body = $('hm-body');
    patchKeyed(body, blocks);
    patchKv(body.querySelector('[data-key="telemetry"] .modal-kv-grid'), hostTelemetryRows(host, group));
  }

  function openHostModal(hostName) {
    const dlg = $('host-modal');
    if (!dlg || !hostName) return;
    app.openHostModal = hostName;
    renderHostModal(hostName);
    // 主机已不在状态里：renderHostModal 关掉了弹窗，别带着上一台的内容再打开。
    if (app.openHostModal !== hostName) return;
    if (!dlg.open) {
      if (typeof dlg.showModal === 'function') dlg.showModal();
      else dlg.setAttribute('open', '');
    }
  }

  function closeHostModal() {
    const dlg = $('host-modal');
    app.openHostModal = null;
    if (dlg && dlg.open) {
      if (typeof dlg.close === 'function') dlg.close();
      else dlg.removeAttribute('open');
    }
  }

  function patchHosts(hosts, groups) {
    const box = $('hosts');
    if (!box) return;
    const membership = {};
    Object.keys(groups || {}).forEach(function (g) {
      (groups[g] || []).forEach(function (m) { membership[m] = g; });
    });
    const online = hosts.filter(function (h) { return h.online; }).length;
    setText($('hosts-meta'), online + '/' + hosts.length + ' 可用');

    if (!hosts.length) {
      box.classList.add('is-empty');
      box.innerHTML = '<div class="empty-line">暂无主机</div>';
      return;
    }
    box.classList.remove('is-empty');
    if (box.querySelector('.empty-line, .skel-line')) box.innerHTML = '';

    const existing = new Map();
    Array.from(box.children).forEach(function (el) {
      if (el.dataset.host) existing.set(el.dataset.host, el);
    });

    hosts.forEach(function (host) {
      let card = existing.get(host.name);
      if (!card) {
        card = buildHostBay(host.name);
        box.appendChild(card);
      } else {
        existing.delete(host.name);
      }

      const info = hostStatusInfo(host);
      const stCls = hostStateClass(host);
      card.className = 'host-bay ' + stCls;
      setText(card.querySelector('.host-name'), host.name);

      const tagsSig = hostTagsHtml(host, membership[host.name], false);
      const tagsEl = card.querySelector('.host-tags');
      if (tagsEl.dataset.sig !== tagsSig) {
        tagsEl.innerHTML = tagsSig;
        tagsEl.dataset.sig = tagsSig;
      }

      const slotNames = Object.keys(host.slots || {});
      const extraSlots = Math.max(0, slotNames.length - 2);
      const slotHtml = hostSlotRowsHtml(host, 2);
      const slotEl = card.querySelector('.slot-rows');
      if (slotEl.dataset.sig !== slotHtml) {
        slotEl.innerHTML = slotHtml;
        slotEl.dataset.sig = slotHtml;
      }

      const runs = host.running || [];
      let runsHtml;
      if (runs.length) {
        const extraRuns = runs.length - 1;
        runsHtml = hostRunItemHtml(runs[0]) +
          (extraRuns > 0
            ? '<button type="button" class="host-run-more" data-open-host="' + esc(host.name) +
              '" title="查看全部 ' + esc(runs.length) + ' 个运行中任务">+' + esc(extraRuns) + '</button>'
            : '');
      } else {
        const idleCls = info.bannerTone === 'warn' ? ' is-warn' : (info.bannerTone === 'muted' ? ' is-muted' : '');
        runsHtml = '<div class="host-idle-line' + idleCls + '" title="' + esc(info.idleText) + '">' +
          '<span class="host-idle-line-txt">' + esc(info.idleText) + '</span></div>';
      }
      const runsEl = card.querySelector('.host-runs');
      if (runsEl.dataset.sig !== runsHtml) {
        runsEl.innerHTML = runsHtml;
        runsEl.dataset.sig = runsHtml;
        tickDurations(runsEl);
      }

      setText(card.querySelector('.host-foot-sum'), hostSummaryLine(host));
      const moreLbl = extraSlots > 0
        ? '+' + extraSlots + ' 槽位'
        : (runs.length > 1 ? '全部 ' + runs.length : '详情');
      setText(card.querySelector('.host-foot-lbl'), moreLbl);
    });

    existing.forEach(function (el) { el.remove(); });
    if (app.openHostModal) renderHostModal(app.openHostModal);
  }

  /* ----------------------------------------------------------- slot matrix */
  function patchSlotMatrix(hosts) {
    const box = $('slot-matrix');
    if (!box) return;
    const totals = {};
    let onlineHosts = 0, locks = 0;
    (hosts || []).forEach(function (h) {
      if (h.online) onlineHosts++;
      locks += (h.locks || []).length;
      if (!h.online) return;
      Object.keys(h.slots || {}).forEach(function (name) {
        if (!totals[name]) totals[name] = { used: 0, limit: 0 };
        totals[name].limit += Number(h.slots[name]) || 0;
        totals[name].used += Number((h.used || {})[name]) || 0;
      });
    });
    const names = Object.keys(totals).sort();
    if (!names.length) {
      box.innerHTML = '<div class="feed-empty" style="padding:2px 0">无可用槽位</div>';
      return;
    }
    const rows = names.map(function (name) {
      const t = totals[name];
      const full = t.limit > 0 && t.used >= t.limit;
      const count = Math.min(t.limit, 24);
      const lit = t.limit <= 24 ? Math.min(t.used, t.limit) : Math.round(t.used / t.limit * 24);
      let cells = '';
      for (let i = 0; i < count; i++) {
        cells += '<i class="cell' + (i < lit ? (full ? ' full' : ' on') : '') + '"></i>';
      }
      return '<div class="matrix-row">' +
        '<div class="matrix-row-head"><span class="slot-name">' + esc(name) + '</span>' +
        '<span class="num" style="color:' + (full ? 'var(--warn)' : (t.used ? 'var(--run)' : 'var(--ink-3)')) + '">' +
        esc(t.used) + '/' + esc(t.limit) + '</span></div>' +
        '<div class="matrix-cells">' + cells + '</div>' +
        '</div>';
    }).join('');
    box.innerHTML = rows +
      '<div class="matrix-foot"><span>可用 ' + esc(onlineHosts) + '/' + esc((hosts || []).length) + '</span>' +
      '<span>活跃锁 ' + esc(locks) + '</span></div>';
  }

  /* ---------------------------------------------------------- queue & jobs */
  function queueRowCells(job) {
    const open = app.openJobId === job.id;
    const q = job.queue || {};
    const ahead = job.ahead == null ? '–' : '前 ' + job.ahead;
    return '<td class="c-id"><button type="button" class="id-btn" aria-expanded="' + (open ? 'true' : 'false') +
      '" title="' + esc(job.id) + '"><i class="id-caret" aria-hidden="true"></i>' + esc(compactId(job.id)) + '</button>' +
      '<div class="mob-st">' + statusBadge('queued') + '</div></td>' +
      '<td class="c-proj">' + esc(job.project) + '</td>' +
      '<td class="c-host">' + esc(job.host) + ' · ' + esc(job.slot) + '</td>' +
      '<td class="c-ref">' + refLinkHtml(job.issue_url, 'Issue') + '</td>' +
      '<td class="c-ref">' + refLinkHtml(job.pr_url, 'PR') + '</td>' +
      '<td class="c-desc">' + jobDescNoteHtml(job) + '</td>' +
      '<td class="c-wait num"><span data-live-start="' + liveSince(job.queued_seconds) + '">' +
        esc(fmtDur(job.queued_seconds)) + '</span> · ' + esc(ahead) + '</td>' +
      '<td class="c-est num">' + esc(fmtEst(q.wait_seconds)) + '</td>' +
      '<td class="c-est num">' + esc(fmtEst(q.runtime_seconds)) + '</td>';
  }

  function jobRowCells(job) {
    const open = app.openJobId === job.id;
    const dur = job.started ? ((job.finished || Date.now() / 1000) - job.started) : null;
    const liveAttr = (job.status === 'running' && job.started) ? ' data-live-start="' + esc(job.started) + '"' : '';
    const dirtyTag = job.dirty ? ' <span class="tag tag-warn">dirty</span>' : '';
    return '<td class="c-id"><button type="button" class="id-btn" aria-expanded="' + (open ? 'true' : 'false') +
      '" title="' + esc(job.id) + '"><i class="id-caret" aria-hidden="true"></i>' + esc(compactId(job.id)) + '</button>' +
      '<div class="mob-st">' + statusBadge(job.status, job.exit_code) + '</div></td>' +
      '<td class="c-status">' + statusBadge(job.status, job.exit_code) + '</td>' +
      '<td class="c-proj">' + esc(job.project) + dirtyTag + '</td>' +
      '<td class="c-host">' + esc(job.host) + ' · ' + esc(job.slot) + '</td>' +
      '<td class="c-ref">' + refLinkHtml(job.issue_url, 'Issue') + '</td>' +
      '<td class="c-ref">' + refLinkHtml(job.pr_url, 'PR') + '</td>' +
      '<td class="c-desc">' + jobDescNoteHtml(job) + '</td>' +
      '<td class="c-dur num"' + liveAttr + '>' + esc(fmtDur(dur)) + '</td>';
  }

  function mountTable(box, heads) {
    let table = box.querySelector('table.tbl');
    if (table) return table.querySelector('tbody');
    box.innerHTML = '<div class="tbl-wrap"><table class="tbl"><thead><tr>' +
      heads.map(function (h) { return '<th class="' + h[1] + '">' + esc(h[0]) + '</th>'; }).join('') +
      '</tr></thead><tbody></tbody></table></div>';
    return box.querySelector('tbody');
  }

  function mkTr(html) {
    const tpl = document.createElement('template');
    tpl.innerHTML = '<tr>' + html + '</tr>';
    return tpl.content.firstElementChild;
  }

  // 行签名变了时只换内容变了的格子。排队行的预计等待每次刷新都在变，
  // 整行重建的话任务号按钮也跟着换掉，按下鼠标后刚好赶上刷新的点击会落空。
  function patchCells(tr, html) {
    const fresh = Array.from(mkTr(html).children);
    if (fresh.length !== tr.children.length) {
      tr.replaceChildren.apply(tr, fresh);
      return;
    }
    fresh.forEach(function (td, i) {
      const cur = tr.children[i];
      if (cur.outerHTML !== td.outerHTML) tr.replaceChild(td, cur);
    });
  }

  function patchTableRows(tbody, list, sigFn, cellsFn, colSpan) {
    const existing = new Map();
    let drawerTr = null;
    Array.from(tbody.children).forEach(function (tr) {
      if (tr.classList.contains('drawer-row')) {
        drawerTr = tr;
      } else if (tr.dataset.key) {
        existing.set(tr.dataset.key, tr);
      }
    });

    const wantedIds = new Set(list.map(function (j) { return j.id; }));
    const drawerBelongsHere = app.openJobId && wantedIds.has(app.openJobId);
    if (drawerTr && (!drawerBelongsHere || drawerTr.dataset.forJob !== app.openJobId)) {
      drawerTr.remove();
      drawerTr = null;
    }

    let cursor = tbody.firstElementChild;
    list.forEach(function (job) {
      const sig = sigFn(job) + '|' + (app.openJobId === job.id ? '1' : '0');
      let tr = existing.get(job.id);
      if (tr) {
        if (tr !== cursor) tbody.insertBefore(tr, cursor);
        cursor = tr.nextElementSibling;
        existing.delete(job.id);
        if (tr.dataset.sig !== sig) {
          const prevSt = tr.dataset.status;
          patchCells(tr, cellsFn(job));
          tr.dataset.sig = sig;
          tr.dataset.status = job.status || '';
          tr.classList.toggle('is-open', app.openJobId === job.id);
          if (prevSt && prevSt !== job.status && !REDUCED.matches) {
            tr.classList.remove('row-flash');
            void tr.offsetWidth;
            tr.classList.add('row-flash');
          }
        }
      } else {
        tr = mkTr(cellsFn(job));
        tr.className = 'job-row' + (app.openJobId === job.id ? ' is-open' : '');
        tr.dataset.key = job.id;
        tr.dataset.sig = sig;
        tr.dataset.status = job.status || '';
        if (cursor) tbody.insertBefore(tr, cursor); else tbody.appendChild(tr);
        cursor = tr.nextElementSibling;
      }

      if (drawerBelongsHere && job.id === app.openJobId) {
        if (!drawerTr) {
          drawerTr = document.createElement('tr');
          drawerTr.className = 'drawer-row';
          drawerTr.dataset.forJob = job.id;
          const td = document.createElement('td');
          td.colSpan = colSpan;
          td.appendChild(ensureDrawerElement(job));
          drawerTr.appendChild(td);
        }
        if (tr.nextElementSibling !== drawerTr) {
          tbody.insertBefore(drawerTr, tr.nextElementSibling);
        }
        cursor = drawerTr.nextElementSibling;
      }
    });

    existing.forEach(function (tr) { tr.remove(); });
  }

  const QUEUE_HEADS = [
    ['任务号', 'c-id'], ['项目', 'c-proj'], ['主机 / 槽位', 'c-host'],
    ['Issue', 'c-ref'], ['PR', 'c-ref'], ['说明 / 备注', 'c-desc'],
    ['已等 / 排位', 'c-wait'], ['预计等待', 'c-est'], ['预计耗时', 'c-est'],
  ];
  const JOBS_HEADS = [
    ['任务号', 'c-id'], ['状态', 'c-status'], ['项目', 'c-proj'],
    ['主机 / 槽位', 'c-host'], ['Issue', 'c-ref'], ['PR', 'c-ref'],
    ['说明 / 备注', 'c-desc'], ['耗时', 'c-dur'],
  ];

  function queueSig(j) {
    // 已等时长不在里面：它每次都变，由 tickDurations 原地更新。
    const q = j.queue || {};
    return [j.id, j.project, j.host, j.slot, j.ahead,
      q.wait_seconds, q.runtime_seconds, j.issue_url, j.pr_url,
      j.description, j.note, j.label].join('|');
  }

  function jobSig(j) {
    return [j.id, j.status, j.exit_code, j.project, j.dirty ? 1 : 0,
      j.host, j.slot, j.issue_url, j.pr_url, j.description, j.note,
      j.label, j.started, j.finished].join('|');
  }

  function filterJobs(jobs) {
    const q = app.filterQuery.trim().toLowerCase();
    return (jobs || []).filter(function (j) {
      if (j.status === 'queued') return false;
      if (app.filterStatus === 'running' && j.status !== 'running') return false;
      if (app.filterStatus === 'failed' && !isFailure(j.status) && j.status !== 'cancelled') return false;
      if (app.filterStatus === 'succeeded' && j.status !== 'succeeded') return false;
      if (!q) return true;
      const hay = [j.id, j.project, j.host, j.slot,
        j.issue_url, extractRefNumber(j.issue_url),
        j.pr_url, extractRefNumber(j.pr_url),
        j.description, j.note, j.label, j.submitter, j.agent].join(' ').toLowerCase();
      return hay.indexOf(q) >= 0;
    });
  }

  function patchQueue(queued) {
    const box = $('queue');
    setText($('queue-meta'), String(queued.length));
    if (!queued.length) {
      box.innerHTML = '<div class="empty-line">排队 · 0</div>';
      return;
    }
    const tbody = mountTable(box, QUEUE_HEADS);
    patchTableRows(tbody, queued, queueSig, queueRowCells, QUEUE_HEADS.length);
  }

  function patchJobs(jobs) {
    const box = $('jobs');
    const nonQueued = (jobs || []).filter(function (j) { return j.status !== 'queued'; });
    const filtered = filterJobs(nonQueued);
    setText($('jobs-meta'), filtered.length === nonQueued.length
      ? String(nonQueued.length)
      : filtered.length + ' / ' + nonQueued.length);
    setText($('foot-count'), '显示 ' + filtered.length + '/' + nonQueued.length + ' 条');

    if (!nonQueued.length) {
      box.innerHTML = '<div class="empty-line">暂无任务</div>';
      return;
    }
    if (!filtered.length) {
      box.innerHTML = '<div class="empty-line">无匹配任务</div>';
      return;
    }
    const tbody = mountTable(box, JOBS_HEADS);
    patchTableRows(tbody, filtered, jobSig, jobRowCells, JOBS_HEADS.length);
  }

  /* --------------------------------------------------- inline job drawer */
  let drawerNode = null;

  function ensureDrawerElement(seedJob) {
    if (drawerNode && drawerNode.dataset.jobId === app.openJobId) {
      return drawerNode;
    }
    const el = document.createElement('div');
    el.className = 'job-drawer';
    el.dataset.jobId = app.openJobId || '';
    el.dataset.status = (seedJob && seedJob.status) || '';
    el.innerHTML =
      '<div class="drawer-head">' +
        '<div class="drawer-id-group">' +
          '<span class="drawer-id" data-role="id"></span>' +
          '<button type="button" class="btn btn-xs" data-act="copy">复制</button>' +
          '<span data-role="badge"></span>' +
          '<div class="steps" data-role="steps"></div>' +
        '</div>' +
        '<div class="drawer-actions" data-role="actions"></div>' +
      '</div>' +
      '<div class="drawer-folds">' +
        '<details class="fold" data-fold="log" open>' +
          '<summary><span class="fold-caret" aria-hidden="true"></span><span>日志</span>' +
            '<span class="fold-sum-meta" data-role="log-meta">0 B</span></summary>' +
          '<div class="fold-body is-term">' +
            '<div class="term-head">' +
              '<span data-role="term-title">tail</span>' +
              '<button type="button" class="btn btn-xs" data-act="log-bottom">滚底</button>' +
            '</div>' +
            '<pre class="log" data-role="log"></pre>' +
          '</div>' +
        '</details>' +
        '<details class="fold" data-fold="meta">' +
          '<summary><span class="fold-caret" aria-hidden="true"></span><span>参数与命令</span>' +
            '<span class="fold-sum-meta" data-role="meta-sum"></span></summary>' +
          '<div class="fold-body"><div class="meta-grid" data-role="meta"></div></div>' +
        '</details>' +
        '<details class="fold" data-fold="chart">' +
          '<summary><span class="fold-caret" aria-hidden="true"></span><span>资源采样</span>' +
            '<span class="fold-sum-meta" data-role="chart-sum">0</span></summary>' +
          '<div class="fold-body">' +
            '<div class="chart-wrap"><svg class="chart-svg" data-role="chart" viewBox="0 0 600 164" role="img" aria-label="资源采样曲线"></svg></div>' +
            '<div class="chart-legend" data-role="legend"></div>' +
          '</div>' +
        '</details>' +
        '<details class="fold" data-fold="extra">' +
          '<summary><span class="fold-caret" aria-hidden="true"></span><span>产物与通知</span>' +
            '<span class="fold-sum-meta" data-role="extra-sum">无</span></summary>' +
          '<div class="fold-body">' +
            '<div class="sub-sec-title">产物</div>' +
            '<div class="sub-list" data-role="artifacts"></div>' +
            '<div class="sub-sec-title">通知</div>' +
            '<div class="sub-list" data-role="webhooks"></div>' +
          '</div>' +
        '</details>' +
      '</div>';

    el.addEventListener('click', onDrawerClick);
    const chartFold = el.querySelector('details[data-fold="chart"]');
    if (chartFold) {
      chartFold.addEventListener('toggle', function () {
        if (chartFold.open) renderChart(el);
      });
    }
    drawerNode = el;
    if (seedJob) patchDrawerContent(el, seedJob);
    return el;
  }

  function renderStepsHtml(job) {
    const labels = ['提交', '排队', '运行', '结束'];
    let done = 0, active = -1, bad = -1;
    if (job.status === 'queued') { done = 1; active = 1; }
    else if (job.status === 'running') { done = 2; active = 2; }
    else if (job.status === 'succeeded') { done = 4; }
    else if (isFailure(job.status) || job.status === 'cancelled') {
      if (job.started) { done = 3; bad = 3; } else { done = 1; bad = 1; }
    } else { done = 1; active = 1; }
    return labels.map(function (lbl, i) {
      let cls = 'step-item';
      if (i === bad) cls += ' bad';
      else if (i < done) cls += ' done';
      if (i === active) cls += ' active';
      return '<span class="' + cls + '"><i class="step-dot" aria-hidden="true"></i>' + esc(lbl) + '</span>' +
        (i < labels.length - 1 ? '<i class="step-sep" aria-hidden="true"></i>' : '');
    }).join('');
  }

  function kvRow(k, vHtml, wide) {
    return { k: k, html: vHtml, wide: !!wide };
  }

  function renderDrawerActions(el, job) {
    const box = el.querySelector('[data-role="actions"]');
    if (!box) return;
    const parts = [];
    if (detail.cancelMsg) {
      parts.push('<span class="inline-msg">' + esc(detail.cancelMsg) + '</span>');
    }
    if (!isTerminal(job.status)) {
      parts.push('<button type="button" class="btn btn-xs" data-act="follow" aria-pressed="' +
        (detail.follow ? 'true' : 'false') + '">自动刷新：' + (detail.follow ? '开' : '关') + '</button>');
      if (!job.cancel_requested) {
        if (detail.cancelStage === 'confirm') {
          parts.push('<span class="cancel-confirm">' +
            '<button type="button" class="btn btn-xs btn-danger-solid" data-act="cancel-confirm">确认取消</button>' +
            '<button type="button" class="btn btn-xs" data-act="cancel-back">返回</button>' +
            '</span>');
        } else if (detail.cancelStage === 'busy') {
          parts.push('<button type="button" class="btn btn-xs btn-danger" disabled>取消中…</button>');
        } else {
          parts.push('<button type="button" class="btn btn-xs btn-danger" data-act="cancel-ask">取消任务</button>');
        }
      } else {
        parts.push('<span class="tag tag-warn">取消中</span>');
      }
    }
    parts.push('<button type="button" class="btn btn-xs" data-act="close">收起</button>');
    const html = parts.join('');
    if (box.dataset.sig !== html) {
      box.innerHTML = html;
      box.dataset.sig = html;
    }
  }

  function renderWebhooks(box, deliveries) {
    if (!box) return;
    if (!deliveries || !deliveries.length) {
      box.innerHTML = '<div class="kv-k">无通知</div>';
      return;
    }
    const chipCls = { delivered: 'tag-ok', failed: 'tag-bad', pending: 'tag-run' };
    box.innerHTML = deliveries.map(function (d) {
      const evs = (d.events || []).map(function (e) {
        const meta = '尝试 ' + (e.attempts || 0) +
          (e.last_status ? ' · HTTP ' + e.last_status : '') +
          (e.last_error ? ' · ' + e.last_error : '');
        return '<span class="tag ' + (chipCls[e.status] || '') + '">' + esc(e.event) + ' · ' +
          esc(e.status) + '</span> ' + esc(meta);
      }).join('<br>');
      return '<div class="sub-row"><div class="sub-main">' +
        '<span class="sub-name" title="' + esc(d.url) + '">' + esc(d.url) + '</span>' +
        '<span class="sub-meta">' + (evs || '–') + '</span></div></div>';
    }).join('');
  }

  function renderArtifacts(box, list, jobId) {
    if (!box) return;
    if (!list || !list.length) {
      box.innerHTML = '<div class="kv-k">无产物</div>';
      return;
    }
    box.innerHTML = list.map(function (a) {
      const st = detail.dlMsg[a.name] || '';
      return '<div class="sub-row">' +
        '<div class="sub-main">' +
          '<span class="sub-name" title="' + esc(a.name) + '">' + esc(a.name) + '</span>' +
          '<span class="sub-meta">' + esc(fmtBytes(a.size)) + ' · ' + esc((a.sha256 || '').slice(0, 12)) + '</span>' +
        '</div>' +
        (st ? '<span class="inline-msg">' + esc(st) + '</span>' : '') +
        '<button type="button" class="btn btn-xs" data-act="dl" data-job="' + esc(jobId) +
        '" data-name="' + esc(a.name) + '">下载</button></div>';
    }).join('');
  }

  function patchDrawerContent(el, job) {
    if (!el || !job) return;
    el.dataset.status = job.status || '';
    setText(el.querySelector('[data-role="id"]'), job.id);
    const copyBtn = el.querySelector('[data-act="copy"]');
    if (copyBtn) setText(copyBtn, detail.copyDone ? '已复制' : '复制');

    const badgeEl = el.querySelector('[data-role="badge"]');
    const badgeHtml = statusBadge(job.status, job.exit_code);
    if (badgeEl.dataset.sig !== badgeHtml) {
      badgeEl.innerHTML = badgeHtml;
      badgeEl.dataset.sig = badgeHtml;
    }
    const stepsEl = el.querySelector('[data-role="steps"]');
    const stepsHtml = renderStepsHtml(job);
    if (stepsEl.dataset.sig !== stepsHtml) {
      stepsEl.innerHTML = stepsHtml;
      stepsEl.dataset.sig = stepsHtml;
    }
    renderDrawerActions(el, job);
    setText(el.querySelector('[data-role="term-title"]'),
      job.id + (job.status === 'running' && detail.follow ? ' · tail -f' : ' · tail'));

    const dur = job.started ? ((job.finished || Date.now() / 1000) - job.started) : null;
    const sumBits = [];
    if (job.sha) sumBits.push(job.sha.slice(0, 9));
    if (job.dirty) sumBits.push('dirty');
    if (job.cpu_total_sec) sumBits.push((job.cpu_total_sec || 0).toFixed(1) + 's CPU');
    if (job.mem_peak) sumBits.push(fmtBytes(job.mem_peak));
    setText(el.querySelector('[data-role="meta-sum"]'), sumBits.join(' · ') || '–');

    const rows = [];
    rows.push(kvRow('项目', esc(job.project || '–')));
    rows.push(kvRow('主机 / 槽位', esc(job.host || '–') + ' / ' + esc(job.slot || '–')));
    rows.push(kvRow('提交人', esc(job.submitter || '–') +
      (job.agent ? ' <span class="tag">' + esc(job.agent) + '</span>' : '')));
    rows.push(kvRow('锁', esc(((job.locks_display || job.locks || []).join(', ')) || '–')));
    rows.push(kvRow('Issue', drawerRefHtml(job.issue_url), Boolean(job.issue_url)));
    rows.push(kvRow('PR', drawerRefHtml(job.pr_url), Boolean(job.pr_url)));
    rows.push(kvRow('任务说明', esc(job.description || '–'),
      Boolean(job.description && job.description.length > 24)));
    rows.push(kvRow('备注', esc(job.note || '–'),
      Boolean(job.note && job.note.length > 24)));
    if (job.label && job.label !== job.note) {
      rows.push(kvRow('旧标签', esc(job.label)));
    }
    rows.push(kvRow('SHA', esc(job.sha || '–') +
      (job.dirty ? ' <span class="tag tag-warn">dirty</span>' : ''), true));

    let baseText = '–';
    if (job.base_ref || job.base_ref_sha) {
      baseText = esc(job.base_ref || '(no ref)') + ' = ' + esc((job.base_ref_sha || '–').slice(0, 12)) +
        (job.base_sha && job.dirty ? ' <span class="tag">baseline ' +
          esc((job.base_sha || '–').slice(0, 12)) + '</span>' : '');
    }
    rows.push(kvRow('基线', baseText, true));
    if (job.status === 'queued') {
      rows.push(kvRow('排位', esc(fmtDur(job.queued_seconds)) + ' · 前 ' +
        (job.ahead == null ? '–' : job.ahead)));
      rows.push(kvRow('预计等待', esc(fmtEst((job.queue || {}).wait_seconds))));
      rows.push(kvRow('预计耗时', esc(fmtEst((job.queue || {}).runtime_seconds))));
    }
    if (job.hold_seconds) rows.push(kvRow('租约', esc(fmtDur(job.hold_seconds))));
    rows.push(kvRow('创建', esc(fmtTime(job.created))));
    rows.push(kvRow('开始', esc(fmtTime(job.started))));
    rows.push(kvRow('耗时', esc(fmtDur(dur))));
    rows.push(kvRow('超时', esc(fmtDur(job.timeout))));
    if (job.exit_code != null) rows.push(kvRow('退出码', esc(job.exit_code)));
    rows.push(kvRow('CPU', (job.cpu_total_sec || 0).toFixed(2) + 's / ' +
      (job.cpu_peak_cores || 0).toFixed(2) + 'c'));
    rows.push(kvRow('内存峰值', esc(fmtBytes(job.mem_peak))));
    rows.push(kvRow('命令', '<div class="meta-cmd">' +
      esc((job.cmd || []).join(' ') || '–') + '</div>', true));
    if (job.requeue_note) rows.push(kvRow('放回队列', esc(job.requeue_note), true));
    if (job.error) rows.push(kvRow('错误', '<span style="color:var(--bad)">' + esc(job.error) + '</span>', true));

    patchKv(el.querySelector('[data-role="meta"]'), rows);

    const arts = job.artifacts || [];
    const hooks = job.webhook_deliveries || [];
    const extraBits = [];
    if (arts.length) extraBits.push('产物 ' + arts.length);
    if (hooks.length) extraBits.push('通知 ' + hooks.length);
    setText(el.querySelector('[data-role="extra-sum"]'), extraBits.join(' · ') || '无');

    const artEl = el.querySelector('[data-role="artifacts"]');
    const artSig = JSON.stringify(arts) + JSON.stringify(detail.dlMsg);
    if (artEl.dataset.sig !== artSig) {
      renderArtifacts(artEl, arts, job.id);
      artEl.dataset.sig = artSig;
    }

    const hookEl = el.querySelector('[data-role="webhooks"]');
    const hookSig = JSON.stringify(hooks);
    if (hookEl.dataset.sig !== hookSig) {
      renderWebhooks(hookEl, hooks);
      hookEl.dataset.sig = hookSig;
    }
  }

  function renderChart(el) {
    if (!el) return;
    const svg = el.querySelector('[data-role="chart"]');
    const legend = el.querySelector('[data-role="legend"]');
    const sum = el.querySelector('[data-role="chart-sum"]');
    const list = detail.samples || [];
    setText(sum, list.length ? list.length + ' 采样' : '暂无');
    if (!svg) return;
    const W = Math.max(260, Math.round(svg.clientWidth || 600));
    const H = 164;
    const T = 12, B = 24, L = W < 440 ? 44 : 54, R = W < 440 ? 38 : 48;
    svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);

    if (list.length < 2) {
      svg.innerHTML = '<text x="' + Math.round(W / 2) + '" y="' + Math.round(H / 2) +
        '" text-anchor="middle" fill="var(--ink-3)" font-family="var(--mono)" font-size="11.5">暂无采样</text>';
      setText(legend, '');
      return;
    }

    const innerW = W - L - R, innerH = H - T - B;
    const n = list.length;
    const t0 = list[0].ts, t1 = list[n - 1].ts;
    const span = Math.max(1, t1 - t0);
    const memMax = Math.max.apply(null, list.map(function (s) {
      return Math.max(s.mem_peak || 0, s.mem_current || 0);
    }).concat([1]));
    const cpuMax = Math.max.apply(null, list.map(function (s) {
      return s.cpu_usec || 0;
    }).concat([1]));

    const xf = function (s) { return L + innerW * Math.min(1, Math.max(0, (s.ts - t0) / span)); };
    const ym = function (v) { return T + innerH * (1 - (v || 0) / memMax); };
    const yc = function (v) { return T + innerH * (1 - (v || 0) / cpuMax); };
    const path = function (key, yf) {
      return list.map(function (s, i) {
        return (i ? 'L' : 'M') + xf(s).toFixed(1) + ',' + yf(s[key]).toFixed(1);
      }).join(' ');
    };

    const memPath = path('mem_peak', ym);
    const curPath = path('mem_current', ym);
    const cpuPath = path('cpu_usec', yc);

    let grid = '';
    for (let i = 0; i <= 3; i++) {
      const yy = (T + innerH * i / 3).toFixed(1);
      grid += '<line x1="' + L + '" y1="' + yy + '" x2="' + (W - R) + '" y2="' + yy +
        '" stroke="var(--line)" stroke-width="1" stroke-dasharray="' + (i === 3 ? 'none' : '2 3') + '"/>';
      grid += '<text x="' + (L - 7) + '" y="' + (Number(yy) + 3.5) + '" text-anchor="end"' +
        ' font-family="var(--mono)" font-size="9.5" fill="var(--ink-3)">' +
        esc(fmtBytes(memMax * (1 - i / 3))) + '</text>';
      grid += '<text x="' + (W - R + 7) + '" y="' + (Number(yy) + 3.5) + '" text-anchor="start"' +
        ' font-family="var(--mono)" font-size="9.5" fill="var(--ink-3)">' +
        esc((cpuMax * (1 - i / 3) / 1e6).toFixed(1)) + 's</text>';
    }
    const ticks = W < 440 ? 2 : 4;
    for (let i = 0; i <= ticks; i++) {
      const s = list[Math.round((n - 1) * i / Math.max(1, ticks))];
      grid += '<text x="' + xf(s).toFixed(1) + '" y="' + (H - 6) + '" text-anchor="middle"' +
        ' font-family="var(--mono)" font-size="9.5" fill="var(--ink-3)">' +
        esc(fmtDur(s.ts - t0)) + '</text>';
    }

    const last = list[n - 1];
    const memArea = memPath + ' L' + xf(last).toFixed(1) + ',' + (T + innerH) +
      ' L' + xf(list[0]).toFixed(1) + ',' + (T + innerH) + ' Z';
    svg.innerHTML = grid +
      '<path d="' + memArea + '" fill="var(--run)" fill-opacity="0.10" stroke="none"/>' +
      '<path d="' + memPath + '" fill="none" stroke="var(--run)" stroke-width="1.8" stroke-linejoin="round"/>' +
      '<path d="' + curPath + '" fill="none" stroke="var(--ok)" stroke-width="1.3" stroke-dasharray="4 3"/>' +
      '<path d="' + cpuPath + '" fill="none" stroke="var(--warn)" stroke-width="1.5" stroke-linejoin="round"/>' +
      '<circle cx="' + xf(last).toFixed(1) + '" cy="' + ym(last.mem_peak || 0).toFixed(1) + '" r="3" fill="var(--run)"/>' +
      '<circle cx="' + xf(last).toFixed(1) + '" cy="' + yc(last.cpu_usec || 0).toFixed(1) + '" r="3" fill="var(--warn)"/>';

    legend.innerHTML =
      '<span class="lg-item"><i class="lg-sw" style="background:var(--run)"></i>峰值 ' + esc(fmtBytes(last.mem_peak)) + '</span>' +
      '<span class="lg-item"><i class="lg-sw" style="background:var(--ok)"></i>当前 ' + esc(fmtBytes(last.mem_current)) + '</span>' +
      '<span class="lg-item"><i class="lg-sw" style="background:var(--warn)"></i>CPU ' + esc((last.cpu_usec / 1e6).toFixed(1)) + 's</span>' +
      '<span class="lg-item" style="color:var(--ink-3)">' + esc(fmtDur(span)) + '</span>';
  }

  function downloadArtifact(jobId, name) {
    detail.dlMsg[name] = '下载中…';
    if (drawerNode && detail.job) patchDrawerContent(drawerNode, detail.job);
    api('/api/jobs/' + encodeURIComponent(jobId) + '/artifacts/' + encodeURIComponent(name))
      .then(function (r) { return r.blob(); })
      .then(function (blob) {
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = name.split('/').pop();
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(function () { URL.revokeObjectURL(url); }, 10000);
        delete detail.dlMsg[name];
        if (drawerNode && detail.job) patchDrawerContent(drawerNode, detail.job);
      })
      .catch(function () {
        detail.dlMsg[name] = '下载失败';
        if (drawerNode && detail.job) patchDrawerContent(drawerNode, detail.job);
      });
  }

  function onDrawerClick(event) {
    const btn = event.target.closest ? event.target.closest('[data-act]') : null;
    if (!btn) return;
    const act = btn.dataset.act;
    if (act === 'close') {
      closeJob();
    } else if (act === 'copy') {
      if (!app.openJobId) return;
      const done = function () {
        detail.copyDone = true;
        if (drawerNode && detail.job) patchDrawerContent(drawerNode, detail.job);
        clearTimeout(detail.copyTimer);
        detail.copyTimer = setTimeout(function () {
          detail.copyDone = false;
          if (drawerNode && detail.job) patchDrawerContent(drawerNode, detail.job);
        }, 1400);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(app.openJobId).then(done).catch(done);
      } else { done(); }
    } else if (act === 'follow') {
      detail.follow = !detail.follow;
      if (drawerNode && detail.job) patchDrawerContent(drawerNode, detail.job);
      if (detail.follow) refreshDetail(true);
    } else if (act === 'log-bottom') {
      const pre = drawerNode && drawerNode.querySelector('[data-role="log"]');
      if (pre) pre.scrollTop = pre.scrollHeight;
    } else if (act === 'cancel-ask') {
      detail.cancelStage = 'confirm';
      detail.cancelMsg = '';
      if (drawerNode && detail.job) renderDrawerActions(drawerNode, detail.job);
    } else if (act === 'cancel-back') {
      detail.cancelStage = 'idle';
      detail.cancelMsg = '';
      if (drawerNode && detail.job) renderDrawerActions(drawerNode, detail.job);
    } else if (act === 'cancel-confirm') {
      if (!app.openJobId) return;
      detail.cancelStage = 'busy';
      detail.cancelMsg = '';
      if (drawerNode && detail.job) renderDrawerActions(drawerNode, detail.job);
      api('/api/jobs/' + encodeURIComponent(app.openJobId) + '/cancel', { method: 'POST' })
        .then(function () {
          detail.cancelStage = 'idle';
          refreshDetail(true);
          refreshState();
        })
        .catch(function (err) {
          detail.cancelStage = 'idle';
          detail.cancelMsg = '取消失败 (' + (err && err.message || 'error') + ')';
          if (drawerNode && detail.job) renderDrawerActions(drawerNode, detail.job);
        });
    } else if (act === 'dl') {
      downloadArtifact(btn.dataset.job, btn.dataset.name);
    }
  }

  function loadLogs(jobId) {
    // 同一个面板同一时刻只拉一份日志：两份并发请求带的是同一个 offset，
    // 回来会把同一段追加两遍。
    const gen = detail.gen;
    if (detail.logGen === gen) return Promise.resolve();
    detail.logGen = gen;
    return api('/api/jobs/' + encodeURIComponent(jobId) + '/logs?offset=' + detail.logOffset)
      .then(function (r) {
        const next = r.headers.get('X-Calltable-Next');
        return r.text().then(function (text) {
          if (gen !== detail.gen) return;
          if (text) {
            detail.logText += text;
            if (detail.logText.length > 200000) detail.logText = detail.logText.slice(-200000);
            const pre = drawerNode && drawerNode.querySelector('[data-role="log"]');
            if (pre) {
              const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 28;
              pre.textContent = detail.logText;
              if (atBottom) pre.scrollTop = pre.scrollHeight;
            }
          }
          if (drawerNode) {
            setText(drawerNode.querySelector('[data-role="log-meta"]'),
              detail.logText.length ? fmtBytes(detail.logText.length) : '0 B');
          }
          if (next) detail.logOffset = parseInt(next, 10);
        });
      }).catch(function () {})
      .then(function () { if (detail.logGen === gen) detail.logGen = -1; });
  }

  function refreshDetail(forceLog) {
    const jobId = app.openJobId;
    // 只挡同一个面板的重入。上一个任务的请求还没回来时点开另一个任务，
    // 这一次不能跳过：已结束的任务不在轮询里，跳过就再也不会拉它的详情和日志。
    const gen = detail.gen;
    if (!jobId || detail.busyGen === gen) return;
    detail.busyGen = gen;
    api('/api/jobs/' + encodeURIComponent(jobId))
      .then(function (r) { return r.json(); })
      .then(function (job) {
        if (gen !== detail.gen) return;
        detail.missing = false;
        detail.job = job;
        const el = ensureDrawerElement(job);
        patchDrawerContent(el, job);
        mountPinnedIfNeeded(job);
        if (forceLog || detail.follow || detail.logOffset === 0) loadLogs(job.id);
        return api('/api/jobs/' + encodeURIComponent(job.id) + '/samples')
          .then(function (r) { return r.json(); })
          .then(function (payload) {
            if (gen !== detail.gen) return;
            detail.samples = (payload.samples || payload || []).filter(function (s) { return s && s.ts != null; });
            if (drawerNode) renderChart(drawerNode);
          });
      })
      .catch(function (err) {
        const msg = String(err && err.message || '');
        if (msg.indexOf('404') === 0 && gen === detail.gen) {
          detail.missing = true;
          renderMissingPinned(jobId);
        }
      })
      .then(function () { if (detail.busyGen === gen) detail.busyGen = -1; });
  }

  function renderMissingPinned(jobId) {
    const slot = $('pinned-slot');
    if (!slot) return;
    slot.hidden = false;
    slot.innerHTML = '<div class="banner banner-alert is-warn" style="margin-top:0">' +
      '<span class="alert-item">未找到任务 <code>' + esc(jobId) + '</code></span>' +
      '<button type="button" class="btn btn-xs" style="margin-left:auto" id="pinned-close">关闭</button></div>';
    const closeBtn = $('pinned-close');
    if (closeBtn) closeBtn.addEventListener('click', closeJob);
  }

  function mountPinnedIfNeeded(job) {
    const slot = $('pinned-slot');
    if (!slot) return;
    if (!app.openJobId) {
      slot.hidden = true;
      slot.innerHTML = '';
      return;
    }
    const inTable = !!document.querySelector('tr.drawer-row[data-for-job="' + CSS.escape(app.openJobId) + '"]');
    if (inTable) {
      slot.hidden = true;
      return;
    }
    if (detail.missing) {
      renderMissingPinned(app.openJobId);
      return;
    }
    slot.hidden = false;
    const card = slot.querySelector('.pinned-card');
    const el = ensureDrawerElement(job || { id: app.openJobId, status: '' });
    if (!card) {
      slot.innerHTML = '<div class="pinned-card"></div>';
      slot.firstElementChild.appendChild(el);
    } else if (el.parentElement !== card) {
      card.innerHTML = '';
      card.appendChild(el);
    }
  }

  function findKnownJob(jobId) {
    if (!app.lastState) return null;
    const lists = [app.lastState.queued || [], app.lastState.running || [], app.lastState.jobs || []];
    for (let i = 0; i < lists.length; i++) {
      for (let j = 0; j < lists[i].length; j++) {
        if (lists[i][j].id === jobId) return lists[i][j];
      }
    }
    return null;
  }

  function openJob(jobId, opts) {
    opts = opts || {};
    if (!jobId) return closeJob();
    if (app.openJobId === jobId && opts.toggle) return closeJob();

    if (app.openJobId !== jobId) {
      app.openJobId = jobId;
      detail.gen += 1;
      detail.id = jobId;
      detail.job = findKnownJob(jobId);
      detail.missing = false;
      detail.follow = true;
      detail.logOffset = 0;
      detail.logText = '';
      detail.samples = [];
      detail.cancelStage = 'idle';
      detail.cancelMsg = '';
      detail.dlMsg = {};
      drawerNode = null;
    }

    if (!opts.fromHash) {
      const targetHash = '#/job/' + encodeURIComponent(jobId);
      if (location.hash !== targetHash) {
        try { history.replaceState(null, '', targetHash); } catch (e) { location.hash = targetHash; }
      }
    }

    if (app.lastState) {
      patchQueue(app.lastState.queued || []);
      patchJobs(app.lastState.jobs || []);
    }
    mountPinnedIfNeeded(detail.job);
    refreshDetail(true);

    if (opts.scroll) {
      requestAnimationFrame(function () {
        const target = document.querySelector('tr.job-row[data-key="' + CSS.escape(jobId) + '"]') ||
          $('pinned-slot');
        if (target && target.scrollIntoView) {
          target.scrollIntoView({ behavior: REDUCED.matches ? 'auto' : 'smooth', block: 'center' });
        }
      });
    }
  }

  function closeJob(fromHash) {
    app.openJobId = null;
    detail.gen += 1;
    detail.id = null;
    detail.job = null;
    detail.missing = false;
    drawerNode = null;
    const slot = $('pinned-slot');
    if (slot) { slot.hidden = true; slot.innerHTML = ''; }
    if (!fromHash && location.hash && location.hash !== '#/') {
      try { history.replaceState(null, '', '#/'); } catch (e) { location.hash = '#/'; }
    }
    if (app.lastState) {
      patchQueue(app.lastState.queued || []);
      patchJobs(app.lastState.jobs || []);
    }
  }

  function focusHost(hostName) {
    const el = document.querySelector('.host-bay[data-host="' + CSS.escape(hostName) + '"]');
    if (!el) return;
    el.scrollIntoView({ behavior: REDUCED.matches ? 'auto' : 'smooth', block: 'center' });
    el.classList.add('flash');
    setTimeout(function () { el.classList.remove('flash'); }, 900);
  }

  /* ------------------------------------------------------------- main poll */
  function refreshState() {
    if (app.pollBusy) return;
    app.pollBusy = true;
    api('/api/state?day_start=' + dayStart())
      .then(function (r) { return r.json(); })
      .then(function (state) {
        app.hadData = true;
        app.lastState = state;
        setConn('online', '在线');
        setText($('hub-eyebrow'), state.version ? 'HUB v' + state.version : 'HUB');
        setText($('foot-ver'), state.version ? 'hub v' + state.version : 'hub');
        setText($('foot-updated'), fmtClock(new Date()));
        patchKpis(state);
        patchAlerts(state, '');
        patchHosts(state.hosts || [], state.groups || {});
        patchSlotMatrix(state.hosts || []);
        patchQueue(state.queued || []);
        patchJobs(state.jobs || []);
        diffFeedFromState(state);
        if (app.openJobId) mountPinnedIfNeeded(detail.job || findKnownJob(app.openJobId));
        if (app.sse === 'idle') startSSE();
      })
      .catch(function (err) {
        const msg = String(err && err.message || '');
        if (msg === 'unauthorized') {
          patchAlerts(null, '');
          if (!app.hadData) {
            const hb = $('hosts');
            hb.classList.add('is-empty');
            hb.innerHTML = '<div class="empty-line">–</div>';
            $('queue').innerHTML = '<div class="empty-line">排队 · –</div>';
            $('jobs').innerHTML = '<div class="empty-line">–</div>';
            $('feed').innerHTML = '<div class="feed-empty">–</div>';
            $('slot-matrix').innerHTML = '<div class="feed-empty" style="padding:2px 0">–</div>';
          }
        } else {
          setConn('offline', '离线');
          patchAlerts(app.lastState, '无法连接 hub');
          if (!app.hadData) {
            const hb = $('hosts');
            hb.classList.add('is-empty');
            hb.innerHTML = '<div class="empty-line">无法连接 hub</div>';
            $('queue').innerHTML = '<div class="empty-line">排队 · –</div>';
            $('jobs').innerHTML = '<div class="empty-line">无法连接 hub</div>';
          }
        }
      })
      .then(function () { app.pollBusy = false; });
  }

  // 每秒都在变的时长不写进 HTML（那样签名每次都不同，整块跟着重建），
  // 只留起点，由这里原地改文字。刚插入的节点传 root 立刻填一次。
  function tickDurations(root) {
    const nowSec = Date.now() / 1000;
    (root || document).querySelectorAll('[data-live-start]').forEach(function (el) {
      const s = Number(el.dataset.liveStart);
      if (s > 0) setText(el, fmtDur(nowSec - s));
    });
  }

  // 已经等了 seconds 秒的起点，按本机时钟算：之后由 tickDurations 接着走。
  function liveSince(seconds) {
    return (Date.now() / 1000 - (Number(seconds) || 0)).toFixed(0);
  }

  // 按 key 更新一组子节点：只有签名变了的那一个才重建，其余原样留着。
  // 整块 innerHTML 的话，心跳时间、耗时每 3 秒变一次，里面的按钮跟着全部重建，
  // 键盘焦点和选中的文字都保不住，正好落在重建瞬间的点击也会落空。
  // items: [{ key, sig, make(), fill(el) }]
  function patchKeyed(box, items) {
    const have = new Map();
    Array.from(box.children).forEach(function (el) {
      if (el.dataset.key != null) have.set(el.dataset.key, el); else el.remove();
    });
    let cursor = box.firstElementChild;
    items.forEach(function (item) {
      let el = have.get(item.key);
      if (el) have.delete(item.key);
      else { el = item.make(); el.dataset.key = item.key; }
      if (el !== cursor) box.insertBefore(el, cursor);
      cursor = el.nextElementSibling;
      if (el.dataset.sig !== item.sig) {
        item.fill(el);
        el.dataset.sig = item.sig;
        tickDurations(el);
      }
    });
    have.forEach(function (el) { el.remove(); });
  }

  // 键值栏：rows 是 [{ k, html, wide }]，按标签对行。
  function patchKv(box, rows) {
    patchKeyed(box, rows.map(function (row) {
      return {
        key: row.k,
        sig: (row.wide ? 'w|' : '|') + row.html,
        make: function () {
          const el = document.createElement('div');
          el.innerHTML = '<span class="kv-k"></span><span class="kv-v"></span>';
          setText(el.firstChild, row.k);
          return el;
        },
        fill: function (el) {
          el.className = 'kv' + (row.wide ? ' wide' : '');
          el.lastChild.innerHTML = row.html;
        },
      };
    }));
  }

  function applyHash() {
    const hash = location.hash || '';
    const m = hash.match(/^#\/job\/(.+)$/);
    let jobId = '';
    if (m) {
      // 手改或被截断的地址（#/job/%）解码会抛 URIError；这里在 boot() 里先于
      // 第一次拉状态执行，抛出去页面就一直停在骨架屏。当作没指定任务。
      try { jobId = decodeURIComponent(m[1]); } catch (e) { jobId = ''; }
    }
    if (jobId) {
      openJob(jobId, { fromHash: true, scroll: true });
    } else if (app.openJobId) {
      closeJob(true);
    }
  }

  /* ------------------------------------------------------------------ boot */
  function boot() {
    takeTokenFromAddress();
    applyTheme(currentThemePref());
    try {
      applyRail(localStorage.getItem('calltable_rail') !== 'collapsed');
    } catch (e) { applyRail(true); }

    const monitor = safeHttpUrl(BOOT.beszel, location.href);
    if (monitor) {
      const b = $('beszel');
      if (b) { b.href = monitor; b.hidden = false; }
    }

    $('hosts').innerHTML = '<div class="skel-line"></div>';
    $('queue').innerHTML = '<div class="skel-line"></div>';
    $('jobs').innerHTML = '<div class="skel-line"></div>';

    $('theme-btn').addEventListener('click', cycleTheme);
    $('rail-btn').addEventListener('click', function () {
      const ws = $('workspace');
      applyRail(ws.dataset.rail !== 'open');
    });
    $('token-btn').addEventListener('click', function () {
      const box = $('tokenbox');
      if (box.hidden) showTokenBox(true); else hideTokenBox();
    });
    $('token-close').addEventListener('click', hideTokenBox);
    $('tokenbox').addEventListener('submit', function (e) {
      e.preventDefault();
      rememberToken(($('tokeninput').value || '').trim());
      location.reload();
    });

    const dlg = $('host-modal');
    if (dlg) {
      $('hm-close').addEventListener('click', closeHostModal);
      dlg.addEventListener('close', function () { app.openHostModal = null; });
      dlg.addEventListener('click', function (e) {
        if (e.target === dlg) closeHostModal();
      });
    }

    $('status-filter').addEventListener('click', function (e) {
      const btn = e.target.closest ? e.target.closest('[data-filter]') : null;
      if (!btn) return;
      app.filterStatus = btn.dataset.filter;
      Array.from($('status-filter').children).forEach(function (b) {
        b.setAttribute('aria-selected', b === btn ? 'true' : 'false');
      });
      if (app.lastState) patchJobs(app.lastState.jobs || []);
      if (app.openJobId) mountPinnedIfNeeded(detail.job || findKnownJob(app.openJobId));
    });

    const filterInput = $('job-filter');
    filterInput.addEventListener('input', function () {
      app.filterQuery = filterInput.value || '';
      if (app.lastState) patchJobs(app.lastState.jobs || []);
      if (app.openJobId) mountPinnedIfNeeded(detail.job || findKnownJob(app.openJobId));
    });
    filterInput.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && filterInput.value) {
        filterInput.value = '';
        app.filterQuery = '';
        if (app.lastState) patchJobs(app.lastState.jobs || []);
      }
    });

    $('feed-clear').addEventListener('click', function () {
      app.feed = [];
      renderFeed();
    });

    document.addEventListener('click', function (e) {
      const openBtn = e.target.closest ? e.target.closest('[data-open-job]') : null;
      if (openBtn) {
        closeHostModal();
        openJob(openBtn.dataset.openJob, { scroll: true });
        return;
      }
      const openHostBtn = e.target.closest ? e.target.closest('[data-open-host]') : null;
      if (openHostBtn) {
        openHostModal(openHostBtn.dataset.openHost);
        return;
      }
      const hostBtn = e.target.closest ? e.target.closest('[data-focus-host]') : null;
      if (hostBtn) {
        focusHost(hostBtn.dataset.focusHost);
        openHostModal(hostBtn.dataset.focusHost);
        return;
      }
      const hostBay = e.target.closest ? e.target.closest('.host-bay[data-host]') : null;
      if (hostBay && !e.target.closest('a, button, input, select')) {
        openHostModal(hostBay.dataset.host);
        return;
      }
      const tr = e.target.closest ? e.target.closest('tr.job-row') : null;
      if (tr) {
        if (e.target.closest('a, input, select')) return;
        const id = tr.dataset.key;
        if (id) openJob(id, { toggle: true });
      }
    });

    document.addEventListener('keydown', function (e) {
      const dlg = $('host-modal');
      if (e.key === 'Escape' && (!dlg || !dlg.open) && app.openJobId && document.activeElement !== filterInput) {
        closeJob();
      }
    });

    window.addEventListener('hashchange', applyHash);
    window.addEventListener('resize', function () {
      if (drawerNode && drawerNode.querySelector('details[data-fold="chart"][open]')) {
        renderChart(drawerNode);
      }
    });
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) {
        stopSSE();
      } else {
        refreshState();
        if (app.openJobId && detail.follow) refreshDetail(false);
        startSSE();
      }
    });

    applyHash();
    refreshState();
    app.pollTimer = setInterval(function () {
      if (document.hidden) return;
      refreshState();
      if (app.openJobId && detail.follow && (!detail.job || !isTerminal(detail.job.status))) {
        refreshDetail(false);
      }
    }, 3000);
    setInterval(function () {
      if (!document.hidden) tickDurations();
    }, 1000);
  }

  boot();
})();
