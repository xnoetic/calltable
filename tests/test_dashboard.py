"""单页看板（/）：页面拼装、token 安全注入、打包清单、/hall 302 重定向与 /api/state 字段契约。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import threading
import tomllib
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from calltable.dashboard import ASSETS, PAGE, render_page
from calltable.hub import Handler, Hub, HubServer
from tests.helpers import make_config

TOKEN = "dash-token"
ROOT = Path(__file__).resolve().parents[1]
ASSET_NAMES = ("index.html", "dashboard.css", "dashboard.js")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class DashboardPageTests(unittest.TestCase):
    def test_page_inlines_every_asset(self):
        page = render_page("tok", "https://beszel.example")
        for leftover in ("__TOKEN__", "__BESZEL__",
                         "/*__DASHBOARD_CSS__*/", "/*__DASHBOARD_JS__*/"):
            self.assertNotIn(leftover, page)
        self.assertIn('token: "tok"', page)
        self.assertIn('beszel: "https://beszel.example"', page)
        # 三段脚本：首屏防闪烁主题初始化、启动参数、页面逻辑。
        self.assertEqual(page.count("</script>"), 3)
        self.assertIn("/api/state", page)
        self.assertIn("/api/events", page)

    def test_token_cannot_break_out_of_script(self):
        page = render_page('x</script><script>alert(1)</script>')
        self.assertEqual(page.count("</script>"), 3)
        self.assertNotIn("<script>alert(1)", page)
        self.assertIn(r"x\u003c/script>", page)

    def test_beszel_url_cannot_break_out_of_script(self):
        page = render_page("tok", 'https://b.example/</script><script>alert(2)</script>')
        self.assertEqual(page.count("</script>"), 3)
        self.assertNotIn("<script>alert(2)", page)

    def test_placeholder_text_inside_a_value_is_not_expanded(self):
        # token 和监控地址来自配置，里面的占位符文本只能原样进 JSON 字符串：
        # 不能把 CSS / JS 再内联一份，也不能把另一个启动参数填进去。
        script = (ASSETS / "dashboard.js").read_text(encoding="utf-8")
        style = (ASSETS / "dashboard.css").read_text(encoding="utf-8")
        page = render_page("a/*__DASHBOARD_JS__*/b__BESZEL__c",
                           "https://b.example/__TOKEN__/*__DASHBOARD_CSS__*/")
        self.assertEqual(page.count(script), 1)
        self.assertEqual(page.count(style), 1)
        self.assertIn('token: "a/*__DASHBOARD_JS__*/b__BESZEL__c"', page)
        self.assertIn(
            'beszel: "https://b.example/__TOKEN__/*__DASHBOARD_CSS__*/"', page)

    def test_page_constant_keeps_the_boot_placeholders(self):
        self.assertIn("token: __TOKEN__, beszel: __BESZEL__", PAGE)
        self.assertNotIn("/*__DASHBOARD_JS__*/", PAGE)
        self.assertNotIn("/*__DASHBOARD_CSS__*/", PAGE)
        self.assertEqual(
            render_page("tok", "https://b.example"),
            PAGE.replace("__TOKEN__", '"tok"')
                .replace("__BESZEL__", '"https://b.example"'))

    def test_page_loads_nothing_from_other_origins(self):
        page = render_page("")
        urls = set(re.findall(r"""https?://[^\s'"<>)]+""", page))
        # 唯一的绝对地址是 favicon 内联 SVG 的 XML 命名空间。
        self.assertEqual(urls, {"http://www.w3.org/2000/svg"})
        for tag in ('<link rel="stylesheet"', "<script src", "@import", "<img "):
            self.assertNotIn(tag, page)

    def test_page_supports_light_dark_and_reduced_motion(self):
        self.assertIn('data-theme="dark"', PAGE)
        self.assertIn("prefers-color-scheme: dark", PAGE)
        self.assertIn("prefers-reduced-motion", PAGE)
        self.assertIn('id="host-modal"', PAGE)
        self.assertIn('lang="zh-CN"', PAGE)

    def test_page_contains_no_product_intro_copy(self):
        for phrase in ("验证任务队列", "取号 · 排队 · 叫号", "叫号大屏",
                       "用 CLI 提交第一个任务", "会自动注册到这里"):
            self.assertNotIn(phrase, PAGE)

    def test_assets_are_packaged(self):
        for name in ASSET_NAMES:
            self.assertTrue((ASSETS / name).is_file(), name)
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        data = project["tool"]["setuptools"]["package-data"]["calltable"]
        self.assertIn("dashboard_assets/*", data)
        self.assertNotIn("hall_assets/*", data)

    @unittest.skipUnless(shutil.which("node"), "node 不在 PATH 上")
    def test_script_parses(self):
        proc = subprocess.run([shutil.which("node"), "--check", str(ASSETS / "dashboard.js")],
                              capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)


