"""任务收尾的三件事（issue #19「生命周期」）：

* hub 自己结算的任务（心跳对账、主机失联、hold 过期、排队中取消）也要有清理
  时间，否则它们的日志、产物和 bundle 永远不会被 janitor 清掉；
* hub 重启后，排队中带 hold 的号从重启那一刻重新计时：停机期间客户端的心跳
  送不进来，不能一恢复就按「没人要」取消；
* 迟到的 finish 被拒收（``conflict``）时，hub 日志里要留一行，说明库里记的
  是什么、报上来的是什么。
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from calltable import hub as hub_module
from calltable.hub import Hub, HubServer
from tests.helpers import make_config

FAILURE_RETENTION = 1000
SUCCESS_RETENTION = 100


class LifecycleCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = make_config(
            self.root, hosts={"h1": {"slots": {"light": 4}}},
            retention_failure_seconds=FAILURE_RETENTION,
            retention_success_seconds=SUCCESS_RETENTION)
        self.hub = self._open_hub()

    def _open_hub(self) -> Hub:
        hub = Hub(self.config)
        self.addCleanup(hub.store.close)
        self.addCleanup(hub.close)
        return hub

    def _restart_hub(self) -> Hub:
        """同一份数据目录上重新起一个 hub（hub 进程重启）。"""
        self.hub.close()
        self.hub.store.close()
        self.hub = self._open_hub()
        return self.hub

    def _queue(self, **kw) -> dict:
        return self.hub.store.create_job(project="demo", host="h1",
                                         slot="light", locks=[], cmd=["true"],
                                         timeout=60, **kw)

    def _running(self, worker: str = "w1") -> dict:
        self.hub.store.heartbeat("h1", worker, [])
        job = self._queue()
        claimed = self.hub.store.claim("h1", worker)
        self.assertEqual(claimed["id"], job["id"])
        return claimed

    def _job(self, job_id: str) -> dict:
        job = self.hub.store.job(job_id)
        self.assertIsNotNone(job)
        return job

    def _set(self, job_id: str, **columns) -> None:
        sets = ", ".join(f"{name}=?" for name in columns)
        with self.hub.store.lock:
            self.hub.store.conn.execute(
                f"UPDATE jobs SET {sets} WHERE id=?",
                (*columns.values(), job_id))

    def assertCleanupIn(self, job: dict, seconds: float) -> None:
        self.assertIsNotNone(job["cleanup_at"],
                             f"{job['status']} job has no cleanup time")
        self.assertAlmostEqual(job["cleanup_at"], time.time() + seconds,
                               delta=30)


class HubSettledRetentionTests(LifecycleCase):
    """hub 自己写的终态也带清理时间（按失败保留期）。"""

    def test_job_reaped_for_a_changed_worker_gets_a_cleanup_time(self):
        job = self._running("w1")
        reaped = self.hub.store.heartbeat("h1", "w2", [])
        self.assertEqual([item["id"] for item in reaped], [job["id"]])
        settled = self._job(job["id"])
        self.assertEqual(settled["status"], "error")
        self.assertCleanupIn(settled, FAILURE_RETENTION)

    def test_job_missing_from_heartbeats_gets_a_cleanup_time(self):
        job = self._running("w1")
        self.hub.store.heartbeat("h1", "w1", [])
        self.hub.store.heartbeat("h1", "w1", [])
        settled = self._job(job["id"])
        self.assertEqual(settled["status"], "error")
        self.assertCleanupIn(settled, FAILURE_RETENTION)

    def test_job_on_a_silent_host_gets_a_cleanup_time(self):
        job = self._running("w1")
        reaped = self.hub.store.reap_stale_hosts(stale_seconds=0)
        self.assertEqual([item["id"] for item in reaped], [job["id"]])
        self.assertCleanupIn(self._job(job["id"]), FAILURE_RETENTION)

    def test_expired_queue_hold_gets_a_cleanup_time(self):
        job = self._queue(hold_seconds=5)
        reaped = self.hub.store.reap_queue_holds(now_ts=time.time() + 60)
        self.assertEqual([item["id"] for item in reaped], [job["id"]])
        settled = self._job(job["id"])
        self.assertEqual(settled["status"], "cancelled")
        self.assertCleanupIn(settled, FAILURE_RETENTION)

    def test_job_cancelled_while_queued_gets_a_cleanup_time(self):
        job = self._queue()
        cancelled = self.hub.store.request_cancel(job["id"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertCleanupIn(cancelled, FAILURE_RETENTION)

    def test_an_explicit_cleanup_time_is_not_replaced_by_the_default(self):
        # 执行器上报的结果由 HTTP 层按成功/失败保留期带清理时间：补默认值不能
        # 把调用方给的值盖掉。
        job = self._running("w1")
        chosen = time.time() + 7
        self.hub.store.finish(job["id"], status="succeeded", exit_code=0,
                              cleanup_at=chosen)
        self.assertEqual(self._job(job["id"])["cleanup_at"], chosen)

    def test_janitor_purges_a_hub_settled_job_when_its_time_comes(self):
        job = self._running("w1")
        self.hub.store.append_log(job["id"], b"output before the host died\n")
        self.hub.store.heartbeat("h1", "w2", [])
        settled = self._job(job["id"])
        self.assertFalse(settled["purged"])
        # 保留期过完：把清理时间拨到过去，跑一轮 janitor。
        self._set(job["id"], cleanup_at=time.time() - 1)
        self.hub.janitor_once()
        purged = self._job(job["id"])
        self.assertTrue(purged["purged"])
        self.assertEqual(self.hub.store.read_logs(job["id"]), (b"", 0))

    def test_hub_start_gives_old_settled_jobs_a_cleanup_time(self):
        # 升级前留下的行：终态、没有清理时间。hub 启动时按完成时间补上，
        # janitor 之后照常清理；已经有清理时间的和还没结束的不动。
        reaped = self._running("w1")
        self.hub.store.heartbeat("h1", "w2", [])
        finished = time.time() - 5000
        self._set(reaped["id"], cleanup_at=None, finished=finished)
        succeeded = self._running("w2")
        self.hub.store.finish(succeeded["id"], status="succeeded", exit_code=0)
        self._set(succeeded["id"], cleanup_at=None, finished=finished)
        kept = self._running("w2")
        self.hub.store.finish(kept["id"], status="failed", exit_code=1,
                              cleanup_at=123456.0)
        queued = self._queue()

        self._restart_hub()
        self.assertAlmostEqual(self._job(reaped["id"])["cleanup_at"],
                               finished + FAILURE_RETENTION, delta=1)
        self.assertAlmostEqual(self._job(succeeded["id"])["cleanup_at"],
                               finished + SUCCESS_RETENTION, delta=1)
        self.assertEqual(self._job(kept["id"])["cleanup_at"], 123456.0)
        self.assertIsNone(self._job(queued["id"])["cleanup_at"])


class HoldGraceTests(LifecycleCase):
    """hub 重启：排队中带 hold 的号从重启时刻重新计时。"""

    def test_queued_hold_is_not_reaped_right_after_a_hub_restart(self):
        job = self._queue(hold_seconds=60)
        # hub 停了十分钟：这期间客户端的心跳都送不进来。
        self._set(job["id"], last_hold=time.time() - 600)
        self._restart_hub()
        self.assertEqual(self.hub.store.reap_queue_holds(), [])
        self.assertEqual(self._job(job["id"])["status"], "queued")
        # 客户端回来接着心跳，号一直留着。
        self.hub.store.touch_hold(job["id"])
        self.assertEqual(self.hub.store.reap_queue_holds(), [])

    def test_hold_still_expires_when_nobody_comes_back(self):
        job = self._queue(hold_seconds=60)
        self._set(job["id"], last_hold=time.time() - 600)
        self._restart_hub()
        reaped = self.hub.store.reap_queue_holds(now_ts=time.time() + 61)
        self.assertEqual([item["id"] for item in reaped], [job["id"]])
        self.assertEqual(self._job(job["id"])["status"], "cancelled")

    def test_restart_does_not_shorten_a_fresh_hold_or_touch_other_jobs(self):
        fresh = self._queue(hold_seconds=600)
        plain = self._queue()
        before = self._job(fresh["id"])["last_hold"]
        self._restart_hub()
        self.assertGreaterEqual(self._job(fresh["id"])["last_hold"], before)
        self.assertIsNone(self._job(plain["id"])["last_hold"])


class LateFinishDiagnosticsTests(LifecycleCase):
    """迟到的 finish 被拒收时 hub 日志留一行。"""

    def setUp(self):
        super().setUp()
        self.server = HubServer(("127.0.0.1", 0), hub_module.Handler)
        self.server.hub = self.hub
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def _finish(self, job_id: str, body: dict):
        request = urllib.request.Request(
            f"{self.url}/api/exec/jobs/{job_id}/finish",
            data=json.dumps(body).encode("utf-8"), method="POST",
            headers={"Authorization": f"Bearer {self.config.token_value}",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=15) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def test_a_late_result_for_a_reaped_job_is_logged_by_the_hub(self):
        job = self._running("w1")
        self.hub.store.heartbeat("h1", "w2", [])          # 回收成 error / -1
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            status, payload = self._finish(job["id"], {
                "status": "succeeded", "exit_code": 0,
                "host": "h1", "worker": "w1"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["finish_reason"], "conflict")
        line = log.getvalue()
        self.assertIn(job["id"], line)
        self.assertIn("late finish", line)
        self.assertIn("recorded error (exit -1", line)
        self.assertIn("reported succeeded (exit 0)", line)
        self.assertIn("worker changed", line)
        # 仍然不改任务：诊断只进日志。
        self.assertEqual(self._job(job["id"])["status"], "error")

    def test_an_ordinary_retry_is_not_logged_as_late(self):
        job = self._running("w1")
        body = {"status": "failed", "exit_code": 3}
        self.assertEqual(self._finish(job["id"], body)[0], 200)
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            status, payload = self._finish(job["id"], body)
        self.assertEqual(payload["finish_reason"], "duplicate")
        self.assertNotIn("late finish", log.getvalue())


if __name__ == "__main__":
    unittest.main()
