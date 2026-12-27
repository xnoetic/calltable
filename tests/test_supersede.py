"""自动顶替：同键旧任务在新任务入队的同一个事务里取消。"""

from __future__ import annotations

import contextlib
import io
import tempfile
import threading
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from calltable import cli
from calltable.db import FINISH_CANCELLED, PENDING_WORKER_PREFIX, Store
from calltable.hub import CAPABILITIES, Hub
from tests.helpers import make_config


class SupersedeStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "hub.sqlite3")
        self.addCleanup(self.store.close)
        self.store.retention_failure = 3600
        for host in ("h1", "h2"):
            self.store.seed_host(host, {"light": 9}, [])
            self.store.heartbeat(host, f"w-{host}", [])

    def _create(self, key: str = "branch", mode: str = "queued", **kw) -> dict:
        args = dict(project="demo", host="h1", slot="light", locks=[],
                    cmd=["true"])
        if key:
            args["supersede"] = {"key": key, "mode": mode}
        args.update(kw)
        return self.store.create_job(**args)

    def _status(self, job: dict) -> str:
        return self.store.job(job["id"])["status"]

    def test_queued_job_is_cancelled_and_points_at_the_new_one(self):
        old = self._create()
        self.assertEqual(old["superseded"], [])
        new = self._create()
        self.assertEqual(new["superseded"], [old["id"]])
        self.assertEqual(new["supersede_key"], "branch")
        row = self.store.job(old["id"])
        self.assertEqual((row["status"], row["exit_code"]), ("cancelled", -2))
        self.assertEqual(row["superseded_by"], new["id"])
        self.assertEqual(row["error"], f"superseded by {new['id']}")
        self.assertIsNotNone(row["finished"])
        self.assertIsNotNone(row["cleanup_at"])
        self.assertEqual(self._status(new), "queued")
        finished = [e for e in self.store.events_after(0, old["id"])
                    if e["type"] == "job.finished"]
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0]["data"]["job"]["superseded_by"], new["id"])

    def test_other_key_project_host_or_no_key_is_left_alone(self):
        others = [self._create(key="other"), self._create(key=""),
                  self._create(project="demo2"), self._create(host="h2")]
        new = self._create()
        self.assertEqual(new["superseded"], [])
        self.assertEqual({self._status(job) for job in others}, {"queued"})
        # 新任务没带 key：不顶替任何任务。
        self._create(key="")
        self.assertEqual(self._status(new), "queued")

    def test_running_job_survives_queued_mode(self):
        old = self._create()
        self.store.claim("h1", "w-h1")
        new = self._create()
        self.assertEqual(new["superseded"], [])
        row = self.store.job(old["id"])
        self.assertEqual(row["status"], "running")
        self.assertFalse(row["cancel_requested"])

    def test_all_mode_requests_cancel_of_running_job(self):
        old = self._create()
        self.store.claim("h1", "w-h1")
        waiting = self._create()
        new = self._create(mode="all")
        self.assertEqual(new["superseded"], [old["id"], waiting["id"]])
        row = self.store.job(old["id"])
        self.assertEqual(row["status"], "running")
        self.assertTrue(row["cancel_requested"])
        self.assertEqual(row["superseded_by"], new["id"])
        outcome, row = self.store.finish_from_executor(
            old["id"], status="succeeded", exit_code=0, host="h1",
            worker="w-h1")
        self.assertEqual(outcome, FINISH_CANCELLED)
        self.assertEqual(row["status"], "cancelled")
        self.assertTrue(row["error"].startswith(f"superseded by {new['id']}"),
                        row["error"])

    def test_pending_reservation_counts_as_running(self):
        old = self._create()
        self.store.claim("h1", PENDING_WORKER_PREFIX + "x")
        self.assertEqual(self._create()["superseded"], [])
        new = self._create(mode="all")
        self.assertIn(old["id"], new["superseded"])
        self.assertTrue(self.store.job(old["id"])["cancel_requested"])

    def test_group_job_matches_by_requested_group_after_claim(self):
        group = dict(host="linux", group_name="linux", targets=["h1", "h2"])
        old = self._create(**group)
        self.store.claim("h1", "w-h1")
        self.assertEqual(self.store.job(old["id"])["host"], "h1")
        # 直接投给 h1 的任务是另一个目标。
        self.assertEqual(self._create(mode="all")["superseded"], [])
        self.assertEqual(self._create(mode="all", **group)["superseded"],
                         [old["id"]])

    def test_job_already_being_cancelled_is_not_claimed_as_superseded(self):
        old = self._create()
        self.store.claim("h1", "w-h1")
        self.store.request_cancel(old["id"])
        self.assertEqual(self._create(mode="all")["superseded"], [])
        self.assertEqual(self.store.job(old["id"])["superseded_by"], "")

    def test_idempotent_replay_supersedes_nothing(self):
        def idem(key):
            return {"key": key, "fingerprint": key, "window": 3600}
        first = self._create(idempotency=idem("a"))
        second = self._create(idempotency=idem("b"))
        # 旧提交的重试晚到：拿回已被顶替的旧任务，不能反过来顶掉新任务。
        replay = self._create(idempotency=idem("a"))
        self.assertEqual(replay["id"], first["id"])
        self.assertEqual(replay["superseded_by"], second["id"])
        self.assertEqual(self._status(second), "queued")
        # 新提交的重试：回执里仍有当时顶替掉的任务。
        replay = self._create(idempotency=idem("b"))
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["superseded"], [first["id"]])

    def test_concurrent_submissions_leave_one_queued_job(self):
        barrier = threading.Barrier(8)

        def submit():
            barrier.wait()
            self._create()
        threads = [threading.Thread(target=submit) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(self.store.jobs(status="queued")), 1)

    def test_failure_rolls_back_the_new_job_and_the_cancels(self):
        old = self._create()
        with mock.patch.object(self.store, "_cancel_locked",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self._create()
        self.assertEqual([job["id"] for job in self.store.jobs()], [old["id"]])
        self.assertEqual(self.store.job(old["id"])["superseded_by"], "")

    def test_database_without_the_columns_is_migrated(self):
        path = Path(self.tmp.name) / "old.sqlite3"
        store = Store(path)
        job = store.create_job(project="demo", host="h1", slot="light",
                               locks=[], cmd=["true"])
        for column in ("supersede_key", "superseded_by"):
            store.conn.execute(f"ALTER TABLE jobs DROP COLUMN {column}")
        store.close()
        store = Store(path)
        self.addCleanup(store.close)
        self.assertEqual(store.job(job["id"])["supersede_key"], "")
        self.assertEqual(store.job(job["id"])["superseded_by"], "")


class SupersedeHubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.hub = Hub(make_config(Path(self.tmp.name)))
        self.addCleanup(self.hub.store.close)
        self.addCleanup(self.hub.close)

    def _submit(self, **extra) -> dict:
        return self.hub.create_job({
            "project": "demo", "host": "h1", "slot": "light", "cmd": ["true"],
            "description": "supersede", **extra})

    def test_default_mode_and_capability(self):
        self.assertIn("supersede", CAPABILITIES)
        old = self._submit(supersede_key="k")
        self.assertEqual(self._submit(supersede_key="k")["superseded"],
                         [old["id"]])

    def test_plain_submission_has_no_superseded_list(self):
        self.assertNotIn("superseded", self._submit())

    def test_bad_values_are_rejected_before_anything_is_cancelled(self):
        old = self._submit(supersede_key="k")
        for extra in ({"supersede_key": "has space"},
                      {"supersede_key": "feat/slash"},
                      {"supersede_key": "   "},
                      {"supersede_key": True},
                      {"supersede_key": 123},
                      {"supersede": "all"},
                      {"supersede_key": "k", "supersede": "running"},
                      {"supersede_key": "k", "supersede": True}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self._submit(**extra)
        self.assertEqual(self.hub.store.job(old["id"])["status"], "queued")


class SupersedeCliTests(unittest.TestCase):
    def test_options(self):
        parse = cli._supersede_options
        self.assertEqual(parse(Namespace()), ("", ""))
        self.assertEqual(parse(Namespace(supersede_key="k", supersede=None)),
                         ("k", "queued"))
        self.assertEqual(parse(Namespace(supersede_key="k", supersede="all")),
                         ("k", "all"))
        for args in (Namespace(supersede_key="", supersede=None),
                     Namespace(supersede_key="   ", supersede=None),
                     Namespace(supersede_key="feat/branch", supersede=None),
                     Namespace(supersede_key="has space", supersede=None),
                     Namespace(supersede_key="k" * 201, supersede=None),
                     Namespace(supersede_key=None, supersede="all")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                parse(args)

    def test_old_hub_that_ignores_the_key_is_reported(self):
        args = Namespace(supersede_key="k")
        for job, warned in (({}, True), ({"supersede_key": "k"}, False)):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                cli._warn_old_hub(args, job, 0)
            self.assertEqual("--supersede-key" in err.getvalue(), warned)


if __name__ == "__main__":
    unittest.main()
