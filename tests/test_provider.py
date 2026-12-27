"""通用按需 provider 层：多 provider 共存、API 字段、两步拉起、清理重试。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from calltable import cloudrun, gitrelay, provider
from calltable.config import EPHEMERAL_PROVIDERS
from calltable.db import Store
from calltable.hub import CAPABILITIES, Handler, Hub, HubServer
from calltable.provider import (DRIVER_MODULES, EphemeralDriver,
                                EphemeralProvisioner, EphemeralSettings,
                                ExecutionStatus, LaunchSpec, ProviderError)
from calltable.util import now
from tests.helpers import make_config


class FakeSettings(EphemeralSettings):
    def cost(self, seconds, vcpu, mem_gib, disk_gib=0.0):
        return seconds * (vcpu + mem_gib + disk_gib) / 1000


class FakeDriver(EphemeralDriver):
    provider_name = "fake"
    display_name = "Fake Cloud"
    label = "fake"
    execution_label = "fake instance"
    retry_cancel = True
    can_find = True

    def __init__(self):
        self.launches: list[dict] = []
        self.cancelled: list[str] = []
        self.statuses: dict[str, ExecutionStatus] = {}
        #: 云端真实存在的实例：任务 id → 名字。
        self.cloud: dict[str, str] = {}
        self.fail_before_create: Exception | None = None
        self.fail_after_create: Exception | None = None
        self.during_launch = None
        self.cancel_error: Exception | None = None
        self.find_error: Exception | None = None

    def parse_settings(self, host, raw, *, hub_url):
        fields = {"hub_url": hub_url, "reconcile_interval": 0,
                  "cleanup_grace": 0, **raw}
        return FakeSettings(host=host, **fields)

    def launch_spec(self, settings, job, profile):
        return LaunchSpec("template", 2, 4, 20)

    def launch(self, settings, job, profile, *, env, task_timeout, on_created,
               is_closing):
        self.launches.append({"job": job["id"], "env": env,
                              "task_timeout": task_timeout})
        if self.fail_before_create:
            raise self.fail_before_create
        name = f"inst-{len(self.launches)}"
        self.cloud[job["id"]] = name
        on_created(name)
        if self.during_launch:
            self.during_launch(job, name)
        if self.fail_after_create:
            raise self.fail_after_create
        return name

    def describe(self, settings, execution):
        return self.statuses.get(execution, ExecutionStatus(False))

    def cancel(self, settings, execution):
        if self.cancel_error:
            raise self.cancel_error
        self.cancelled.append(execution)

    def find_execution(self, settings, job_id):
        if self.find_error:
            raise self.find_error
        return self.cloud.get(job_id, "")

    def extra_launch_env(self, settings, job, profile, *, relay, hub_token):
        return {"CALLTABLE_TOKEN": hub_token}

    def summary_extra(self, settings):
        return {"zone": "z1"}


class ProviderTestCase(unittest.TestCase):
    """一个 hub：常驻 h1、Cloud Run cr、假 provider fk。"""

    fake_config: dict = {}
    cloud_config: dict = {}

    def setUp(self):
        self.driver = FakeDriver()
        for patch in (
                mock.patch.dict(DRIVER_MODULES, {"fake": "fake_module"}),
                mock.patch("calltable.config.EPHEMERAL_PROVIDERS",
                           (*EPHEMERAL_PROVIDERS, "fake")),
                mock.patch.object(provider.importlib, "import_module",
                                  self._import)):
            patch.start()
            self.addCleanup(patch.stop)
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = make_config(self.root, hosts={
            "h1": {"slots": {"light": 1}},
            "cr": {"slots": {"light": 1}, "provider": "cloudrun",
                   "cloudrun": {"project": "p", **self.cloud_config}},
            "fk": {"slots": {"light": 2}, "provider": "fake",
                   "fake": dict(self.fake_config)},
        })
        self.config.raw["groups"] = {"pool": ["h1", "fk"]}
        self.cloud_api = mock.Mock(spec=cloudrun.CloudRunAPI)
        self.cloud_api.run_job.return_value = "exec-1"
        self.cloud_api.describe_execution.return_value = {}
        self.hub = Hub(self.config, provider_apis={"cloudrun": self.cloud_api,
                                                   "fake": self.driver})
        self.addCleanup(self.hub.store.close)
        self.addCleanup(self.hub.close)
        self.store = self.hub.store
        self.fake = self.hub.providers.get("fake")

    @staticmethod
    def _import(name):
        if name == "fake_module":
            return mock.Mock(create_provider=lambda hub, api: EphemeralProvisioner(
                hub, api))
        return cloudrun

    def submit(self, host="fk", targets=None):
        return self.store.create_job(
            project="demo", host=host, slot="light", cmd=["true"],
            locks=[], timeout=600, targets=targets or [host])

    def tick(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.fake.tick()
        return out.getvalue()

    def row(self, job_id):
        return next(r for r in self.store.cloud_executions()
                    if r["job_id"] == job_id)


class RegistryTests(ProviderTestCase):
    def test_ephemeral_providers_match_registered_drivers(self):
        self.assertEqual({*EPHEMERAL_PROVIDERS, "fake"}, set(DRIVER_MODULES))

    def test_static_only_hub_loads_nothing(self):
        config = make_config(self.root / "static",
                             hosts={"h1": {"slots": {"light": 1}}})
        hub = Hub(config)
        self.addCleanup(hub.store.close)
        self.addCleanup(hub.close)
        self.assertEqual(list(hub.providers), [])
        self.assertIsNone(hub.cloudrun)
        hub.providers_once()

    def test_each_provider_gets_its_own_thread(self):
        """一个 provider 卡在云端调用里，另一个照常跑。"""
        self.config.raw["janitor_interval"] = 0.05
        release, stuck, other = (threading.Event() for _ in range(3))

        def block():
            stuck.set()
            release.wait(20)

        with mock.patch.object(self.hub.cloudrun, "tick", block), \
                mock.patch.object(self.fake, "tick", other.set):
            self.hub.providers.start()
            try:
                self.assertTrue(stuck.wait(10))
                self.assertTrue(other.wait(10))
                self.assertEqual(
                    {t.name for t in self.hub.providers.threads.values()},
                    {"hub-provider-cloudrun", "hub-provider-fake"})
            finally:
                release.set()
                self.hub._stop.set()
                for thread in self.hub.providers.threads.values():
                    thread.join(10)

    def test_group_keeps_one_on_demand_host_across_providers(self):
        profiles = Path(self.config.profiles_dir)
        profiles.mkdir(parents=True, exist_ok=True)
        for host in ("cr", "fk"):
            (profiles / f"demo@{host}.json").write_text(
                json.dumps({"name": f"demo@{host}"}), encoding="utf-8")
        self.hub.profiles = provider_profiles(profiles)
        self.assertEqual(self.hub._group_targets("pool", "demo", ["cr", "fk"]),
                         ["cr"])
        self.assertEqual(self.hub._group_targets("pool", "demo", ["fk", "cr"]),
                         ["fk"])

    def test_mixed_group_warns_at_start(self):
        self.config.raw["groups"] = {"pool": ["cr", "fk"]}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            hub = Hub(self.config, provider_apis={"fake": FakeDriver()})
        self.addCleanup(hub.store.close)
        self.addCleanup(hub.close)
        self.assertIn("lists several on-demand hosts (cr, fk)", out.getvalue())


def provider_profiles(path):
    from calltable.profiles import load_profiles
    return load_profiles(path)


class ApiTests(ProviderTestCase):
    def get(self, path):
        request = urllib.request.Request(
            self.url + path,
            headers={"Authorization": f"Bearer {self.config.token}"})
        with urllib.request.urlopen(request, timeout=10) as resp:
            return json.loads(resp.read())

    def test_endpoints(self):
        self.assertIn("providers", CAPABILITIES)
        server = HubServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        server.hub = self.hub
        self.url = f"http://127.0.0.1:{server.server_address[1]}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        both = self.get("/api/providers")["hosts"]
        self.assertEqual(set(both), {"cr", "fk"})
        self.assertEqual(both["fk"]["provider"], "fake")
        self.assertEqual(both["fk"]["display_name"], "Fake Cloud")
        self.assertEqual(both["fk"]["zone"], "z1")
        only = self.get("/api/providers?provider=fake")["hosts"]
        self.assertEqual(set(only), {"fk"})
        self.assertEqual(
            self.get("/api/providers?provider=nope")["hosts"], {})
        old = self.get("/api/cloudrun")["hosts"]
        self.assertEqual(set(old), {"cr"})
        self.assertNotIn("provider", old["cr"])
        self.assertEqual(old["cr"]["project"], "p")

    def test_hosts_view_fields(self):
        hosts = {h["name"]: h for h in self.hub.hosts_view()}
        self.assertEqual(hosts["cr"]["cloudrun"], hosts["cr"]["provider_state"])
        self.assertEqual(hosts["cr"]["provider_display"], "Cloud Run")
        self.assertEqual(hosts["fk"]["provider"], "fake")
        self.assertTrue(hosts["fk"]["on_demand"])
        self.assertNotIn("cloudrun", hosts["fk"])
        self.assertNotIn("provider", hosts["h1"])


class BudgetTests(ProviderTestCase):
    fake_config = {"monthly_budget_usd": None}

    def test_no_cap(self):
        self.store.cloud_record_launch("old", "fk", cloud_job="t", vcpu=1e6,
                                       memory_gib=0, launched=now() - 60)
        self.assertEqual(self.fake.status("fk"), "ready")
        summary = self.fake.summary()["fk"]
        self.assertFalse(summary["over_budget"])
        self.assertIsNone(summary["monthly_budget_usd"])
        job = self.submit()
        self.tick()
        self.assertEqual([x["job"] for x in self.driver.launches], [job["id"]])

    def test_disk_counts(self):
        at = now()
        with mock.patch.object(provider, "month_start", return_value=at - 1000):
            self.store.cloud_record_launch("d", "fk", cloud_job="t", vcpu=0,
                                           memory_gib=0, disk_gib=5,
                                           launched=at - 100)
            self.assertAlmostEqual(self.fake.month_spend("fk", at), 0.5, places=3)


class LaunchTests(ProviderTestCase):
    def test_success(self):
        states = []
        self.driver.during_launch = lambda job, name: states.append(
            (self.row(job["id"])["state"], self.row(job["id"])["execution"]))
        job = self.submit()
        self.tick()
        self.assertEqual(states, [("creating", "inst-1")])
        row = self.row(job["id"])
        self.assertEqual((row["state"], row["disk_gib"]), ("launched", 20))
        self.assertEqual(self.driver.launches[0]["env"]["CALLTABLE_TOKEN"],
                         self.config.token)

    def test_attach_during_launch_is_not_undone(self):
        self.driver.during_launch = lambda job, name: self.store.attach_job(
            job["id"], "fk", "w1")
        job = self.submit()
        self.tick()
        self.assertEqual(self.row(job["id"])["state"], "attached")

    def test_failure_after_create_deletes_and_requeues(self):
        self.driver.fail_after_create = ProviderError("not ready")
        job = self.submit(targets=["fk", "h1"])
        self.tick()
        self.assertEqual(self.driver.cancelled, ["inst-1"])
        row = self.row(job["id"])
        self.assertEqual(row["state"], "failed")
        self.assertIsNotNone(row["ended"])
        job = self.store.job(job["id"])
        self.assertEqual((job["status"], job["targets"]), ("queued", ["h1"]))
        self.assertEqual(self.fake.status("fk"), "cooling_down")

    def test_failed_delete_is_retried_until_it_succeeds(self):
        self.driver.fail_after_create = ProviderError("not ready")
        self.driver.cancel_error = ProviderError("503")
        job = self.submit()
        self.tick()
        self.assertEqual(self.store.job(job["id"])["status"], "error")
        row = self.row(job["id"])
        self.assertEqual((row["state"], row["ended"]), ("cleanup", None))
        self.tick()
        self.assertIsNone(self.row(job["id"])["ended"])
        self.driver.cancel_error = None
        self.tick()
        self.assertEqual(self.driver.cancelled, ["inst-1"])
        self.assertIsNotNone(self.row(job["id"])["ended"])

    def test_cleanup_gives_up_after_the_cloud_side_expiry(self):
        self.driver.fail_after_create = ProviderError("not ready")
        self.driver.cancel_error = ProviderError("503")
        job = self.submit()
        self.tick()
        self.store.conn.execute("UPDATE cloud_executions SET launched=launched-?",
                                (4 * 3600,))
        self.tick()
        row = self.row(job["id"])
        self.assertIsNotNone(row["ended"])
        self.assertIn("inst-1 was never confirmed deleted", row["note"])

    def test_attached_despite_a_launch_error_is_kept(self):
        self.driver.during_launch = lambda job, name: self.store.attach_job(
            job["id"], "fk", "w1")
        self.driver.fail_after_create = ProviderError("no ack")
        job = self.submit()
        self.tick()
        self.assertEqual(self.store.job(job["id"])["status"], "running")
        self.assertEqual(self.driver.cancelled, [])

    def test_attached_without_recorded_execution_is_not_failed(self):
        # 建实例响应丢失（没来得及 on_created），但执行器已经连上来了：
        # 不能把正在跑的任务标成 error，也留着记录让对账去查回实例名。
        def fail_after_attach(settings, job, profile, *, env, task_timeout,
                              on_created, is_closing):
            self.store.attach_job(job["id"], "fk", "w1")
            raise ProviderError("timeout", maybe_created=True)

        job = self.submit()
        with mock.patch.object(self.driver, "launch", side_effect=fail_after_attach):
            self.tick()
        self.assertEqual(self.store.job(job["id"])["status"], "running")
        self.assertIsNone(self.row(job["id"])["ended"])
        self.assertEqual(self.driver.cancelled, [])

    def test_extra_launch_env_uses_effective_hub_token(self):
        job = self.submit()
        with mock.patch.dict(os.environ, {"CALLTABLE_TOKEN": "env-override"}):
            self.tick()
        self.assertEqual(self.driver.launches[-1]["env"]["CALLTABLE_TOKEN"],
                         "env-override")

    def test_unknown_create_outcome_is_looked_up(self):
        self.driver.fail_before_create = ProviderError("timeout",
                                                       maybe_created=True)
        job = self.submit()
        self.tick()
        self.assertEqual(self.row(job["id"])["state"], "cleanup")
        self.driver.cloud[job["id"]] = "inst-late"
        self.tick()
        self.assertEqual(self.driver.cancelled, ["inst-late"])
        self.assertIsNotNone(self.row(job["id"])["ended"])

    def test_definite_create_failure_closes_at_once(self):
        self.driver.fail_before_create = ProviderError("quota")
        job = self.submit()
        self.tick()
        self.assertEqual(self.row(job["id"])["state"], "failed")

    def test_unusable_config_fails_the_job_without_a_record(self):
        job = self.submit()
        with mock.patch.object(self.driver, "launch_spec",
                               side_effect=ValueError("no template")):
            self.tick()
        self.assertEqual(self.store.job(job["id"])["error"],
                         "fake launch failed: no template")
        self.assertEqual(self.store.cloud_executions(), [])


class ReconcileTests(ProviderTestCase):
    def launched(self, **kwargs):
        job = self.submit(**kwargs)
        self.tick()
        return self.store.job(job["id"])

    def finish(self, job):
        self.store.finish(job["id"], status="succeeded", exit_code=0)

    def test_cleanup_grace(self):
        job = self.launched()
        self.fake.settings["fk"].cleanup_grace = 100
        self.finish(job)
        self.tick()
        self.assertEqual(self.driver.cancelled, [])
        self.fake.settings["fk"].cleanup_grace = 0
        self.tick()
        self.assertEqual(self.driver.cancelled, ["inst-1"])

    def test_default_grace_is_timeout_grace(self):
        settings = FakeSettings(host="x", timeout_grace=7)
        self.assertEqual(settings.cleanup_delay(), 7)
        self.assertEqual(self.hub.cloudrun.settings["cr"].cleanup_delay(), 300)

    def test_failed_cancel_keeps_the_record_open(self):
        job = self.launched()
        self.finish(job)
        self.driver.cancel_error = ProviderError("503")
        self.tick()
        self.assertEqual(self.row(job["id"])["state"], "cleanup")
        self.driver.cancel_error = None
        self.tick()
        self.assertEqual(self.row(job["id"])["state"], "cancelled")

    def test_stopped_instance_is_still_deleted(self):
        job = self.launched()
        self.driver.statuses["inst-1"] = ExecutionStatus(
            True, "stopped: expired", needs_cleanup=True)
        self.tick()
        self.assertEqual(self.driver.cancelled, ["inst-1"])
        self.assertIn("stopped: expired", self.store.job(job["id"])["error"])

    def test_lost_name_is_recovered(self):
        job = self.launched()
        self.store.cloud_update(job["id"], execution="", state="launching")
        self.tick()
        self.assertEqual(self.row(job["id"])["execution"], "inst-1")
        self.finish(job)
        self.tick()
        self.assertEqual(self.driver.cancelled, ["inst-1"])

    def test_lost_name_stays_open_while_lookup_fails(self):
        job = self.launched()
        self.store.cloud_update(job["id"], execution="", state="launching")
        self.finish(job)
        self.driver.find_error = ProviderError("503")
        self.tick()
        self.assertIsNone(self.row(job["id"])["ended"])
        self.driver.find_error = None
        self.tick()
        self.assertEqual(self.driver.cancelled, ["inst-1"])

    def test_requeued_job_running_elsewhere_is_left_alone(self):
        """hub 在「放回队列」和「关记录」之间退出，任务已经在 h1 上跑。"""
        job = self.launched(targets=["fk", "h1"])
        self.store.requeue_unattached(job["id"], "fk", note="x")
        self.store.touch_host("h1")
        self.assertEqual(self.store.claim("h1", "w-h1")["id"], job["id"])
        self.tick()
        self.assertEqual(self.driver.cancelled, ["inst-1"])
        self.assertEqual(self.store.job(job["id"])["status"], "running")


class MigrationTests(unittest.TestCase):
    def test_disk_gib_is_added_to_an_old_database(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "hub.sqlite3"
            Store(path).close()
            conn = sqlite3.connect(path)
            conn.execute("ALTER TABLE cloud_executions DROP COLUMN disk_gib")
            conn.execute("INSERT INTO cloud_executions(job_id, host, launched) "
                         "VALUES('a', 'cr', 1)")
            conn.commit()
            conn.close()
            store = Store(path)
            self.addCleanup(store.close)
            self.assertEqual(store.cloud_executions()[0]["disk_gib"], 0)


class RelaySectionTests(unittest.TestCase):
    def test_errors_name_the_section_and_repr_hides_the_token(self):
        with self.assertRaisesRegex(ValueError, r"^kibotos\.git\.url "):
            gitrelay.GitRelay.from_profile(
                {"git": {"url": "ssh://git@example.com/o/r"}}, section="kibotos")
        relay = gitrelay.GitRelay("https://e.com/o/r", "https://e.com/o/r",
                                  token="sekret")
        self.assertNotIn("sekret", repr(relay))


if __name__ == "__main__":
    unittest.main()
