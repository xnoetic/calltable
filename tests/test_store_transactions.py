"""终态、``job.finished`` 事件和 webhook 投递要么一起写进库，要么都不写（#46）。

事件只在任务第一次进入终态时写。以前 ``finish`` / ``finish_if_status`` 不开事务，
终态那条 UPDATE 自己先提交了；后面写事件或投递失败的话，重试时任务已经是终态，
通知就永远补不上了。
"""

from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from calltable import db as db_module
from calltable.db import Store

HOOK = "https://hooks.example/finish"


class StoreTransactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = Store(Path(self.tmp.name) / "hub.sqlite3")
        self.store.seed_host("h1", {"light": 4}, [])
        self.store.heartbeat("h1", "w1", [])

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    # ------------------------------------------------------------ helpers
    def _running(self) -> str:
        self.store.create_job(project="p", host="h1", slot="light", locks=[],
                              cmd=["true"], webhooks=[HOOK])
        job = self.store.claim("h1", "w1")
        self.assertIsNotNone(job)
        return job["id"]

    def _break_inserts(self, table: str) -> None:
        """让往 ``table`` 里的 INSERT 真的在 SQLite 里失败。"""
        with self.store.lock:
            self.store.conn.execute(
                f"CREATE TRIGGER broken BEFORE INSERT ON {table} "
                "BEGIN SELECT RAISE(ABORT, 'injected'); END")

    def _repair(self) -> None:
        with self.store.lock:
            self.store.conn.execute("DROP TRIGGER broken")

    def _finished_records(self, job_id: str) -> tuple[int, int]:
        events = [e for e in self.store.events_after(0, job_id)
                  if e["type"] == "job.finished"]
        hooks = [d for d in self.store.webhook_deliveries(job_id)
                 if d["event"] == "job.finished"]
        return len(events), len(hooks)

    def _finish(self, job_id: str):
        return self.store.finish(job_id, status="failed", exit_code=3, error="boom")

    def _finish_if_running(self, job_id: str):
        return self.store.finish_if_status(
            job_id, ("running",), status="failed", exit_code=3, error="boom")

    # ------------------------------------------------------------ 原子性
    def test_failed_event_or_webhook_write_rolls_back_the_terminal_state(self):
        for name in ("_finish", "_finish_if_running"):
            for table in ("events", "webhook_deliveries"):
                with self.subTest(method=name, table=table):
                    job_id = self._running()
                    before = self.store.job(job_id)
                    self._break_inserts(table)
                    try:
                        with self.assertRaisesRegex(sqlite3.Error, "injected"):
                            getattr(self, name)(job_id)
                    finally:
                        self._repair()
                    self.assertFalse(self.store.conn.in_transaction)
                    self.assertEqual(self.store.job(job_id), before)
                    self.assertEqual(self._finished_records(job_id), (0, 0))

                    job = getattr(self, name)(job_id)
                    self.assertEqual((job["status"], job["exit_code"]), ("failed", 3))
                    self.assertEqual(self._finished_records(job_id), (1, 1))
                    # 再报一次不产生第二组记录。
                    getattr(self, name)(job_id)
                    self.assertEqual(self._finished_records(job_id), (1, 1))

    # ------------------------------------------------------------ 提前返回
    def test_early_returns_leave_no_open_transaction(self):
        store = self.store
        job_id = self._running()
        self._finish(job_id)
        cases = {
            "claim: unknown host": lambda: store.claim("nope", "w"),
            "claim: nothing queued": lambda: store.claim("h1", "w1"),
            "request_cancel: unknown job": lambda: store.request_cancel("nope"),
            "attach_job: not running": lambda: store.attach_job(job_id, "h1", "w2"),
            "finish_if_status: unknown job": lambda: store.finish_if_status(
                "nope", ("running",), status="error", exit_code=-1),
            "finish_if_status: status changed": lambda: store.finish_if_status(
                job_id, ("running",), status="error", exit_code=-1),
        }
        for name, call in cases.items():
            with self.subTest(name):
                self.assertIsNone(call())
                self.assertFalse(store.conn.in_transaction)
        self.assertEqual(store.finish_from_executor(
            "nope", status="failed", exit_code=1)[0], db_module.FINISH_UNKNOWN)
        self.assertFalse(store.conn.in_transaction)
        self.assertEqual(store.job(job_id)["status"], "failed")
        self.assertEqual(self._finished_records(job_id), (1, 1))

    def test_early_return_commits_what_was_already_written(self):
        with self.store.lock:
            before = self.store.conn.execute(
                "SELECT note FROM hosts WHERE name='h1'").fetchone()["note"]
        self.assertEqual(before, "")

        def write_and_return():
            with self.store._transaction():
                self.store.conn.execute("UPDATE hosts SET note='x' WHERE name='h1'")
                return "early"

        self.assertEqual(write_and_return(), "early")
        self.assertFalse(self.store.conn.in_transaction)
        self.assertEqual(self.store.hosts()[0]["note"], "x")

    # ------------------------------------------------------------ 异常退出
    def test_any_exception_rolls_back_and_releases_the_lock(self):
        for error in (ValueError("x"), KeyboardInterrupt()):
            with self.subTest(type(error).__name__):
                with self.assertRaises(type(error)):
                    with self.store._transaction():
                        self.store.conn.execute(
                            "UPDATE hosts SET note='lost' WHERE name='h1'")
                        raise error
                self.assertFalse(self.store.conn.in_transaction)
                got: list[bool] = []
                thread = threading.Thread(target=lambda: got.append(
                    self.store.lock.acquire(blocking=False)
                    and (self.store.lock.release() or True)))
                thread.start()
                thread.join()
                self.assertEqual(got, [True])
        self.assertEqual(self.store.hosts()[0]["note"], "")

    def test_original_error_survives_when_sqlite_already_rolled_back(self):
        with self.assertRaisesRegex(ValueError, "original"):
            with self.store._transaction():
                self.store.conn.execute("ROLLBACK")
                raise ValueError("original")

    # ------------------------------------------------------------ 并发
    def test_only_one_concurrent_conditional_finish_wins(self):
        job_id = self._running()
        barrier = threading.Barrier(8)
        results: list = []

        def attempt(code: int) -> None:
            barrier.wait()
            results.append(self.store.finish_if_status(
                job_id, ("running",), status="failed", exit_code=code))

        threads = [threading.Thread(target=attempt, args=(n,)) for n in range(1, 9)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        winners = [job for job in results if job is not None]
        self.assertEqual(len(results), 8)
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.store.job(job_id)["exit_code"], winners[0]["exit_code"])
        self.assertEqual(self._finished_records(job_id), (1, 1))


if __name__ == "__main__":
    unittest.main()
