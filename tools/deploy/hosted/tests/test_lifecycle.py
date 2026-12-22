"""Existing installs, upgrades and the Enterprise console address (no target host needed)."""
from __future__ import annotations
import io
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

    def __init__(self, env: dict[str, str] | None, console_http: str = "200"):
        self.env = env
        self.console_http = console_http
        self.scripts: list[str] = []

    def __call__(self, p, target, script, **kw):
        self.scripts.append(script)
        if "state=present" in script:
            if self.env is None:
                return SimpleNamespace(stdout="state=missing\n", stderr="", returncode=0)
            body = "state=present\n" + "".join(f"{k}={v}\n" for k, v in self.env.items())
            return SimpleNamespace(stdout=body, stderr="", returncode=0)
        if "/health/ready" in script:
            return SimpleNamespace(stdout=self.console_http, stderr="", returncode=0)
        return SimpleNamespace(stdout="200", stderr="", returncode=0)


class FakeTunnel:
    def __init__(self, *a, **kw):
        self.base = "http://127.0.0.1:18088"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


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
        for name, value in reversed(self.patched):  # a name patched twice must end at its original
            setattr(ops, name, value)
        if self.saved is None:
            os.environ.pop("SUDOPRIVATE_STATE", None)
        else:
            os.environ["SUDOPRIVATE_STATE"] = self.saved
        self.tmp.cleanup()

    def patch(self, name, value):
        self.patched.append((name, getattr(ops, name)))
        setattr(ops, name, value)

    def healthcheck(self, version: str, fake: FakeRemote) -> dict:
        """Run healthcheck against a local site at `version` whose login and model test succeed."""
        self.target(mode="local", mosswork={"version": version, "port": 8088, "bind": "0.0.0.0",
                                            "installDir": "/opt/moss-server"})
        answers = {"/api/providers/active-model": {"provider_name": "SudoRouter", "model": "m"},
                   "/api/admin/providers": [{"id": 1, "name": "SudoRouter"}], "/test": {"ok": True}}
        http_json = hc.http_json
        hc.http_json = lambda method, url, *a, **kw: next(v for k, v in answers.items() if url.endswith(k))
        self.addCleanup(setattr, hc, "http_json", http_json)
        self.patch("remote", fake)
        self.patch("Tunnel", FakeTunnel)
        self.patch("mosswork_login", lambda p, base, creds: "token")
        self.patch("admin_credentials", lambda p, target, info: {"username": "admin"})
        return ops.act_healthcheck(self.p, SimpleNamespace())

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

    def test_release_without_console_is_left_alone(self):
        self.target(mosswork={"version": "v0.0.11", "port": 8088, "bind": "0.0.0.0", "installDir": "/opt/moss-server"})
        fake = FakeRemote({"MOSSWORK_RELEASE_TAG": "v0.0.11", "MOSSWORK_PORT": "8088"})
        self.patch("remote", fake)
        self.assertEqual(ops.act_console_configure(self.p, SimpleNamespace(host=None))["console"], False)
        self.assertFalse(any("start.sh" in x or "LAN_HOST=" in x for x in fake.scripts), "no restart, no rewrite")

    def test_healthcheck_passes_on_a_release_without_console(self):
        fake = FakeRemote({"MOSSWORK_RELEASE_TAG": "v0.0.11", "MOSSWORK_PORT": "8088"}, console_http="000")
        result = self.healthcheck("v0.0.11", fake)
        self.assertTrue(result["_ok"])
        self.assertIsNone(result["console_ready"])
        self.assertFalse(any("/health/ready" in x for x in fake.scripts), "nothing to probe")

    def test_healthcheck_fails_when_the_console_is_down(self):
        version = self.lock["mosswork"]["version"]
        env = {"MOSSWORK_RELEASE_TAG": version, "MOSSWORK_ENTERPRISE_PORT": "8780",
               "MOSSWORK_ENTERPRISE_LAN_HOST": "10.0.0.20"}
        down = self.healthcheck(version, FakeRemote(env, console_http="000"))
        self.assertEqual((down["console_ready"], down["_ok"]), (False, False))
        up = self.healthcheck(version, FakeRemote(env))
        self.assertEqual((up["console_ready"], up["_ok"], up["console_url"]), (True, True, "http://10.0.0.20:8780"))

    def test_healthcheck_probes_the_console_when_settings_are_unreadable(self):
        fake = FakeRemote(None, console_http="000")
        result = self.healthcheck(self.lock["mosswork"]["version"], fake)
        self.assertFalse(result["_ok"], "the pinned release ships the console, so a missing one is a failure")
        self.assertTrue(any(":8780/health/ready" in x for x in fake.scripts))

    def site(self):
        self.target(mosswork={"version": "v0.0.19", "port": 8088, "bind": "0.0.0.0", "installDir": "/opt/moss-server"})
        hc.write_private_json(self.p["secrets"] / ops.ADMIN_SECRET,
                              {"username": "admin", "password": "initial-pw", "source": "initial-admin.json"})

    def login_server(self, accepted: str, calls: list):
        """Mosswork's /api/auth/login: 401 unless the password is `accepted`."""
        def http_json(method, url, body=None, **kw):
            calls.append(body)
            if body["password"] != accepted:
                raise hc.HttpError(401, {"code": "AUTH_FAILED", "message": "invalid credentials"}, url)
            return {"access_token": "t"}
        original = hc.http_json
        hc.http_json = http_json
        self.addCleanup(setattr, hc, "http_json", original)

    def saved_admin(self) -> dict:
        return json.loads((self.p["secrets"] / ops.ADMIN_SECRET).read_text())

    def test_rejected_password_is_never_retried(self):
        self.site()
        calls: list = []
        self.login_server("changed-pw", calls)
        with self.assertRaises(ops.OpsError) as first:
            ops.mosswork_login(self.p, "http://127.0.0.1:1", ops.admin_credentials(self.p, {}, {}))
        message = str(first.exception)
        self.assertIn(f"{self.p['workspace'] / 'actions' / 'ops'} mosswork-admin-password", message)
        self.assertIn("不要在对话中发送密码", message)
        self.assertNotIn("initial-pw", message)
        self.assertTrue(self.saved_admin()["stale"])
        with self.assertRaises(ops.OpsError) as second:
            ops.admin_credentials(self.p, {}, {})
        self.assertIn("mosswork-admin-password", str(second.exception))
        self.assertEqual(len(calls), 1, "a stale password must not reach Mosswork again (lockout)")

    def answer_prompts(self, username: str, password: str, tty: bool = True):
        stdin = io.StringIO(username + "\n")
        stdin.isatty = lambda: tty
        stdout = io.StringIO()
        stdout.isatty = lambda: tty
        for name, value in (("stdin", stdin), ("stdout", stdout)):
            self.addCleanup(setattr, sys, name, getattr(sys, name))
            setattr(sys, name, value)
        original = ops.getpass.getpass
        ops.getpass.getpass = lambda prompt="": password
        self.addCleanup(setattr, ops.getpass, "getpass", original)
        self.patch("Tunnel", FakeTunnel)
        return stdout

    def test_user_saves_the_current_password_after_it_is_checked(self):
        self.site()
        hc.write_private_json(self.p["secrets"] / ops.ADMIN_SECRET,
                              {"username": "admin", "password": "initial-pw", "stale": True})
        calls: list = []
        self.login_server("changed-pw", calls)
        stdout = self.answer_prompts("", "changed-pw")
        result = ops.act_mosswork_admin_password(self.p, SimpleNamespace())
        self.assertEqual(self.saved_admin(), {"username": "admin", "password": "changed-pw", "source": "user"})
        self.assertEqual(oct((self.p["secrets"] / ops.ADMIN_SECRET).stat().st_mode & 0o777), "0o600")
        self.assertNotIn("changed-pw", json.dumps(result) + stdout.getvalue(), "the password is never echoed")
        self.assertEqual(ops.admin_credentials(self.p, {}, {})["password"], "changed-pw")

    def test_wrong_password_from_the_user_changes_nothing(self):
        self.site()
        before = self.saved_admin()
        self.login_server("changed-pw", [])
        self.answer_prompts("admin", "typo")
        with self.assertRaises(ops.OpsError):
            ops.act_mosswork_admin_password(self.p, SimpleNamespace())
        self.assertEqual(self.saved_admin(), before)

    def test_password_command_needs_the_users_terminal(self):
        self.site()
        calls: list = []
        self.login_server("x", calls)
        self.answer_prompts("admin", "x", tty=False)
        with self.assertRaises(ops.OpsError):
            ops.act_mosswork_admin_password(self.p, SimpleNamespace())
        self.assertEqual(calls, [])

    def test_password_command_is_user_only(self):
        self.assertNotIn("mosswork-admin-password", hc.ACTIONS, "the guard must refuse it to the agent")
        self.assertIn("mosswork-admin-password", ops.HANDLERS)

    def test_guard_knows_the_new_actions(self):
        for action in ("mosswork-adopt", "mosswork-upgrade", "console-configure"):
            self.assertIn(action, hc.ACTIONS)
            self.assertNotIn(action, hc.READ_ONLY_ACTIONS, "changes need the user's approval in semi-auto mode")


if __name__ == "__main__":
    unittest.main()