def _js_block(source: str, head: str) -> str:
    """取出以 ``head`` 开头的那一段（函数或对象字面量），到配对的右花括号为止。"""
    start = source.index(head)
    depth = 0
    for index in range(source.index("{", start), len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
    raise AssertionError(f"unbalanced block: {head}")


_DETAIL_HARNESS = r"""
const requests = [];
const pending = [];
function api(path) {
  requests.push(path);
  return new Promise(function (resolve) { pending.push(resolve); });
}
function reply(index, body, next) {
  // 该发的请求没发出去时不在这里崩：让后面的断言去说清楚少了哪一个。
  if (!pending[index]) return;
  pending[index]({
    json: function () { return Promise.resolve(body); },
    text: function () { return Promise.resolve(body); },
    headers: { get: function () { return next === undefined ? null : String(next); } },
  });
}
function flush() { return new Promise(function (resolve) { setTimeout(resolve, 0); }); }
const app = { openJobId: null, lastState: null };
const location = { hash: '' };
const history = { replaceState: function () {} };
let drawerNode = null;
function $() { return null; }
function findKnownJob(id) { return { id: id, status: 'succeeded' }; }
function ensureDrawerElement() { return {}; }
function requestAnimationFrame() {}
function patchQueue() {}
function patchJobs() {}
function mountPinnedIfNeeded() {}
function patchDrawerContent() {}
function renderChart() {}
function renderMissingPinned() {}
function setText() {}
function fmtBytes(size) { return String(size); }
/*__BLOCKS__*/
(async function () {
  const out = {};
  // 一：上一个任务的详情还没回来，就点开另一个已结束的任务。
  openJob('job-a');
  openJob('job-b');
  out.onSwitch = requests.slice();
  reply(0, { id: 'job-a', status: 'running' });
  await flush();
  out.afterLateAnswer = requests.slice();
  out.shownAfterLateAnswer = detail.job && detail.job.id;
  reply(1, { id: 'job-b', status: 'succeeded' });
  await flush();
  out.afterOwnAnswer = requests.slice();

  // 二：日志那一份还在路上，下一轮刷新又到了。
  closeJob();
  requests.length = 0;
  pending.length = 0;
  openJob('job-c');
  reply(0, { id: 'job-c', status: 'running' });
  await flush();
  reply(2, { samples: [] });
  await flush();
  refreshDetail(false);
  reply(3, { id: 'job-c', status: 'running' });
  await flush();
  out.logRequests = requests.filter(function (path) { return path.indexOf('/logs') >= 0; });
  reply(1, 'hello\n', 6);
  await flush();
  out.logText = detail.logText;
  out.logOffset = detail.logOffset;

  // 三：地址里的任务号解不出来。
  closeJob();
  location.hash = '#/job/%';
  out.badHashThrew = false;
  try { applyHash(); } catch (err) { out.badHashThrew = true; }
  out.badHashOpened = app.openJobId;
  location.hash = '#/job/job%2Dd';
  applyHash();
  out.goodHashOpened = app.openJobId;
  console.log(JSON.stringify(out));
})().catch(function (err) { console.error(err); process.exit(1); });
"""


@unittest.skipUnless(shutil.which("node"), "node 不在 PATH 上")
class DashboardDetailBehaviourTests(unittest.TestCase):
    """用 node 直接跑页面脚本里管任务详情的几个函数（接口和 DOM 用桩顶替）。"""

    @classmethod
    def setUpClass(cls):
        source = (ASSETS / "dashboard.js").read_text(encoding="utf-8")
        blocks = [_js_block(source, "const detail = {") + ";"]
        blocks += [_js_block(source, f"function {name}(") for name in (
            "loadLogs", "refreshDetail", "openJob", "closeJob", "applyHash")]
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "harness.js"
            script.write_text(
                _DETAIL_HARNESS.replace("/*__BLOCKS__*/", "\n".join(blocks)),
                encoding="utf-8")
            proc = subprocess.run([shutil.which("node"), str(script)],
                                  capture_output=True, text=True,
                                  encoding="utf-8", timeout=60)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr)
        cls.out = json.loads(proc.stdout)

    def test_switching_jobs_does_not_wait_for_the_previous_request(self):
        # 已结束的任务不在 3 秒轮询里：这一次被跳过，它的详情、日志就再也不会拉。
        self.assertEqual(self.out["onSwitch"],
                         ["/api/jobs/job-a", "/api/jobs/job-b"])
        self.assertEqual(self.out["afterOwnAnswer"][2:], [
            "/api/jobs/job-b/logs?offset=0", "/api/jobs/job-b/samples"])

    def test_late_answer_for_the_previous_job_is_dropped(self):
        self.assertEqual(self.out["afterLateAnswer"],
                         ["/api/jobs/job-a", "/api/jobs/job-b"])
        self.assertEqual(self.out["shownAfterLateAnswer"], "job-b")

    def test_log_chunk_is_not_requested_twice_while_in_flight(self):
        # 两份并发请求带同一个 offset，回来会把同一段日志追加两遍。
        self.assertEqual(self.out["logRequests"],
                         ["/api/jobs/job-c/logs?offset=0"])
        self.assertEqual(self.out["logText"], "hello\n")
        self.assertEqual(self.out["logOffset"], 6)

    def test_undecodable_job_hash_is_ignored(self):
        # applyHash 在 boot() 里先于第一次拉状态执行，抛出去页面就停在骨架屏。
        self.assertFalse(self.out["badHashThrew"])
        self.assertIsNone(self.out["badHashOpened"])
        self.assertEqual(self.out["goodHashOpened"], "job-d")


