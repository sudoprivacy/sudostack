import hashlib
import json
import os
from pathlib import Path
import plistlib
import signal
import sys
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import owner_browser
import qualify_macos_browser as probe


class BrowserQualificationTest(unittest.TestCase):
    def setUp(self):
        self.native = {"root": "/opt/owner-browser", "account": "desktop", "engineAccount": "ops"}
        self.env = {"HOME": "/private/tmp/demo/home", "AI_DEV_BROWSER_ALLOW_LOOPBACK_NAV": "1"}
        _, raw = owner_browser.native_service("macos", self.native["root"], "desktop", 8098,
                                              engine_account="ops", controller_ip="10.0.0.9")
        self.job = plistlib.loads(raw)

    def test_qualification_uses_only_disposable_paths_and_loopback(self):
        self.job["EnvironmentVariables"] = {"OTHER": "live"}
        self.job["Sockets"] = {"listener": {"SockServiceName": "8099"}}
        launch = probe.isolated_job(self.job, self.native, Path("/private/tmp/demo"), 59102, self.env)
        args = launch["ProgramArguments"]
        self.assertNotEqual(launch["Label"], self.job["Label"])
        self.assertEqual(launch["EnvironmentVariables"], {"AI_DEV_BROWSER_ALLOW_LOOPBACK_NAV": "1"})
        self.assertEqual(self.env["HOME"], "/private/tmp/demo/home")
        self.assertNotIn("Sockets", launch)
        self.assertNotIn("KeepAlive", launch)
        self.assertIn("--controller-ip", self.job["ProgramArguments"])
        for value in ("--controller-ip", "10.0.0.9", "8098", "controller-tls", self.native["root"]):
            self.assertNotIn(value, str(launch))
        self.assertEqual(args[args.index("--host") + 1], "127.0.0.1")
        self.assertEqual(args[args.index("--port") + 1], "59102")
        self.assertEqual(args[args.index("--native-accounts") + 1:args.index("--native-accounts") + 3],
                         ["desktop", "ops"])
        for path in ("credentials", "profiles", "run", "adapter/container_serve.py"):
            self.assertIn("/private/tmp/demo/" + path, args)

    def test_rejects_unexpected_bind_or_account(self):
        for original, replacement in (("127.0.0.1", "0.0.0.0"), ("ops", "other")):
            with self.subTest(original=original), self.assertRaises(ValueError):
                args = [replacement if part == original else part for part in self.job["ProgramArguments"]]
                probe.isolated_job(dict(self.job, ProgramArguments=args), self.native, Path("/tmp/demo"), 59102, self.env)

    def test_staged_paths_must_bind_the_account_to_the_installation(self):
        for suffix in ("venv/bin/python3", "adapter/container_serve.py", "profiles", "run", "credentials"):
            args = self.job["ProgramArguments"].copy()
            args[args.index(self.native["root"] + "/" + suffix)] = "/another/" + suffix
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, "staged root"):
                probe.staged_arguments(dict(self.job, ProgramArguments=args), self.native)

    def test_inspect_loaded_arguments_without_exposing_job_environment(self):
        args = self.job["ProgramArguments"]
        state = "program = " + args[0] + "\narguments = {\n\t\t" + "\n\t\t".join(args) + "\n\t}\nsecret => private\npid = 123\n"
        for actual in (state, state.replace("program = ", "program = other"), state.replace("/profiles", "/elsewhere"), state.replace("arguments", "other"),
                       state.replace("--temporary-sessions", "--temporary-sessions\n\t\t--headless")):
            with patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=actual.encode())):
                if actual == state:
                    self.assertEqual(probe.job_pid("gui/501/job", args), 123)
                else:
                    with self.assertRaisesRegex(ValueError, "^Loaded browser arguments differ from the release$"):
                        probe.job_pid("gui/501/job", args)

    def test_running_worker_must_own_all_and_only_the_expected_listeners(self):
        fields = b"p123\nu501\nf5\nn10.0.0.9:8099\nf4\nn127.0.0.1:8098\n"
        with (patch.object(probe.os, "getuid", return_value=501, create=True),
              patch.object(probe.os, "stat", return_value=SimpleNamespace(st_uid=501)),
              patch.object(probe, "job_pid", return_value=123) as pid):
            for actual in (fields, fields.replace(b"p123", b"p456"), fields.replace(b"u501", b"u502"),
                           fields.replace(b"127.0.0.1", b"*"), fields.replace(b"n10.0.0.9:8099\n", b""),
                           fields + b"f6\nn*:8100\n"):
                with patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=actual)):
                    if actual == fields:
                        probe.verify_running(self.job)
                    else:
                        with self.assertRaisesRegex(ValueError, "listeners"):
                            probe.verify_running(self.job)
            with patch.object(probe, "owns_listeners", return_value=True):
                pid.side_effect = [123, 456]
                with self.assertRaisesRegex(ValueError, "changed"):
                    probe.verify_running(self.job)

    @staticmethod
    def installed_venv(root, pin):
        venv = root / "venv"
        site = venv / "lib/python3.13/site-packages"
        package = site / "ai_dev_browser"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("raise RuntimeError('must not import')")
        meta = site / "ai_dev_browser-0.1.dist-info"
        meta.mkdir()
        (meta / "METADATA").write_text("Name: ai-dev-browser\nVersion: 0.1+" + pin + "\n")
        (venv / "pyvenv.cfg").write_text("include-system-site-packages = false\n")
        (venv / "bin").mkdir()
        python = venv / "bin/python3"
        python.write_text("must not execute")
        python.chmod(0o755)
        return site

    def test_installed_sdk_requires_a_unique_local_distribution_without_running_it(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            pin = "a" * 40
            with self.assertRaises(ValueError):
                probe.check_installed_sdk(root, pin)
            site = self.installed_venv(root, pin)
            probe.check_installed_sdk(root, pin)
            with self.assertRaisesRegex(ValueError, "revision"):
                probe.check_installed_sdk(root, "b" * 40)
            before = site.stat()
            fake = site / "ai_dev_browser-1.0.dist-info"
            fake.mkdir()
            (fake / "METADATA").write_text("Name: ai-dev-browser\nVersion: 1.0+" + pin + "\n")
            # A fast installation can replace metadata within one clock tick.
            os.utime(site, ns=(before.st_atime_ns, before.st_mtime_ns))
            with self.assertRaisesRegex(ValueError, "exactly one"):
                probe.check_installed_sdk(root, pin)

    def test_installed_metadata_must_be_local_and_name_the_sdk(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            pin = "b" * 40
            site = self.installed_venv(root, pin)
            info = site / "ai_dev_browser-0.1.dist-info"
            meta = info / "METADATA"
            meta.write_text("Name: unrelated\nVersion: 0.1+" + pin + "\n")
            with self.assertRaisesRegex(ValueError, "distribution"):
                probe.check_installed_sdk(root, pin)
            meta.rename(root / "outside")
            meta.symlink_to(root / "outside")
            with self.assertRaisesRegex(ValueError, "local browser SDK metadata"):
                probe.check_installed_sdk(root, pin)
            info.rename(root / "other")
            info.symlink_to(root / "other", target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "exactly one"):
                probe.check_installed_sdk(root, pin)

    def test_installed_check_binds_loaded_job_to_the_persistent_login_item(self):
        with (tempfile.TemporaryDirectory() as folder,
              patch.object(Path, "home", return_value=Path(folder).resolve()),
              patch.object(probe, "installed_job", return_value=(self.native, self.job)),
              patch.object(probe.os, "getuid", return_value=501, create=True),
              patch.object(probe.subprocess, "check_output", return_value=b'disabled services = {\n}\n')):
            source = Path.home() / "Library/LaunchAgents" / probe.PLIST
            source.parent.mkdir(parents=True)
            with self.assertRaises(ValueError):
                probe.verify_installed(Path(folder))
            source.write_bytes(b"<?xml version='1.0'?><plist><dict>")
            with self.assertRaisesRegex(ValueError, "Invalid browser login item"):
                probe.verify_installed(Path(folder))
            for alternate in (dict(self.job, RunAtLoad=False),
                              dict(self.job, KeepAlive=False),
                              dict(self.job, ProgramArguments=[v.replace("/profiles", "/another")
                                                               for v in self.job["ProgramArguments"]]),
                              dict(self.job, EnvironmentVariables={"HOME": "/another"})):
                source.write_bytes(plistlib.dumps(alternate))
                with self.assertRaises(ValueError):
                    probe.verify_installed(Path(folder))
            source.write_bytes(plistlib.dumps(self.job, fmt=plistlib.FMT_BINARY))
            with patch.object(probe, "verify_running") as running:
                probe.verify_installed(Path(folder))
                running.assert_called_once_with(self.job, source=source)
            other = source.with_name("elsewhere")
            source.rename(other)
            source.symlink_to(other)
            with self.assertRaises(ValueError):
                probe.verify_installed(Path(folder))

    def test_login_override_is_specific_to_the_loaded_label_and_fails_closed(self):
        label = self.job["Label"]
        for raw, valid in [
            ('disabled services = {\n}', True),
            ('disabled services = {\n "' + label + '.other" => disabled\n}', True),
            ('disabled services = {\n "' + label + '" => enabled\n}', True),
            ('disabled services = {\n "' + label + '" => disabled\n}', False),
            ('disabled services = {\n "' + label + '" => unknown\n}', False),
            ('unexpected output', False),
        ]:
            with (self.subTest(raw=raw),
                  patch.object(probe.subprocess, "check_output", return_value=raw.encode()) as inspect):
                if valid:
                    probe.check_login_override("gui/501", label)
                else:
                    with self.assertRaises(ValueError):
                        probe.check_login_override("gui/501", label)
                self.assertEqual(inspect.call_args.args[0], ["/bin/launchctl", "print-disabled", "gui/501"])

    def test_loaded_source_must_match_before_and_after_listener_check(self):
        path = Path("/Users/test/Library/LaunchAgents") / probe.PLIST
        with (patch.object(probe.os, "getuid", return_value=501, create=True),
              patch.object(probe.os, "stat", return_value=SimpleNamespace(st_uid=501)),
              patch.object(probe, "owns_listeners", return_value=True),
              patch.object(probe, "job_pid", return_value=123) as pid):
            probe.verify_running(self.job, source=path)
            self.assertEqual([call.kwargs.get("source") for call in pid.call_args_list], [path, path])

    def test_installed_probe_only_reads_package_files_and_rejects_drift(self):
        lookup = SimpleNamespace(getpwnam=lambda name: SimpleNamespace(pw_uid=501))
        with (tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, {"pwd": lookup}),
              patch.object(probe.os, "getuid", return_value=501, create=True) as uid,
              patch.object(probe, "login_item", return_value=Path(folder) / probe.PLIST),
              patch.object(probe, "check_login_override"),
              patch.object(probe, "verify_running") as running):
            root = Path(folder).resolve()
            native = dict(self.native, root=str(root), aiDevBrowser="a" * 40)
            self.installed_venv(root, native["aiDevBrowser"])
            _, raw = owner_browser.native_service("macos", str(root), "desktop", 8098, engine_account="ops")
            job = plistlib.loads(raw)
            adapter = root / "adapter/container_serve.py"
            adapter.parent.mkdir()
            adapter.write_bytes(b"approved")
            files = {"adapter/container_serve.py": b"approved", "checks/verify_control.py": b"test"}
            with patch.object(probe, "release_files", return_value=(native, job, files)):
                probe.verify_installed(root)
                running.assert_called_once_with(job, source=Path(folder) / probe.PLIST)
                running.reset_mock()
                native["aiDevBrowser"] = "b" * 40
                with self.assertRaisesRegex(ValueError, "revision"):
                    probe.verify_installed(root)
                native["aiDevBrowser"] = "a" * 40
                uid.return_value = 502
                with self.assertRaisesRegex(ValueError, "staged browser account"):
                    probe.verify_installed(root)
                uid.return_value = 501
                adapter.write_bytes(b"modified")
                with self.assertRaisesRegex(ValueError, "adapter"):
                    probe.verify_installed(root)
                adapter.unlink()
                copy = root / "copy"
                copy.write_bytes(b"approved")
                adapter.symlink_to(copy)
                with self.assertRaisesRegex(ValueError, "adapter"):
                    probe.verify_installed(root)
                running.assert_not_called()

    def test_sdk_pin_must_match_metadata(self):
        rev = "a" * 40
        def check(version, direct=None):
            dist = SimpleNamespace(version=version, read_text=lambda _: json.dumps(direct or {}))
            probe.check_sdk(dist, rev)
        check("0.1+" + rev[:10])
        check("0.1", {"vcs_info": {"vcs": "git", "commit_id": rev}})
        for version in ("0.1", "0.1+aaaaaaa", "0.1+bbbbbbbbbb"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                check(version)
        with self.assertRaises(ValueError):
            check("0.1+" + rev, {"vcs_info": {"vcs": "git", "commit_id": "b" * 40}})

    def test_private_copy_rejects_changed_or_redirected_files(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            candidate = base / "candidate"
            (candidate / "checks").mkdir(parents=True)
            (candidate / "adapter").mkdir()
            files = {probe.PLIST: plistlib.dumps(self.job), "native.json": json.dumps(self.native).encode(),
                     "adapter/container_serve.py": b"worker", "checks/verify_profile.py": b"profile",
                     "checks/verify_control.py": b"control"}
            for name, content in files.items():
                (candidate / name).write_bytes(content)
            (candidate / "adapter/extra.py").touch()
            (candidate / "release.json").write_text(json.dumps({
                "placement": "macos", "sha256": {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}}))
            root = base / "private"
            root.mkdir()
            self.assertEqual(probe.verified_files(candidate, root), (self.native, self.job))
            self.assertFalse((root / "adapter/extra.py").exists())
            check = candidate / "checks/verify_control.py"
            check.write_text("modified")
            with self.assertRaisesRegex(ValueError, "Digest mismatch"):
                probe.verified_files(candidate, root)
            check.unlink()
            check.symlink_to(root / "checks/verify_control.py")
            with self.assertRaisesRegex(ValueError, "symlink"):
                probe.verified_files(candidate, root)

    @unittest.skipUnless(hasattr(signal, "SIGHUP"), "requires POSIX signals")
    def test_signal_during_probe_cannot_be_reported_as_success(self):
        # A pipe wait treats InterruptedError as a transient interruption.
        # Deliver the signal from the child after the parent starts reading.
        code = """
import signal, subprocess, sys
from qualify_macos_browser import interrupted
signal.signal(signal.SIGTERM, interrupted)
subprocess.run([sys.executable, '-c',
                'import os, signal, time; time.sleep(0.2); os.kill(os.getppid(), signal.SIGTERM)'],
               capture_output=True, check=True, timeout=4)
print('wrongly continued')
"""
        result = subprocess.run([sys.executable, "-B", "-c", code], cwd=Path(probe.__file__).parent,
                                capture_output=True, timeout=10)
        self.assertNotEqual(0, result.returncode)
        self.assertIn(b"Browser qualification interrupted", result.stderr)
        self.assertNotIn(b"wrongly continued", result.stdout)

    def test_failure_boots_out_only_the_temporary_job(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(probe.os, "getuid", return_value=501, create=True), \
                patch.object(probe, "idle", return_value=True), \
                patch.object(probe, "job_pid", side_effect=[None, 321, None]), \
                patch.object(probe, "wait_for", side_effect=[RuntimeError("not ready"), None]), \
                patch.object(subprocess, "run") as run:
            job = probe.isolated_job(self.job, self.native, Path(folder), 59102, self.env)
            with self.assertRaisesRegex(RuntimeError, "not ready"):
                with probe.service(Path(folder), job):
                    self.fail("a failed startup cannot run a probe")
            self.assertEqual(run.call_args_list[-1].args[0], ["/bin/launchctl", "bootout", "gui/501/" + job["Label"]])


if __name__ == "__main__":
    unittest.main()
