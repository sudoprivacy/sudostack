"""Existing installs, upgrades and the Enterprise console address (no target host needed)."""
from __future__ import annotations
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "lib"))
import hosted_common as hc  # noqa: E402
import ops  # noqa: E402

READY = {"os": "Linux", "arch": "x86_64", "sudo": "root", "docker": "Docker 29", "compose": "Docker Compose v5",
         "docker_running": "yes", "has_curl": "yes", "has_tar": "yes", "has_sha256sum": "yes",
         "mem_kb": str(16 << 20), "disk_free_kb": str(100 << 20), "docker_root_free_kb": str(100 << 20),
         "router_http": "401", "github_http": "200", "port_busy": "1"}


class FakeRemote:
    """Answers the probes the actions send and records every script."""

    def __init__(self, env: dict[str, str] | None):
        self.env = env
        self.scripts: list[str] = []

    def __call__(self, p, target, script, **kw):
        self.scripts.append(script)
        if "state=present" in script:
            if self.env is None:
                return SimpleNamespace(stdout="state=missing\n", stderr="", returncode=0)
            body = "state=present\n" + "".join(f"{k}={v}\n" for k, v in self.env.items())
            return SimpleNamespace(stdout=body, stderr="", returncode=0)
        return SimpleNamespace(stdout="200", stderr="", returncode=0)


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = os.environ.get("SUDOPRIVATE_STATE")
        os.environ["SUDOPRIVATE_STATE"] = str(Path(self.tmp.name) / "state")
        self.p = hc.paths()
        hc.ensure_dirs(self.p)
        self.lock = hc.load_lock(HERE)
        self.patched: list[tuple[str, object]] = []

    def tearDown(self):
        for name, value in self.patched:
            setattr(ops, name, value)
        if self.saved is None:
            os.environ.pop("SUDOPRIVATE_STATE", None)
        else:
            os.environ["SUDOPRIVATE_STATE"] = self.saved
        self.tmp.cleanup()

    def patch(self, name, value):
        self.patched.append((name, getattr(ops, name)))
        setattr(ops, name, value)

    def target(self, **extra):
        target = {"mode": "ssh", "host": "10.0.0.20", "user": "ops", "port": 22, "is_root": False, **extra}
        hc.write_private_json(self.p["target"], target)
        return target

    def test_existing_install_is_judged_by_version(self):
        wanted = self.lock["mosswork"]["version"]
        status = lambda version: {c["check"]: c for c in ops.evaluate(
            {**READY, "existing_install": "yes", "installed_version": version}, self.lock, 8088)}["已有安装"]
        self.assertEqual(status(wanted)["status"], "ok")
        self.assertIn("mosswork-adopt", status(wanted)["detail"])
        self.assertEqual(status("v0.0.11")["status"], "warn")
        self.assertIn("mosswork-upgrade", status("v0.0.11")["detail"])
        self.assertEqual(status("v9.0.0")["status"], "fail")
        self.assertEqual(status("")["status"], "fail")

    def test_disk_check_uses_the_smaller_of_opt_and_docker(self):
        checks = {c["check"]: c["status"] for c in ops.evaluate(
            {**READY, "existing_install": "no", "docker_root_free_kb": str(10 << 20)}, self.lock, 8088)}
        self.assertEqual(checks["磁盘"], "fail")

    def test_upgrade_backs_up_then_runs_the_pinned_installer(self):
        self.target(mosswork={"version": "v0.0.11", "port": 8088, "bind": "0.0.0.0", "installDir": "/opt/moss-server"})
        fake = FakeRemote({"MOSSWORK_RELEASE_TAG": "v0.0.11", "MOSSWORK_PORT": "9000", "MOSSWORK_BIND_ADDRESS": "0.0.0.0"})
        jobs = []
        self.patch("remote", fake)
        self.patch("start_job", lambda p, target, name, script: jobs.append((name, script)) or "started")
        result = ops.act_mosswork_upgrade(self.p, SimpleNamespace(backup_dir="/srv/moss-server-backups", skip_backup=False))
        self.assertEqual((result["from"], result["to"]), ("v0.0.11", self.lock["mosswork"]["version"]))
        name, script = jobs[0]
        self.assertEqual(name, "mosswork-upgrade")
        self.assertLess(script.index("umask 077"), script.index("tar -C /opt -czf"), "backups hold keys")
        self.assertLess(script.index("stop.sh"), script.index("tar -C /opt -czf"))
        self.assertLess(script.index("tar -C /opt -czf"), script.index("install-moss-server.sh --version"))
        self.assertIn(f"echo '{self.lock['mosswork']['installerSha256']}  install-moss-server.sh' | sha256sum -c -", script)
        self.assertIn("--install-dir /opt/moss-server --upgrade", script)
        self.assertNotIn("--port", script.split("install-moss-server.sh --version")[1], "upgrade keeps the site's own port")
        pending = json.loads(self.p["target"].read_text())["mosswork_pending"]
        self.assertEqual((pending["port"], pending["upgradedFrom"]), (9000, "v0.0.11"))

    def test_upgrade_refuses_missing_newer_or_current_installs(self):
        self.target()
        self.patch("start_job", lambda *a: self.fail("no job expected"))
        args = SimpleNamespace(backup_dir="/b", skip_backup=False)
        self.patch("remote", FakeRemote(None))
        with self.assertRaises(ops.OpsError):
            ops.act_mosswork_upgrade(self.p, args)
        self.patch("remote", FakeRemote({"MOSSWORK_RELEASE_TAG": "v9.0.0"}))
        with self.assertRaises(ops.OpsError):
            ops.act_mosswork_upgrade(self.p, args)
        self.patch("remote", FakeRemote({"MOSSWORK_RELEASE_TAG": self.lock["mosswork"]["version"]}))
        self.assertTrue(ops.act_mosswork_upgrade(self.p, args)["skipped"])

    def test_skip_backup_runs_only_the_installer(self):
        self.target()
        jobs = []
        self.patch("remote", FakeRemote({"MOSSWORK_RELEASE_TAG": "v0.0.11"}))
        self.patch("start_job", lambda p, target, name, script: jobs.append(script) or "started")
        ops.act_mosswork_upgrade(self.p, SimpleNamespace(backup_dir="/b", skip_backup=True))
        self.assertNotIn("stop.sh", jobs[0])

    def test_adopt_records_the_installed_release(self):
        self.target()
        version = self.lock["mosswork"]["version"]
        self.patch("remote", FakeRemote({"MOSSWORK_RELEASE_TAG": version, "MOSSWORK_PORT": "18088"}))
        ops.act_mosswork_adopt(self.p, SimpleNamespace())
        self.assertEqual(json.loads(self.p["target"].read_text())["mosswork"]["port"], 18088)
        self.patch("remote", FakeRemote({"MOSSWORK_RELEASE_TAG": "v0.0.11"}))
        with self.assertRaises(ops.OpsError):
            ops.act_mosswork_adopt(self.p, SimpleNamespace())

    def test_console_uses_the_address_users_open(self):
        info = {"version": "v0.0.19", "port": 8088, "bind": "0.0.0.0", "installDir": "/opt/moss-server"}
        self.target(mosswork=info)
        fake = FakeRemote({"MOSSWORK_RELEASE_TAG": "v0.0.19", "MOSSWORK_ENTERPRISE_PORT": "8780"})
        self.patch("remote", fake)
        result = ops.act_console_configure(self.p, SimpleNamespace(host=None))
        self.assertEqual(result["url"], "http://10.0.0.20:8780")
        self.assertIn("MOSSWORK_ENTERPRISE_LAN_HOST=10.0.0.20", fake.scripts[-1])
        self.assertIn("/opt/moss-server/start.sh", fake.scripts[-1])

    def test_console_on_the_control_host_uses_its_lan_address(self):
        self.target(mode="local", inspected={"primary_ipv4": "192.168.1.7"},
                    mosswork={"version": "v0.0.19", "port": 8088, "bind": "0.0.0.0", "installDir": "/opt/moss-server"})
        self.patch("remote", FakeRemote({"MOSSWORK_RELEASE_TAG": "v0.0.19"}))
        self.assertEqual(ops.act_console_configure(self.p, SimpleNamespace(host=None))["url"], "http://192.168.1.7:8780")

    def test_console_keeps_https_and_rejects_bad_hosts(self):
        info = {"version": "v0.0.19", "port": 8088, "bind": "0.0.0.0", "installDir": "/opt/moss-server"}
        self.target(mosswork=info)
        self.patch("remote", FakeRemote({"MOSSWORK_ENTERPRISE_ORIGIN": "https://enterprise.example.com"}))
        self.assertFalse(ops.act_console_configure(self.p, SimpleNamespace(host=None))["changed"])
        self.patch("remote", FakeRemote({"MOSSWORK_ENTERPRISE_LAN_HOST": "10.0.0.20"}))
        self.assertFalse(ops.act_console_configure(self.p, SimpleNamespace(host=None))["changed"])
        self.patch("remote", FakeRemote({}))
        with self.assertRaises(ops.OpsError):
            ops.act_console_configure(self.p, SimpleNamespace(host="evil;rm -rf /"))

    def test_guard_knows_the_new_actions(self):
        for action in ("mosswork-adopt", "mosswork-upgrade", "console-configure"):
            self.assertIn(action, hc.ACTIONS)
            self.assertNotIn(action, hc.READ_ONLY_ACTIONS, "changes need the user's approval in semi-auto mode")


if __name__ == "__main__":
    unittest.main()
