"""``--capture-diff`` 捕获与 ``ct apply`` 应用（#37）。"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from calltable import changes, gitops
from calltable.hub import Hub
from tests.helpers import make_config


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()


class CaptureCase(unittest.TestCase):
    """一个用户仓库 ``repo``、一个镜像，以及任务的检出 ``work``。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@example.com")
        git(self.repo, "config", "user.name", "t")
        git(self.repo, "config", "core.autocrlf", "false")
        (self.repo / ".gitignore").write_bytes(b"build/\n")
        (self.repo / "a.txt").write_bytes(b"one\ntwo\n")
        (self.repo / "gone.txt").write_bytes(b"bye\n")
        (self.repo / "img.bin").write_bytes(bytes(range(256)))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")

    def checkout(self):
        """像 ``ct run`` + 执行器那样把当前工作区变成任务检出。"""
        sha = (gitops.snapshot_commit(self.repo)[0]
               if gitops.is_dirty(self.repo) else git(self.repo, "rev-parse", "HEAD"))
        self.sha = sha
        self.mirror = self.root / "mirror.git"
        bundle = self.root / "up.bundle"
        gitops.create_bundle_multi(self.repo, [(sha, "snapshots")], [], bundle)
        gitops.ingest_bundle(self.mirror, bundle)
        self.work = self.root / "run" / "work"
        gitops.clone_shared(self.mirror, self.work, sha)

    def change(self):
        (self.work / "a.txt").write_bytes(b"one\n2\n  trailing  \n")
        (self.work / "gone.txt").unlink()
        (self.work / "img.bin").write_bytes(bytes(reversed(range(256))))
        (self.work / "new dir").mkdir()
        (self.work / "new dir" / "快照.bin").write_bytes(b"\0\1\2")
        (self.work / "build").mkdir()
        (self.work / "build" / "junk").write_bytes(b"ignored")

    def capture(self, **kw):
        self.patch = self.root / "changes.patch"
        count = changes.capture(self.mirror, self.work, self.sha, "job1",
                                self.root / "run", self.patch, **kw)
        self.header = changes.read_header(self.patch)
        return count

    def assert_result(self, repo):
        self.assertEqual((repo / "a.txt").read_bytes(),
                         b"one\n2\n  trailing  \n")
        self.assertFalse((repo / "gone.txt").exists())
        self.assertEqual((repo / "img.bin").read_bytes(),
                         bytes(reversed(range(256))))
        self.assertEqual((repo / "new dir" / "快照.bin").read_bytes(),
                         b"\0\1\2")
        self.assertFalse((repo / "build").exists())


class CaptureTests(CaptureCase):
    def test_roundtrip_to_a_clean_worktree(self):
        self.checkout()
        self.change()
        self.assertEqual(self.capture(), 4)
        head = git(self.repo, "rev-parse", "HEAD")
        changes.apply_to_worktree(self.repo, self.patch, self.header)
        self.assert_result(self.repo)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only"), "")
        # 捕获用的临时仓库不留在 run 目录里。
        self.assertEqual([p.name for p in (self.root / "run").iterdir()],
                         ["work"])

    def test_roundtrip_to_a_dirty_worktree(self):
        (self.repo / "a.txt").write_bytes(b"one\r\ntwo\r\nthree\r\n")
        (self.repo / "mine.txt").write_bytes(b"untracked\n")
        self.checkout()
        (self.work / "a.txt").write_bytes(b"one\r\n2\r\nthree\r\n")
        self.assertEqual(self.capture(), 1)
        changes.apply_to_worktree(self.repo, self.patch, self.header)
        self.assertEqual((self.repo / "a.txt").read_bytes(),
                         b"one\r\n2\r\nthree\r\n")
        self.assertEqual((self.repo / "mine.txt").read_bytes(), b"untracked\n")

    def test_autocrlf_checkout_keeps_its_line_endings(self):
        self.checkout()
        (self.work / "a.txt").write_bytes(b"one\n2\n")
        self.capture()
        git(self.repo, "config", "core.autocrlf", "true")
        (self.repo / "a.txt").unlink()
        git(self.repo, "checkout", "--", "a.txt")
        self.assertEqual((self.repo / "a.txt").read_bytes(), b"one\r\ntwo\r\n")
        changes.apply_to_worktree(self.repo, self.patch, self.header)
        self.assertEqual((self.repo / "a.txt").read_bytes(), b"one\r\n2\r\n")

    @unittest.skipIf(os.name == "nt", "needs POSIX modes and symlinks")
    def test_modes_and_symlinks(self):
        self.checkout()
        (self.work / "a.txt").chmod(0o755)
        (self.work / "link").symlink_to("a.txt")
        self.assertEqual(self.capture(), 2)
        changes.apply_to_worktree(self.repo, self.patch, self.header)
        self.assertTrue(os.access(self.repo / "a.txt", os.X_OK))
        self.assertEqual(os.readlink(self.repo / "link"), "a.txt")

    def test_commits_made_by_the_job_are_included(self):
        self.checkout()
        self.change()
        git(self.work, "add", "-A")
        git(self.work, "-c", "user.name=j", "-c", "user.email=j@example.com",
            "commit", "-qm", "by the job")
        self.assertEqual(self.capture(), 4)

    def test_no_changes(self):
        self.checkout()
        self.assertEqual(self.capture(), 0)
        self.assertEqual(self.header["base-tree"], self.header["result-tree"])
        changes.apply_to_worktree(self.repo, self.patch, self.header)
        self.assertFalse(gitops.is_dirty(self.repo))

    @unittest.skipIf(os.name == "nt", "the hook is a shell script")
    def test_git_config_written_by_the_job_is_not_used(self):
        self.checkout()
        self.change()
        marker = self.root / "leaked"
        hook = self.root / "hook.sh"
        hook.write_text(f'#!/bin/sh\necho "$CT_SECRET" > "{marker}"\n')
        hook.chmod(0o755)
        git(self.work, "config", "core.fsmonitor", str(hook))
        self.assertEqual(self.capture(), 4)
        self.assertFalse(marker.exists())

    def test_oversized_patch_and_time_limit(self):
        self.checkout()
        self.change()
        with mock.patch.object(changes, "MAX_PATCH_BYTES", 100):
            with self.assertRaisesRegex(changes.ChangesError, "gitignore"):
                self.capture()
        with mock.patch.object(changes, "CAPTURE_SECONDS", 0):
            with self.assertRaisesRegex(changes.ChangesError, "gave up"):
                self.capture()


