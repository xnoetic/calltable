"""端到端用例失败时把 hub / 执行器日志末尾打出来的那层混入。

不起 hub 和执行器：用一个假用例类跑 ``run()``，只验证打印的时机和内容。
"""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from tests.e2e_logs import FAILURE_JOB_ROWS, FAILURE_LOG_LINES, DumpLogsOnFailure

HUB_LINES = 200


class Sample(DumpLogsOnFailure, unittest.TestCase):
    """方法名不以 test 开头：自动发现时不会被当成真用例；下面按名字单跑。"""

    def passes(self):
        pass

    def fails(self):
        self.fail("boom")

    def errors(self):
        raise RuntimeError("kaboom")

    @unittest.skip("not today")
    def skipped(self):
        pass


class DumpLogsOnFailureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "hub.log").write_text(
            "".join(f"hub line {n}\n" for n in range(HUB_LINES)),
            encoding="utf-8")
        (self.root / "exec.log").write_text("exec line 0\nexec line 1\n",
                                            encoding="utf-8")

    def run_sample(self, name, *, with_result=True, api=None):
        case = Sample(name)
        case.root = self.root
        if api is not None:
            case._api = api  # e2e 用例类里访问 hub 的辅助
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            outcome = case.run(unittest.TestResult() if with_result else None)
        return outcome, err.getvalue()

    def test_a_failure_prints_the_tail_of_both_logs_under_the_test_name(self):
        result, err = self.run_sample("fails")
        self.assertEqual(len(result.failures), 1)  # 用例照旧记为失败
        self.assertIn("tests.test_e2e_logs.Sample.fails", err)
        self.assertIn("hub.log", err)
        self.assertIn("exec.log", err)
        self.assertIn(f"hub line {HUB_LINES - 1}", err)
        self.assertIn(f"hub line {HUB_LINES - FAILURE_LOG_LINES}", err)
        self.assertNotIn(f"hub line {HUB_LINES - FAILURE_LOG_LINES - 1}", err)
        self.assertIn("exec line 0", err)  # 不到 80 行的日志整份打出

    def test_an_error_prints_the_logs_too(self):
        result, err = self.run_sample("errors")
        self.assertEqual(len(result.errors), 1)
        self.assertIn("tests.test_e2e_logs.Sample.errors", err)
        self.assertIn(f"hub line {HUB_LINES - 1}", err)

    def test_a_pass_or_a_skip_prints_nothing(self):
        for name in ("passes", "skipped"):
            with self.subTest(name):
                result, err = self.run_sample(name)
                self.assertTrue(result.wasSuccessful())
                self.assertEqual(err, "")

    def test_it_works_when_the_runner_passes_no_result(self):
        outcome, err = self.run_sample("fails", with_result=False)
        self.assertEqual(len(outcome.failures), 1)
        self.assertIn(f"hub line {HUB_LINES - 1}", err)

    def test_the_recent_jobs_are_listed_with_their_errors(self):
        asked = []

        def api(path):
            asked.append(path)
            return {"jobs": [
                {"id": "job-2", "status": "error", "exit_code": None,
                 "description": "blocker-0", "error": "GitError: init failed"},
                {"id": "job-1", "status": "succeeded", "exit_code": 0,
                 "description": "history", "error": ""}]}

        result, err = self.run_sample("fails", api=api)
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(asked, [f"/api/jobs?limit={FAILURE_JOB_ROWS}"])
        self.assertIn("job-2 error", err)
        self.assertIn("GitError: init failed", err)
        self.assertIn("job-1 succeeded", err)
        self.assertIn(f"hub line {HUB_LINES - 1}", err)  # 日志照样在

    def test_an_unreachable_hub_still_prints_the_logs(self):
        def api(path):
            raise ConnectionRefusedError("hub is gone")

        result, err = self.run_sample("fails", api=api)
        self.assertEqual(len(result.failures), 1)
        self.assertIn("cannot read the jobs: ConnectionRefusedError", err)
        self.assertIn(f"hub line {HUB_LINES - 1}", err)

    def test_a_missing_log_does_not_hide_the_failure(self):
        (self.root / "hub.log").unlink()
        result, err = self.run_sample("fails")
        self.assertEqual(len(result.failures), 1)
        self.assertIn("no log at", err)
        self.assertIn("exec line 1", err)

    def test_printing_never_raises(self):
        case = Sample("fails")  # 没有 root：读日志的路径本身就会出错
        err = io.StringIO()
        result = unittest.TestResult()
        with contextlib.redirect_stderr(err):
            case.run(result)
        self.assertEqual(len(result.failures), 1)
        self.assertIn("cannot print the e2e logs", err.getvalue())


if __name__ == "__main__":
    unittest.main()
