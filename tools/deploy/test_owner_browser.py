import argparse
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
                    "revocationConfigMap": "test-crl", "browser": {"image": self.image}}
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

    def test_native_services_have_private_credentials_and_no_public_listener(self):
        root = "/opt/owner-browser"
        _, data = browser.native_service("macos", root, "browser", 8098)
        launch = plistlib.loads(data)
        self.assertEqual(launch["LimitLoadToSessionType"], "Aqua")
        self.assertNotIn("EnvironmentVariables", launch)
        args = launch["ProgramArguments"]
        self.assertIn("native", args)
        self.assertIn("--temporary-sessions", args)
        self.assertIn("127.0.0.1", args)
        self.assertIn(root + "/credentials", args)
        _, data = browser.native_service("linux", root, "browser", 8098)
        for setting in (b"--display x11", b"LoadCredential=host-token:", b"LoadCredential=ai-token:",
                        b"User=browser", b"--host 127.0.0.1", b"PrivateTmp=yes", b"ProtectSystem=strict"):
            self.assertIn(setting, data)
        for path, user in [("/", "root"), ("rel", "svc"), ("/with%u", "svc"), ("/a/../b", "svc"),
                           ("/a\nExecStart=other", "svc"), (root, "bad name")]:
            with self.assertRaises(ValueError):
                browser.native_service("linux", path, user, 8098)

    def test_stages_a_single_site_from_an_immutable_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "site").write_text(json.dumps({"placements": ["kubernetes"]}))
            (root / "storage").write_text(json.dumps(self.storage))
            (root / "runtime").write_text(json.dumps(self.runtime))
            args = argparse.Namespace(site=root / "site", output=root / "candidate", enterprise=root, revision="b" * 40,
                                      image=self.image, crl_config_map="issuer", storage=root / "storage",
                                      runtime=root / "runtime", target="macos", root=None, account=None, port=None)
            with self.assertRaisesRegex(ValueError, "not enabled"):
                browser.stage(args)
            args.target = "kubernetes"
            with patch("subprocess.check_output", return_value=b'{"defaultAction":"SCMP_ACT_ERRNO"}') as run:
                browser.stage(args)
                self.assertEqual(run.call_args.args[0][-1], args.revision + ":deploy/ai-dev-browser/seccomp-chrome.json")
                self.assertEqual(set(p.name for p in args.output.iterdir()), {"user-runtime.json", "browser.json", "release.json"})
                with self.assertRaises(FileExistsError):
                    browser.stage(args)
                args.revision = "main"
                with self.assertRaisesRegex(ValueError, "Pin"):
                    browser.stage(args)


if __name__ == "__main__":
    unittest.main()
