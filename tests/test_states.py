"""终态集合和主机在线判定各处一致（#49）。"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from calltable import cli, dashboard, db, executor, hub, states
from calltable.db import HOST_ONLINE_SECONDS, Store


class TerminalStatesTests(unittest.TestCase):
    def test_every_module_uses_the_same_definition(self):
        for module in (cli, db, executor, hub):
            with self.subTest(module.__name__):
                self.assertIs(module.TERMINAL, states.TERMINAL)
        self.assertEqual(sorted(states.TERMINAL),
                         ["cancelled", "error", "failed", "succeeded", "timeout"])
        self.assertEqual(set(states.TERMINAL) - {states.SUCCEEDED},
                         set(states.FAILED_OR_CANCELLED))

    def test_dashboard_script_lists_the_same_states(self):
        script = (dashboard.ASSETS / "dashboard.js").read_text(encoding="utf-8")

        def array(name: str) -> str:
            found = re.findall(rf"^  const {name} = \[(.*)\];$", script, re.M)
            self.assertEqual(len(found), 1, name)
            return found[0]

        def items(text: str) -> list[str]:
            return re.findall(r"'(\w+)'", text)

        failures = array("FAILURES")
        terminal = array("TERMINAL")
        self.assertIn("...FAILURES", terminal)
        self.assertEqual(sorted(items(failures)), sorted(states.FAILURES))
        self.assertEqual(sorted(items(terminal) + items(failures)),
                         sorted(states.TERMINAL))
        # 每个终态都有自己的标签，不会显示成未知状态。
        labels = script.split("const STATUS = {", 1)[1].split("};", 1)[0]
        for status in states.TERMINAL:
            self.assertRegex(labels, rf"(?m)^    {status}:")

    def test_store_queries_cover_every_terminal_state(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = Store(Path(tmp) / "hub.sqlite3")
            self.addCleanup(store.close)
            store.seed_host("h1", {"light": 1}, [])
            ids = {}
            for status in states.TERMINAL:
                job = store.create_job(project="p", host="h1", slot="light",
                                       locks=[], cmd=["true"])
                store.finish(job["id"], status=status, exit_code=0)
                ids[status] = job["id"]
            waiting = store.create_job(project="p", host="h1", slot="light",
                                       locks=[], cmd=["true"])

            self.assertEqual(store.finished_since(0),
                             {status: 1 for status in states.TERMINAL})
            store.retention_success, store.retention_failure = 10.0, 20.0
            self.assertEqual(store.backfill_cleanup(), len(states.TERMINAL))
            for status, job_id in ids.items():
                job = store.job(job_id)
                keep = 10.0 if status == states.SUCCEEDED else 20.0
                self.assertAlmostEqual(job["cleanup_at"] - job["finished"], keep,
                                       places=3)
            self.assertIsNone(store.job(waiting["id"])["cleanup_at"])
            expired = {row["id"] for row in store.expired_jobs(db.now() + 100)}
            self.assertEqual(expired, set(ids.values()))
            store.close()


class HostOnlineTests(unittest.TestCase):
    """看板 / ``ct hosts`` 显示在线的主机，就是调度肯派任务的主机。"""

    NOW = 1_800_000_000.0

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = Store(Path(self.tmp.name) / "hub.sqlite3")
        self.store.seed_host("h1", {"light": 9}, [])

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _online_and_claimed(self, last_seen: float) -> tuple[bool, bool]:
        with self.store.lock:
            self.store.conn.execute("UPDATE hosts SET last_seen=?", (last_seen,))
        self.store.create_job(project="p", host="h1", slot="light", locks=[],
                              cmd=["true"])
        with mock.patch.object(db, "now", lambda: self.NOW):
            return (self.store.hosts()[0]["online"],
                    self.store.claim("h1", "w1") is not None)

    def test_hosts_and_claim_agree_around_the_threshold(self):
        for age, online in ((HOST_ONLINE_SECONDS - 1, True),
                            (HOST_ONLINE_SECONDS, True),
                            (HOST_ONLINE_SECONDS + 1, False)):
            with self.subTest(age=age):
                self.assertEqual(self._online_and_claimed(self.NOW - age),
                                 (online, online))

    def test_host_that_never_reported_is_offline(self):
        self.assertEqual(self._online_and_claimed(0), (False, False))


if __name__ == "__main__":
    unittest.main()