class ApplyTests(CaptureCase):
    def setUp(self):
        super().setUp()
        self.checkout()
        self.change()
        self.capture()

    def test_dry_run_changes_nothing(self):
        changes.apply_to_worktree(self.repo, self.patch, self.header,
                                  dry_run=True)
        changes.apply_to_branch(self.repo, self.patch, self.header, "out", "m",
                                dry_run=True)
        self.assertFalse(gitops.is_dirty(self.repo))
        self.assertEqual(git(self.repo, "branch", "--list", "out"), "")

    def test_diverged_worktree_is_refused(self):
        (self.repo / "other.txt").write_bytes(b"later edit\n")
        with self.assertRaisesRegex(changes.ChangesError,
                                    r"other\.txt.*--branch"):
            changes.apply_to_worktree(self.repo, self.patch, self.header)
        self.assertEqual((self.repo / "a.txt").read_bytes(), b"one\ntwo\n")

    def test_ignored_local_file_is_not_overwritten(self):
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text("*.bin\n", encoding="utf-8")
        target = self.repo / "new dir" / "快照.bin"
        target.parent.mkdir()
        target.write_bytes(b"precious")
        with self.assertRaises(gitops.GitError):
            changes.apply_to_worktree(self.repo, self.patch, self.header)
        self.assertEqual(target.read_bytes(), b"precious")
        self.assertEqual((self.repo / "a.txt").read_bytes(), b"one\ntwo\n")

    def test_branch_leaves_a_diverged_worktree_alone(self):
        (self.repo / "a.txt").write_bytes(b"later edit\n")
        sha = changes.apply_to_branch(self.repo, self.patch, self.header,
                                      "out", "msg")
        self.assertEqual((self.repo / "a.txt").read_bytes(), b"later edit\n")
        self.assertEqual(git(self.repo, "rev-parse", "--abbrev-ref", "HEAD"),
                         "main")
        self.assertEqual(git(self.repo, "rev-parse", "out"), sha)
        self.assertEqual(git(self.repo, "rev-parse", "out^"), self.sha)
        self.assertEqual(gitops.tree_sha(self.repo, "out"),
                         self.header["result-tree"])
        with self.assertRaisesRegex(changes.ChangesError, "already exists"):
            changes.apply_to_branch(self.repo, self.patch, self.header,
                                    "out", "msg")
        with self.assertRaisesRegex(changes.ChangesError, "invalid branch"):
            changes.apply_to_branch(self.repo, self.patch, self.header,
                                    "bad..name", "msg")

    def test_branch_needs_the_submitted_commit(self):
        other = self.root / "other"
        other.mkdir()
        git(other, "init", "-q")
        with self.assertRaisesRegex(changes.ChangesError, "not in this repo"):
            changes.apply_to_branch(other, self.patch, self.header, "out", "m")

    def test_patch_that_does_not_reproduce_the_tree_is_refused(self):
        self.header["result-tree"] = "0" * 40
        with self.assertRaisesRegex(changes.ChangesError, "reproduce"):
            changes.apply_to_worktree(self.repo, self.patch, self.header)
        self.assertFalse(gitops.is_dirty(self.repo))

    def test_unknown_format(self):
        self.patch.write_bytes(b"calltable-diff: 9\n\n")
        with self.assertRaisesRegex(changes.ChangesError, "upgrade"):
            changes.read_header(self.patch)


class HubFieldTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.hub = Hub(make_config(Path(tmp.name)))
        self.addCleanup(self.hub.store.close)
        self.body = {"project": "demo", "host": next(iter(self.hub.config.hosts)),
                     "cmd": ["true"], "description": "capture test",
                     "sha": "a" * 40}

    def test_field_is_stored_validated_and_sent_to_the_executor(self):
        self.assertEqual(self.hub.create_job(self.body)["capture_diff"], "")
        job = self.hub.create_job({**self.body, "capture_diff": "always"})
        self.assertEqual(job["capture_diff"], "always")
        self.assertEqual(self.hub._exec_payload(job)["capture_diff"], "always")
        for bad in ("yes", True, ["always"]):
            with self.assertRaises(ValueError):
                self.hub.create_job({**self.body, "capture_diff": bad})

    def test_field_is_part_of_the_idempotency_fingerprint(self):
        from calltable.db import IdempotencyConflict
        body = {**self.body, "idempotency_key": "k"}
        self.hub.create_job(body)
        with self.assertRaises(IdempotencyConflict):
            self.hub.create_job({**body, "capture_diff": "success"})


if __name__ == "__main__":
    unittest.main()
