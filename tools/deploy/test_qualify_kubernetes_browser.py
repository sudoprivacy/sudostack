import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import qualify_kubernetes_browser as kube


class QualificationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "checks").mkdir()
        placement = {"browser": {"image": "pinned"}, "runtimeClassName": "gvisor", "storageClass": "retained"}
        data = {"user-runtime.json": json.dumps(placement).encode(),
                "checks/verify_control.py": b"control", "checks/verify_profile.py": b"profile"}
        for path, content in data.items():
            (self.root / path).write_bytes(content)
        hashes = {p: hashlib.sha256(c).hexdigest() for p, c in data.items()}
        (self.root / "release.json").write_text(json.dumps({"placement": "kubernetes", "sha256": hashes}))
        self.worker = {"name": kube.WORKER, "image": "pinned",
                       "env": [{"name": "AI_DEV_BROWSER_ALLOW_LOOPBACK_NAV", "value": "1"}]}
        self.worker["volumeMounts"] = [{"name": "browser-profiles", "mountPath": "/var/lib/adb-profiles"}]
        self.runtime = {"name": "runtime", "volumeMounts": [{"name": "data", "mountPath": "/data"}]}
        self.pod = {
            "metadata": {"uid": "original"},
            "spec": {"runtimeClassName": "gvisor", "containers": [self.worker, self.runtime],
                     "volumes": [{"name": v, "persistentVolumeClaim": {"claimName": v}}
                                 for v in ("data", "browser-profiles")]},
            "status": {"containerStatuses": [{"name": n, "ready": True, "containerID": n}
                                             for n in ("runtime", kube.WORKER)]},
        }
        self.claims = {"data": "nexus-uid", "browser-profiles": "profiles-uid"}
        self.volumes = {"data": "nexus-volume", "browser-profiles": "profiles-volume"}
        self.get = self.start_patch("subprocess.check_output", side_effect=self.resource)
        self.run = self.start_patch("subprocess.run", side_effect=self.probe)

    def probe(self, command, **kwargs):
        result = {"private_display_checked": True} if kwargs["input"] == b"control" else {"phase": command[-2]}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(result))

    def start_patch(self, *args, **kwargs):
        mock = patch(*args, **kwargs)
        self.addCleanup(mock.stop)
        return mock.start()

    def resource(self, command, **kwargs):
        self.assertEqual(command[:6], ["kubectl", "--context", "fixture", "--namespace", "isolated", "get"])
        kind, name = command[6:8]
        if kind == "pod":
            self.assertEqual(name, "owner")
            return json.dumps(self.pod)
        self.assertEqual(kind, "pvc")
        return json.dumps({"metadata": {"uid": self.claims[name]}, "status": {"phase": "Bound"},
                           "spec": {"storageClassName": "retained", "volumeName": self.volumes[name]}})

    def qualify(self, receipt=None):
        return kube.qualify(self.root, "fixture", "isolated", "owner", receipt)

    def test_two_phases_use_one_marker_and_only_the_staged_scripts(self):
        first = self.qualify()
        self.pod["metadata"]["uid"] = "replacement"
        second = self.qualify(json.loads(json.dumps(first)))
        self.assertEqual(first["run"], second["run"])
        self.assertEqual(first["binding"], second["binding"])
        self.assertNotIn("containerID", json.dumps(first))
        prefix = ["kubectl", "--context", "fixture", "--namespace", "isolated", "exec", "-i", "owner",
                  "-c", kube.WORKER, "--", "python3", "-IB", "-"]
        self.assertEqual([(call.args[0], call.kwargs["input"]) for call in self.run.call_args_list], [
            (prefix + ["--check-display"], b"control"),
            (prefix + ["first", first["run"]], b"profile"),
            (prefix + ["recreated", first["run"]], b"profile"),
        ])

    def test_unchanged_pod_replaced_claim_or_other_receipt_never_execute(self):
        first = self.qualify()
        self.run.reset_mock()
        with self.assertRaises(ValueError):
            self.qualify(first)
        self.pod["metadata"]["uid"] = "replacement"
        for bad in ({}, dict(first, run=""), dict(first, phase="recreated"),
                    dict(first, binding=dict(first["binding"], release="other"))):
            with self.assertRaises(ValueError):
                self.qualify(bad)
        for volume in self.claims:
            with patch.dict(self.claims, {volume: "new"}), self.assertRaises(ValueError):
                self.qualify(first)
        self.run.assert_not_called()

    def test_claim_identity_and_persistent_volume_must_both_survive(self):
        first = self.qualify()
        self.run.reset_mock()
        self.pod["metadata"]["uid"] = "replacement"
        for volumes, change in [(self.claims, {"data": ""}), (self.volumes, {"browser-profiles": ""}),
                                (self.volumes, {"data": self.volumes["browser-profiles"]})]:
            with patch.dict(volumes, change), self.assertRaises(ValueError):
                self.qualify()
        with patch.dict(self.volumes, {"data": "replacement"}), self.assertRaisesRegex(ValueError, "same candidate"):
            self.qualify(first)
        self.run.assert_not_called()

    def test_wrong_mounts_fail_before_first_probe(self):
        for container, peer in [(self.runtime, self.worker), (self.worker, self.runtime)]:
            mount = container["volumeMounts"][0]
            for mounts in ([], [dict(mount, readOnly=True)], [dict(mount, mountPath="/elsewhere")],
                           [dict(mount, subPath="nested")], [mount, *peer["volumeMounts"]]):
                with patch.dict(container, {"volumeMounts": mounts}), self.assertRaisesRegex(ValueError, "mount"):
                    self.qualify()
        self.run.assert_not_called()

    def test_refuse_wrong_placement_and_tampered_probes(self):
        for obj, change in [(self.pod["spec"], {"runtimeClassName": "runc"}), (self.worker, {"image": "other"}),
                            (self.worker, {"env": []}), (self.pod["metadata"], {"deletionTimestamp": "now"}),
                            (self.claims, {"data": self.claims["browser-profiles"]})]:
            with patch.dict(obj, change), self.assertRaises(ValueError):
                self.qualify()
        self.get.reset_mock()
        (self.root / "checks/verify_profile.py").write_bytes(b"other")
        with self.assertRaisesRegex(ValueError, "digest"):
            self.qualify()
        self.get.assert_not_called()
        self.run.assert_not_called()

    def test_probe_failure_or_mid_check_restart_produces_no_receipt(self):
        self.run.side_effect = subprocess.CalledProcessError(1, "kubectl")
        with self.assertRaises(subprocess.CalledProcessError):
            self.qualify()
        self.run.assert_called_once()
        self.run.side_effect = None
        self.run.return_value.stdout = b""
        with self.assertRaises(ValueError):
            self.qualify()

        def restart(*args, **kwargs):
            self.pod["status"]["containerStatuses"][0]["containerID"] = "new"
            return self.probe(*args, **kwargs)

        self.run.side_effect = restart
        with self.assertRaisesRegex(ValueError, "changed during"):
            self.qualify()
