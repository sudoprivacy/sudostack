import argparse
import hashlib
import json
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import patch

import owner_browser as browser


class OwnerBrowserTest(unittest.TestCase):
    def setUp(self):
        self.image = "registry.example.net/site/ai-dev-browser-worker@sha256:" + "7" * 64
        self.storage = {"kind": "StorageClass", "reclaimPolicy": "Retain",
                        "volumeBindingMode": "WaitForFirstConsumer", "metadata": {"name": "retained-local"}}
        self.runtime = {"kind": "RuntimeClass", "handler": "runsc", "metadata": {"name": "gvisor-installed"}}

    def test_runtime_storage_image_and_issuer_are_explicit(self):
        expected = {"runtimeClassName": "gvisor-installed", "storageClass": "retained-local",
                    "revocationConfigMap": "test-crl", "browser": {"image": self.image, "controller": True}}
        self.assertEqual(browser.placement(self.runtime, self.storage, self.image, "test-crl"), expected)
        for runtime, storage, image, issuer in [
            (dict(self.runtime, handler="runc"), self.storage, self.image, "issuer"),
            (self.runtime, dict(self.storage, reclaimPolicy="Delete"), self.image, "issuer"),
            (self.runtime, dict(self.storage, volumeBindingMode="Immediate"), self.image, "issuer"),
            (self.runtime, self.storage, "latest", "issuer"),
            (self.runtime, self.storage, self.image[:-1], "issuer"),
            (self.runtime, self.storage, self.image, "../outside"),
        ]:
            with self.subTest(runtime=runtime, storage=storage, image=image, issuer=issuer), self.assertRaises(ValueError):
                browser.placement(runtime, storage, image, issuer)

    def test_revocation_endpoint_requires_one_explicit_private_socket(self):
        args = (self.runtime, self.storage, self.image)
        for endpoint in ("10.0.0.1:1", "172.31.255.255:65535", "100.64.0.1:7801", "[fd00::4]:7801"):
            fragment = browser.placement(*args, endpoint=endpoint)
            self.assertEqual(fragment["revocationEndpoint"], endpoint)
            self.assertNotIn("revocationConfigMap", fragment)
        with self.assertRaises(ValueError):
            browser.placement(*args, "issuer", endpoint="10.42.0.1:7801")
        for endpoint in (None, "", "issuer:7801", "https://10.0.0.1:1", "169.254.169.254:80", "127.0.0.1:1",
                         "100.128.0.1:1", "8.8.8.8:1", "10.0.0.1:0", "[fd00::4]:65536", "[fd00::4%en0]:1",
                         "[::ffff:a00:1]:7801", "[fc::1]:7801",
                         "[10.0.0.1]:1", "10.0.0.1:01", "10.0.0.1:1\n", "fd00::4:1"):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                browser.placement(*args, endpoint=endpoint)

    def test_native_release_stages_the_execution_adapter_from_one_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "site").write_text(json.dumps({"placements": ["macos", "linux"]}))

            manifest = b"container_serve.py\nengine_browser.py\nnew_module.py\n"

            def pinned(command, **kwargs):
                if "ls-tree" in command:
                    self.assertEqual(command[-2], "b" * 40)
                    return "160000 commit " + "a" * 40 + "\tai-dev-browser\n"
                self.assertTrue(command[-1].startswith("b" * 40 + ":deploy/ai-dev-browser/"))
                if command[-1].endswith("/runtime-files.txt"):
                    return manifest
                return ("--credential-directory --native-accounts " + command[-1]).encode()

            for target in ["macos", "linux"]:
                args = argparse.Namespace(site=root / "site", output=root / target, enterprise=root,
                                          revision="b" * 40, image=None, crl_config_map=None, crl_endpoint=None, storage=None,
                                          runtime=None, target=target, root="/opt/owner-browser",
                                          account="browser", engine_account="engine", port=None, controller_ip=None)
                args.crl_endpoint = "10.42.0.1:7801"
                with self.assertRaisesRegex(ValueError, "no Kubernetes options"):
                    browser.stage(args)
                args.crl_endpoint = None
                for invalid in (b"../other.py", b"test_example.py", b"container_serve.py", b""):
                    with patch("subprocess.check_output", return_value=manifest + invalid + b"\n"):
                        with self.assertRaisesRegex(ValueError, "adapter manifest"):
                            browser.stage(args)
                    self.assertFalse(args.output.exists())
                with patch("subprocess.check_output", side_effect=[b"container_serve.py", b"--credential-directory"]):
                    with self.assertRaisesRegex(ValueError, "native identity"):
                        browser.stage(args)
                self.assertFalse(args.output.exists())
                with patch("subprocess.check_output", side_effect=pinned):
                    browser.stage(args)
                native = json.loads((args.output / "native.json").read_text())
                self.assertEqual((native["account"], native["engineAccount"]), ("browser", "engine"))
                files = json.loads((args.output / "release.json").read_bytes())["sha256"]
                for script in manifest.decode().splitlines():
                    name = "adapter/" + script
                    self.assertEqual(files[name], hashlib.sha256((args.output / name).read_bytes()).hexdigest())
                self.assertNotIn("credentials", files)

    def test_native_services_have_private_credentials_and_no_public_listener(self):
        root = "/opt/owner-browser"
        _, data = browser.native_service("macos", root, "browser", 8098, engine_account="engine")
        launch = plistlib.loads(data)
        self.assertEqual(launch["LimitLoadToSessionType"], "Aqua")
        self.assertNotIn("EnvironmentVariables", launch)
        args = launch["ProgramArguments"]
        self.assertIn("native", args)
        pos = args.index("--native-accounts")
        self.assertEqual(args[pos+1:pos+3], ["browser", "engine"])
        self.assertIn("--temporary-sessions", args)
        self.assertIn("127.0.0.1", args)
        self.assertIn(root + "/credentials", args)
        _, data = browser.native_service("linux", root, "browser", 8098, engine_account="engine")
        for setting in (b"--display x11", b"LoadCredential=host-token:", b"LoadCredential=ai-token:",
                        b"User=browser", b"--native-accounts browser engine", b"--host 127.0.0.1", b"PrivateTmp=yes", b"ProtectSystem=strict"):
            self.assertIn(setting, data)
        for path, user in [("/", "root"), ("rel", "svc"), ("/with%u", "svc"), ("/a/../b", "svc"),
                           ("/a\nExecStart=other", "svc"), (root, "bad name")]:
            with self.assertRaises(ValueError):
                browser.native_service("linux", path, user, 8098, engine_account="engine")

    def test_linux_worker_has_a_finite_task_budget_for_concurrent_chrome_sessions(self):
        for controller in (None, "100.65.21.1"):
            with self.subTest(controller=controller):
                _, data = browser.native_service("linux", "/opt/owner-browser", "browser", 8098,
                                                 engine_account="engine", controller_ip=controller)
                service = data.decode().split("[Service]\n", 1)[1].split("[Install]", 1)[0]
                self.assertEqual([line for line in service.splitlines() if line.startswith("TasksMax=")],
                                 ["TasksMax=1024"])

    def test_native_services_reject_missing_root_or_shared_engine_accounts(self):
        for target in ("macos", "linux"):
            for engine in (None, "", "root", "browser", "not valid", "-bad", "bad\nname"):
                with self.subTest(target=target, engine=engine), self.assertRaises(ValueError):
                    browser.native_service(target, "/opt/adb", "browser", 8098, engine_account=engine)

    def test_controller_requires_a_separate_private_address(self):
        for target in ("linux", "macos"):
            def service(ip=None, port=8098):
                return browser.native_service(target, "/opt/adb", "browser", port, engine_account="engine", controller_ip=ip)[1]

            self.assertNotIn(b"--controller", service())
            result = service("100.65.21.1")
            for expected in (b"--controller-ip", b"100.65.21.1", b"/opt/adb/controller-tls", b"127.0.0.1"):
                self.assertIn(expected, result)
            for invalid in ("0.0.0.0", "::", "8.8.8.8", "name", "127.0.0.1", "fc00::1%bad"):
                with self.assertRaises(ValueError):
                    service(invalid)
            with self.assertRaises(ValueError):
                service("10.0.0.1", port=8099)

    def test_stages_a_single_site_from_an_immutable_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "site").write_text(json.dumps({"placements": ["kubernetes"]}))
            (root / "storage").write_text(json.dumps(self.storage))
            (root / "runtime").write_text(json.dumps(self.runtime))
            args = argparse.Namespace(site=root / "site", output=root / "candidate", enterprise=root, revision="b" * 40,
                                      image=self.image, crl_config_map="issuer", crl_endpoint=None, storage=root / "storage",
                                      runtime=root / "runtime", target="macos", root=None, account=None, engine_account=None, port=None, controller_ip=None)
            with self.assertRaisesRegex(ValueError, "not enabled"):
                browser.stage(args)
            args.target = "kubernetes"
            args.engine_account = "engine"
            with self.assertRaisesRegex(ValueError, "for Kubernetes"):
                browser.stage(args)
            args.engine_account = None
            with patch("subprocess.check_output", return_value=b"old worker"):
                with self.assertRaisesRegex(ValueError, "private Pod controller"):
                    browser.stage(args)
                self.assertFalse(args.output.exists())

            def source(command):
                if command[-1].endswith("/container_serve.py"):
                    return b"AI_DEV_BROWSER_CONTROLLER_POD_IP"
                return b'{"defaultAction":"SCMP_ACT_ERRNO"}'

            with patch("subprocess.check_output", side_effect=source) as run:
                browser.stage(args)
                self.assertTrue(json.loads((args.output / "user-runtime.json").read_text())["browser"]["controller"])
                self.assertEqual(run.call_args.args[0][-1], args.revision + ":deploy/ai-dev-browser/seccomp-chrome.json")
                self.assertEqual(set(p.name for p in args.output.iterdir()), {"user-runtime.json", "browser.json", "release.json"})
                with self.assertRaises(FileExistsError):
                    browser.stage(args)
                args.output = root / "direct"
                args.crl_config_map = None
                args.crl_endpoint = "10.42.0.1:7801"
                browser.stage(args)
                fragment = json.loads((args.output / "user-runtime.json").read_text())
                self.assertEqual(fragment["revocationEndpoint"], args.crl_endpoint)
                self.assertNotIn("revocationConfigMap", fragment)
                args.revision = "main"
                with self.assertRaisesRegex(ValueError, "Pin"):
                    browser.stage(args)


if __name__ == "__main__":
    unittest.main()