_HOST_STATUS_HARNESS = r"""
function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}
function fmtAgo(ts) { return ts ? '1m 前' : '从未'; }
function fmtDur(s) { return Math.round(s) + 's'; }
function countToday() { return 0; }
function setText(el, v) { if (el) el.textContent = String(v); }
function makeEl() {
  return {
    textContent: '', innerHTML: '', hidden: false,
    dataset: {},
    parentElement: { dataset: {} },
    classList: {
      classes: new Set(),
      toggle: function (name, on) { if (on) this.classes.add(name); else this.classes.delete(name); },
    },
  };
}
const nodes = {
  'kpi-running': makeEl(),
  'kpi-queued': makeEl(),
  'kpi-hosts': makeEl(),
  'kpi-today': makeEl(),
  'alertbar': makeEl(),
};
function $(id) { return nodes[id] || null; }
/*__BLOCKS__*/
const now = Date.now() / 1000;
const hReady = { name: 'cloudrun', on_demand: true, online: true, status: 'ready',
  slots: { light: 4 }, used: {}, running: [], locks: [],
  cloudrun: { month_spend_usd: 15.2, monthly_budget_usd: 120, on_budget_exceeded: 'queue' } };
const hBudget = { name: 'cloudrun', on_demand: true, online: false, status: 'over_budget',
  slots: { light: 4 }, used: {}, running: [], locks: [], system: { disk_free_gb: 2.1 },
  cloudrun: { month_spend_usd: 120.26, monthly_budget_usd: 120, on_budget_exceeded: 'queue' } };
const hBudgetFail = { name: 'cloudrun', on_demand: true, online: false, status: 'over_budget',
  slots: { light: 4 }, used: {}, running: [{ id: 'job-1' }], locks: [],
  cloudrun: { month_spend_usd: 120.26, monthly_budget_usd: 120, on_budget_exceeded: 'fail' } };
const hCool = { name: 'cloudrun', on_demand: true, online: false, status: 'cooling_down',
  slots: { light: 4 }, used: {}, running: [], locks: [],
  cloudrun: { month_spend_usd: 5, monthly_budget_usd: 120, cooldown_until: now + 120, cooldown_reason: 'quota' } };
const hDisabled = { name: 'cloudrun', on_demand: true, online: false, status: 'disabled',
  slots: { light: 4 }, used: {}, running: [], locks: [] };
const hLegacy = { name: 'cloudrun', on_demand: true, online: true,
  slots: { light: 4 }, used: {}, running: [], locks: [] };
const hStaticOn = { name: 'devpc', online: true, slots: { light: 4 }, used: {}, running: [], locks: [] };
const hStaticOff = { name: 'aliyun', online: false, slots: { light: 2 }, used: {}, running: [], locks: [] };

const out = {
  classes: {
    ready: hostStateClass(hReady),
    over_budget: hostStateClass(hBudget),
    over_budget_running: hostStateClass(hBudgetFail),
    cooling_down: hostStateClass(hCool),
    disabled: hostStateClass(hDisabled),
    legacy: hostStateClass(hLegacy),
    static_off: hostStateClass(hStaticOff),
  },
  tags: {
    ready_card: hostTagsHtml(hReady, 'burst', false),
    budget_card: hostTagsHtml(hBudget, 'burst', false),
    budget_modal: hostTagsHtml(hBudget, 'burst', true),
    cool_card: hostTagsHtml(hCool, 'burst', false),
    disabled_card: hostTagsHtml(hDisabled, 'burst', false),
  },
  summaries: {
    budget: hostSummaryLine(hBudget),
    legacy: hostSummaryLine(hLegacy),
  },
  telemetry: {
    budget: hostTelemetryHtml(hBudget, 'burst'),
  },
  notices: {
    budget_queue: onDemandNoticeText(hBudget),
    budget_fail: onDemandNoticeText(hBudgetFail),
    cool: onDemandNoticeText(hCool),
    disabled: onDemandNoticeText(hDisabled),
  },
};

patchKpis({ hosts: [hStaticOn, hBudget], running: [], queued: [], jobs: [] });
out.kpiToneOverBudgetOnly = nodes['kpi-hosts'].parentElement.dataset.tone;
out.kpiTextOverBudgetOnly = nodes['kpi-hosts'].textContent;

patchKpis({ hosts: [hStaticOn, hStaticOff, hBudget], running: [], queued: [], jobs: [] });
out.kpiToneWithStaticOff = nodes['kpi-hosts'].parentElement.dataset.tone;

patchAlerts({ hosts: [hStaticOn, hBudget] }, '');
out.alertOverBudget = {
  hidden: nodes.alertbar.hidden,
  isWarn: nodes.alertbar.classList.classes.has('is-warn'),
  html: nodes.alertbar.innerHTML,
};

patchAlerts({ hosts: [hStaticOn, hDisabled] }, '');
out.alertDisabledOnly = { hidden: nodes.alertbar.hidden, html: nodes.alertbar.innerHTML };

console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node 不在 PATH 上")
class DashboardHostStatusBehaviourTests(unittest.TestCase):
    """用 node 直接跑看板的按需主机状态逻辑，防止回归成红色「离线」。"""

    @classmethod
    def setUpClass(cls):
        source = (ASSETS / "dashboard.js").read_text(encoding="utf-8")
        blocks = [_js_block(source, "const ON_DEMAND_STATUS = {") + ";"]
        blocks += [_js_block(source, f"function {name}(") for name in (
            "fmtUsd", "onDemandStatus", "hostStatusInfo", "onDemandNoticeText",
            "hostStateClass", "hostSummaryLine", "hostTelemetryHtml",
            "hostTagsHtml", "patchKpis", "patchAlerts")]
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "host_status_harness.js"
            script.write_text(
                _HOST_STATUS_HARNESS.replace("/*__BLOCKS__*/", "\n".join(blocks)),
                encoding="utf-8")
            proc = subprocess.run([shutil.which("node"), str(script)],
                                  capture_output=True, text=True,
                                  encoding="utf-8", timeout=60)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr)
        cls.out = json.loads(proc.stdout)

    def test_host_state_classes_distinguish_on_demand_from_offline(self):
        self.assertEqual(self.out["classes"], {
            "ready": "state-idle",
            "over_budget": "state-paused",
            "over_budget_running": "state-warn",
            "cooling_down": "state-paused",
            "disabled": "state-disabled",
            "legacy": "state-idle",
            "static_off": "state-offline",
        })

    def test_tags_summary_and_notices_reflect_status_and_policy(self):
        self.assertIn("预算已用完", self.out["tags"]["budget_card"])
        self.assertNotIn("离线", self.out["tags"]["budget_card"])
        self.assertIn("按需", self.out["tags"]["budget_modal"])
        self.assertIn("冷却中", self.out["tags"]["cool_card"])
        self.assertIn("已停用", self.out["tags"]["disabled_card"])
        self.assertIn("$120.26/$120.00", self.out["summaries"]["budget"])
        self.assertEqual(self.out["summaries"]["legacy"], "按需 Cloud Run")
        self.assertNotIn("2.1G", self.out["telemetry"]["budget"])
        self.assertIn("按需 Cloud Run", self.out["telemetry"]["budget"])
        self.assertIn("新任务继续排队", self.out["notices"]["budget_queue"])
        self.assertIn("直接失败", self.out["notices"]["budget_fail"])
        self.assertIn("quota", self.out["notices"]["cool"])
        self.assertIn("已停用", self.out["notices"]["disabled"])

    def test_kpis_and_alerts_do_not_treat_over_budget_as_severe_outage(self):
        self.assertEqual(self.out["kpiTextOverBudgetOnly"], "1/2")
        self.assertEqual(self.out["kpiToneOverBudgetOnly"], "warn")
        self.assertEqual(self.out["kpiToneWithStaticOff"], "bad")
        self.assertFalse(self.out["alertOverBudget"]["hidden"])
        self.assertTrue(self.out["alertOverBudget"]["isWarn"])
        self.assertIn("注意", self.out["alertOverBudget"]["html"])
        self.assertIn("预算已用完", self.out["alertOverBudget"]["html"])
        self.assertNotIn("离线", self.out["alertOverBudget"]["html"])
        self.assertTrue(self.out["alertDisabledOnly"]["hidden"])


_CONTEXT_HARNESS = r"""
const app = { openJobId: null, filterStatus: 'all', filterQuery: '' };
function shortId(id) { return String(id || '').replace(/^job-/, ''); }
function compactId(id) { return '#' + shortId(id).slice(-6); }
function fmtDur(s) { return s == null ? '–' : String(Math.round(s)) + 's'; }
function fmtEst(s) { return s == null ? '未知' : fmtDur(s); }
function isFailure(st) { return st === 'failed' || st === 'timeout' || st === 'error'; }
function statusBadge(st) { return '<span>' + esc(st) + '</span>'; }
/*__BLOCKS__*/
const out = {};
out.refs = {
  ghIssue: extractRefNumber('https://github.com/xnoetic/calltable/issues/31'),
  ghPr: extractRefNumber('https://github.com/xnoetic/calltable/pull/33/files'),
  glIssue: extractRefNumber('https://gitlab.com/a/b/-/issues/42'),
  glMr: extractRefNumber('https://gitlab.com/a/b/-/merge_requests/99'),
  linear: extractRefNumber('https://linear.app/team/issue/ENG-123/slug'),
  jira: extractRefNumber('https://acme.atlassian.net/browse/PROJ-456'),
  xss: safeHttpUrl('javascript:alert(1)'),
  xssLink: refLinkHtml('javascript:alert(1)', 'Issue'),
};
out.queueHeads = QUEUE_HEADS.map(function (h) { return h[0]; });
out.jobsHeads = JOBS_HEADS.map(function (h) { return h[0]; });
const sample = {
  id: 'job-20261217120000-ab12cd',
  status: 'running',
  project: 'calltable',
  host: 'lazyprod',
  slot: 'heavy',
  started: 1000,
  finished: 1030,
  queued_seconds: 12,
  ahead: 1,
  queue: { wait_seconds: 20, runtime_seconds: 60 },
  issue_url: 'https://github.com/xnoetic/calltable/issues/31',
  pr_url: 'https://github.com/xnoetic/calltable/pull/33',
  description: '验证表格新增列',
  note: '重跑一次',
};
out.queueCells = queueRowCells(sample);
out.jobCells = jobRowCells(sample);
out.legacyDesc = jobDescNoteHtml({ label: 'legacy-smoke', description: '', note: '' });
out.migratedDesc = jobDescNoteHtml({ label: 'old-smoke', description: '', note: 'old-smoke' });
out.noteOnlyDesc = jobDescNoteHtml({
  issue_url: sample.issue_url, pr_url: '', description: '', note: '只填备注',
});
app.filterQuery = '#31';
out.filterByIssueNum = filterJobs([sample]).length;
app.filterQuery = '#33';
out.filterByPrNum = filterJobs([sample]).length;
app.filterQuery = '重跑一次';
out.filterByNote = filterJobs([sample]).length;
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node 不在 PATH 上")
class DashboardJobContextTests(unittest.TestCase):
    """用 node 验证看板的 Issue / PR 独立列、编号提取、超链接安全与搜索筛选。"""

    @classmethod
    def setUpClass(cls):
        source = (ASSETS / "dashboard.js").read_text(encoding="utf-8")
        blocks = [_js_block(source, f"function {name}(") for name in (
            "esc", "safeHttpUrl", "extractRefNumber", "refLinkHtml",
            "drawerRefHtml", "jobSummary", "jobDescNoteHtml",
            "queueRowCells", "jobRowCells", "filterJobs")]
        for const_head in ("const QUEUE_HEADS = [", "const JOBS_HEADS = ["):
            start = source.index(const_head)
            end = source.index("];", start) + 2
            blocks.append(source[start:end])
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "ctx.js"
            script.write_text(
                _CONTEXT_HARNESS.replace("/*__BLOCKS__*/", "\n".join(blocks)),
                encoding="utf-8")
            proc = subprocess.run([shutil.which("node"), str(script)],
                                  capture_output=True, text=True,
                                  encoding="utf-8", timeout=60)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr)
        cls.out = json.loads(proc.stdout)

    def test_ref_extraction_and_xss_safety(self):
        refs = self.out["refs"]
        self.assertEqual(refs["ghIssue"], "#31")
        self.assertEqual(refs["ghPr"], "#33")
        self.assertEqual(refs["glIssue"], "#42")
        self.assertEqual(refs["glMr"], "#99")
        self.assertEqual(refs["linear"], "ENG-123")
        self.assertEqual(refs["jira"], "PROJ-456")
        self.assertEqual(refs["xss"], "")
        self.assertNotIn("javascript:", refs["xssLink"])
        self.assertNotIn("<a ", refs["xssLink"])

    def test_tables_have_separate_issue_and_pr_columns_with_hyperlinks(self):
        self.assertIn("Issue", self.out["queueHeads"])
        self.assertIn("PR", self.out["queueHeads"])
        self.assertNotIn("标签", self.out["queueHeads"])
        self.assertIn("Issue", self.out["jobsHeads"])
        self.assertIn("PR", self.out["jobsHeads"])
        self.assertNotIn("标签", self.out["jobsHeads"])

        for cells in (self.out["queueCells"], self.out["jobCells"]):
            self.assertEqual(cells.count('<td class="c-ref">'), 2)
            self.assertIn('href="https://github.com/xnoetic/calltable/issues/31"', cells)
            self.assertIn('>#31</a>', cells)
            self.assertIn('href="https://github.com/xnoetic/calltable/pull/33"', cells)
            self.assertIn('>#33</a>', cells)
            self.assertIn('target="_blank" rel="noopener noreferrer"', cells)
            self.assertIn("验证表格新增列", cells)
            self.assertIn("重跑一次", cells)

    def test_legacy_label_and_note_only_rendering_and_filtering(self):
        self.assertIn("legacy-smoke", self.out["legacyDesc"])
        self.assertNotIn("cell-desc", self.out["migratedDesc"])
        self.assertIn("cell-note", self.out["migratedDesc"])
        self.assertIn("old-smoke", self.out["migratedDesc"])
        self.assertIn("备注", self.out["migratedDesc"])
        self.assertIn("只填备注", self.out["noteOnlyDesc"])
        self.assertEqual(self.out["filterByIssueNum"], 1)
        self.assertEqual(self.out["filterByPrNum"], 1)
        self.assertEqual(self.out["filterByNote"], 1)


class DashboardRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.config = make_config(Path(cls.tmp.name), hosts={
            "h1": {"slots": {"heavy": 1, "light": 2}}})
        cls.config.raw["token"] = TOKEN
        cls.config.token = TOKEN
        cls.hub = Hub(cls.config)
        cls.hub.store.seed_host("h1", {"heavy": 1, "light": 2}, [])
        cls.hub.store.heartbeat("h1", "seed", [])
        cls.server = HubServer(("127.0.0.1", 0), Handler)
        cls.server.hub = cls.hub
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.hub.close()
        cls.hub.store.close()
        cls.tmp.cleanup()

    def _get(self, path: str):
        return urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10)

    def _api(self, path: str, body: dict | None = None):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=None if body is None else json.dumps(body).encode(),
            method="GET" if body is None else "POST",
            headers={"Authorization": f"Bearer {TOKEN}",
                     "Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(request, timeout=10).read())

    def test_root_served_without_token_holds_none(self):
        response = self._get("/")
        self.assertEqual(response.status, 200)
        self.assertIn("text/html", response.headers["Content-Type"])
        page = response.read().decode()
        self.assertIn('token: ""', page)
        self.assertNotIn(TOKEN, page)

    def test_root_injects_only_matching_token(self):
        page = self._get(f"/?token={TOKEN}").read().decode()
        self.assertIn(f'token: "{TOKEN}"', page)
        wrong = self._get("/?token=not-the-token").read().decode()
        self.assertIn('token: ""', wrong)
        self.assertNotIn("not-the-token", wrong)

    def test_hall_redirects_to_root_preserving_query(self):
        opener = urllib.request.build_opener(_NoRedirect)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            opener.open(f"http://127.0.0.1:{self.port}/hall?token={TOKEN}", timeout=10)
        try:
            self.assertEqual(ctx.exception.code, 302)
            self.assertEqual(ctx.exception.headers["Location"], f"/?token={TOKEN}")
        finally:
            ctx.exception.close()

        with self.assertRaises(urllib.error.HTTPError) as ctx2:
            opener.open(f"http://127.0.0.1:{self.port}/hall", timeout=10)
        try:
            self.assertEqual(ctx2.exception.code, 302)
            self.assertEqual(ctx2.exception.headers["Location"], "/")
        finally:
            ctx2.exception.close()

    def test_state_has_fields_dashboard_reads(self):
        job = self._api("/api/jobs", {
            "project": "demo", "host": "h1", "cmd": ["true"],
            "issue_url": "https://github.com/xnoetic/calltable/issues/31",
            "pr_url": "https://github.com/xnoetic/calltable/pull/33",
            "description": "smoke check", "note": "optional note"})
        state = self._api("/api/state")
        for key in ("server_time", "version", "hosts", "running", "queued", "jobs"):
            self.assertIn(key, state)
        host = next(h for h in state["hosts"] if h["name"] == "h1")
        for key in ("online", "draining", "disk_low", "os", "slots", "used", "queue", "system"):
            self.assertIn(key, host)
        mine = next(j for j in state["queued"] + state["running"] + state["jobs"]
                    if j["id"] == job["id"])
        for key in ("status", "project", "issue_url", "pr_url", "description",
                    "note", "host", "created", "started", "finished",
                    "agent", "submitter"):
            self.assertIn(key, mine)
        self.assertEqual(mine["issue_url"],
                         "https://github.com/xnoetic/calltable/issues/31")
        self.assertEqual(mine["pr_url"],
                         "https://github.com/xnoetic/calltable/pull/33")
        self.assertEqual(mine["description"], "smoke check")
        self.assertEqual(mine["note"], "optional note")


if __name__ == "__main__":
    unittest.main()
