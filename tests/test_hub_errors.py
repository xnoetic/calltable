"""hub 的错误分类（issue #48）与公开接口、keep ref 清理日志（issue #51）。"""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import subprocess
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest import mock

from calltable import gitops
from tests.test_http_bounds import TOKEN, HttpBoundsCase


def run_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


class HubCase(HttpBoundsCase):
    stall = 5.0

    def call(self, method: str, path: str, data: bytes | None = None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data, method=method,
            headers={"Authorization": f"Bearer {TOKEN}"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read()

    def make_bundle(self) -> tuple[Path, Path]:
        repo = self.root / "repo"
        repo.mkdir()
        run_git(repo, "init", "-q", "-b", "main")
        for index in range(2):
            (repo / "f.txt").write_text(f"{index}\n" * 200, encoding="utf-8")
            run_git(repo, "add", ".")
            run_git(repo, "commit", "-q", "-m", str(index))
        path = self.root / "good.bundle"
        run_git(repo, "bundle", "create", str(path), "main")
        return repo, path


class QueryIntegerTests(HubCase):
    BAD = ("abc", "-1", "1.5", "1_0", "%D9%A3", "9" * 19, "9" * 30)

    def routes(self) -> list[tuple[str, str, str]]:
        job = self.job()["id"]
        return [("GET", "/api/jobs", "limit"),
                ("GET", f"/api/jobs/{job}/logs", "offset"),
                ("GET", "/api/projects/demo/commits", "limit"),
                ("POST", "/api/projects/demo/bundle/part?upload_id="
                         + uuid.uuid4().hex, "offset")]

    def test_invalid_and_out_of_range_values_are_400(self):
        for method, path, name in self.routes():
            for value in self.BAD:
                with self.subTest(path=path, value=value[:20]):
                    sep = "&" if "?" in path else "?"
                    status, body = self.call(
                        method, f"{path}{sep}{name}={value}",
                        b"" if method == "POST" else None)
                    self.assertEqual(status, 400, body)
                    self.assertIn(name, json.loads(body)["error"])

    def test_default_empty_and_valid_values_still_work(self):
        for method, path, name in self.routes():
            sep = "&" if "?" in path else "?"
            for suffix in ("", f"{sep}{name}=", f"{sep}{name}=0"):
                with self.subTest(path=path, suffix=suffix):
                    status, body = self.call(method, path + suffix,
                                             b"" if method == "POST" else None)
                    self.assertEqual(status, 200, body)

    def test_limits_and_offsets_keep_their_meaning(self):
        job = self.job()["id"]
        self.job()
        self.hub.store.append_log(job, b"hello")
        for query, count in (("", 2), ("?limit=1", 1), ("?limit=0", 0),
                             ("?limit=2147483647", 2)):
            body = json.loads(self.call("GET", "/api/jobs" + query)[1])
            self.assertEqual(len(body["jobs"]), count, query)
        self.assertEqual(self.call("GET", f"/api/jobs/{job}/logs?offset=2"),
                         (200, b"llo"))
        _repo, bundle = self.make_bundle()
        self.assertEqual(self.call("POST", "/api/projects/demo/bundle",
                                   bundle.read_bytes())[0], 200)
        for query, count in (("", 2), ("?limit=1", 1), ("?limit=20000", 2)):
            body = json.loads(self.call(
                "GET", "/api/projects/demo/commits" + query)[1])
            self.assertEqual(len(body["commits"]), count, query)


class BundleErrorTests(HubCase):
    def upload(self, data: bytes, chunked: bool):
        """返回 (状态码, 错误文字, hub 日志)。"""
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            if chunked:
                upload_id = uuid.uuid4().hex
                status, body = self.call(
                    "POST", f"/api/projects/demo/bundle/part?upload_id={upload_id}",
                    data)
                self.assertEqual(status, 200, body)
                status, body = self.call(
                    "POST", "/api/projects/demo/bundle/finalize",
                    json.dumps({"upload_id": upload_id}).encode())
            else:
                status, body = self.call("POST", "/api/projects/demo/bundle", data)
        return status, json.loads(body).get("error", ""), log.getvalue()

    def assert_nothing_left(self):
        self.assertEqual(list(self.hub.bundles.iterdir()), [])
        self.assertEqual(list(self.hub.upload_dir.iterdir()), [])

    def test_bad_bundles_are_400(self):
        repo, good = self.make_bundle()
        thin = self.root / "thin.bundle"
        run_git(repo, "bundle", "create", str(thin), "main~1..main")
        whole = good.read_bytes()
        corrupt = bytearray(whole)
        corrupt[-60] ^= 0xFF
        cases = {"not a bundle": b"garbage", "missing prerequisite": thin.read_bytes(),
                 "truncated": whole[:-80], "corrupt pack": bytes(corrupt)}
        for chunked in (False, True):
            for name, data in cases.items():
                with self.subTest(name, chunked=chunked):
                    status, error, _log = self.upload(data, chunked)
                    self.assertEqual(status, 400, error)
                    self.assertIn("bundle rejected", error)
                    self.assert_nothing_left()

    def test_hub_side_failures_are_500_and_logged(self):
        _repo, good = self.make_bundle()
        data = good.read_bytes()
        full_disk = gitops.GitError("git fetch failed", "",
                                    "fatal: write error: No space left on device")
        real_git = gitops.git

        def failing_fetch(args, *rest, **kwargs):
            if "fetch" in args:
                raise full_disk
            return real_git(args, *rest, **kwargs)

        patches = {
            "database": lambda: mock.patch.object(
                self.hub.store, "add_bundle",
                side_effect=sqlite3.OperationalError("disk I/O error")),
            "mirror": lambda: mock.patch.object(
                gitops, "ensure_mirror", side_effect=PermissionError("denied")),
            "timeout": lambda: mock.patch.object(
                gitops, "ensure_mirror", side_effect=TimeoutError("lock")),
            "value error": lambda: mock.patch.object(
                self.hub.store, "add_bundle", side_effect=ValueError("bug")),
            "full disk": lambda: mock.patch.object(gitops, "git", failing_fetch),
        }
        for chunked in (False, True):
            for name, patch in patches.items():
                with self.subTest(name, chunked=chunked), patch():
                    status, error, log = self.upload(data, chunked)
                    self.assertEqual(status, 500, error)
                    self.assertNotIn("rejected", error)
                    self.assertIn("not registered", log)
                    self.assertIn("demo", log)
                    self.assert_nothing_left()
        self.assertEqual(self.upload(data, True)[0], 200)

    def test_broken_mirror_is_not_blamed_on_the_bundle(self):
        _repo, good = self.make_bundle()
        mirror = self.hub.mirror_dir / "demo.git"
        mirror.mkdir(parents=True)
        (mirror / "HEAD").write_text("broken\n", encoding="utf-8")
        status, error, log = self.upload(good.read_bytes(), False)
        self.assertEqual(status, 500, error)
        self.assertIn("not registered", log)


class PublicInterfaceTests(HubCase):
    def test_stopping_follows_close(self):
        self.assertFalse(self.hub.stopping)
        self.assertFalse(self.hub.wait_stop(0.0))
        self.hub.close()
        self.assertTrue(self.hub.stopping)
        self.assertTrue(self.hub.wait_stop(0.0))

    def test_warn_prints_each_message_once(self):
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            for message in ("one", "one", "two"):
                self.hub.warn(message)
        self.assertEqual(log.getvalue(),
                         "[hub] WARNING: one\n[hub] WARNING: two\n")

    def test_cloudrun_does_not_touch_private_hub_members(self):
        for name in ("cloudrun.py", "provider.py", "kibotos.py"):
            with self.subTest(name):
                source = (Path(gitops.__file__).parent / name).read_text(
                    encoding="utf-8")
                self.assertNotRegex(source, r"\bhub\._[a-z]")


class PruneKeepRefsTests(HubCase):
    def mirror(self, name: str) -> Path:
        path = self.hub.mirror_dir / f"{name}.git"
        gitops.ingest_bundle(path, self.bundle)
        sha = run_git(self.repo, "rev-parse", "main")
        gitops.git(["-C", str(path), "update-ref",
                    f"refs/calltable/keep/{sha}", sha])
        return path

    def setUp(self):
        super().setUp()
        self.repo, self.bundle = self.make_bundle()
        self.hub.keep_ref_seconds = -60

    def janitor(self) -> str:
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            self.hub.janitor_once()
        return log.getvalue()

    def test_a_broken_mirror_is_logged_and_the_rest_are_pruned(self):
        good = [self.mirror("aaa"), self.mirror("zzz")]
        broken = self.hub.mirror_dir / "mmm.git"
        broken.mkdir()
        (broken / "HEAD").write_text("broken\n", encoding="utf-8")
        log = self.janitor()
        self.assertIn("mmm.git", log)
        self.assertIn("GitError", log)
        self.assertNotIn("aaa.git", log)
        for path in good:
            self.assertEqual(gitops.keep_refs(path), [])

    def test_a_ref_that_cannot_be_deleted_is_reported(self):
        path = self.mirror("demo")
        head = gitops.keep_refs(path)[0]["ref"]
        (path / (head + ".lock")).write_text("", encoding="utf-8")
        log = self.janitor()
        self.assertIn("demo.git", log)
        self.assertIn("1 keep ref(s) not deleted", log)
        self.assertEqual(len(gitops.keep_refs(path)), 1)
