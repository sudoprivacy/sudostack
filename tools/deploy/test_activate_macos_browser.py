import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import activate_macos_browser as activation
import qualify_macos_browser as browser


@unittest.skipUnless(os.name == "posix", "requires POSIX login item ownership")
class BrowserActivationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve() / "LaunchAgents"
        self.path = self.directory / browser.PLIST
        self.job = {"Label": browser.PLIST.removesuffix(".plist"), "ProgramArguments": ["python", "adapter"]}
        self.confirm = Mock()
        self.launch = self.mock(subprocess, "run")
        self.pid = self.mock(browser, "job_pid")
        self.wait = self.mock(browser, "wait_for_job")

    def mock(self, target, name):
        replacement = patch.object(target, name)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def start(self):
        activation.start(self.job, self.directory, self.confirm)

    def test_publishes_once_and_verifies_the_loaded_job(self):
        self.pid.side_effect = [None, 45]
        self.start()
        self.assertEqual(plistlib.loads(self.path.read_bytes()), self.job)
        self.assertEqual(self.launch.call_args.args[0][1], "bootstrap")
        self.wait.assert_called_once_with(self.job)
        self.confirm.assert_called_once()
        self.assertEqual(self.pid.call_args.kwargs["source"], self.path)
        self.assertEqual(list(self.directory.iterdir()), [self.path])

    def test_refuses_existing_job_or_file_without_bootout(self):
        self.pid.return_value = 0  # A registered job can be waiting to restart.
        with self.assertRaises(ValueError):
            self.start()
        self.directory.mkdir()
        self.path.write_bytes(b"old")
        self.pid.return_value = None
        with self.assertRaises(ValueError):
            self.start()
        self.assertEqual(self.path.read_bytes(), b"old")
        self.launch.assert_not_called()

    def test_failed_bootstrap_does_not_touch_an_unrelated_job(self):
        self.pid.side_effect = [None, ValueError("another installation")]
        self.launch.side_effect = subprocess.TimeoutExpired("bootstrap", 15)
        with self.assertRaisesRegex(ValueError, "another installation"):
            self.start()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.launch.call_count, 1)
        self.assertEqual(self.pid.call_args.kwargs["source"], self.path)

    def test_failed_or_interrupted_check_restores_absence(self):
        for failure in (ValueError("identity changed"), SystemExit("interrupted")):
            self.pid.side_effect = [None, 34, None]
            self.confirm.side_effect = failure
            self.launch.reset_mock()
            with self.assertRaises(type(failure)):
                self.start()
            self.assertEqual([c.args[0][1] for c in self.launch.call_args_list], ["bootstrap", "bootout"])
            self.assertFalse(self.path.exists())

    def test_partial_registration_after_bootstrap_timeout_is_removed(self):
        self.pid.side_effect = [None, 0, None]
        self.launch.side_effect = [subprocess.TimeoutExpired("bootstrap", 15), None]
        with self.assertRaises(subprocess.TimeoutExpired):
            self.start()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.launch.call_args.args[0][1], "bootout")

    def test_another_installation_replacing_an_item_survives_rollback(self):
        def replace():
            self.path.unlink()
            self.path.write_bytes(b"replacement")
            raise ValueError("changed")
        self.pid.return_value = None
        self.confirm.side_effect = replace
        with self.assertRaisesRegex(RuntimeError, "different installation"):
            self.start()
        self.assertEqual(self.path.read_bytes(), b"replacement")
        self.assertEqual(self.launch.call_count, 1)

    def test_changed_contents_are_not_ours_to_remove(self):
        self.pid.return_value = None
        self.confirm.side_effect = lambda: self.path.write_bytes(b"changed")
        with self.assertRaisesRegex(RuntimeError, "different installation"):
            self.start()
        self.assertEqual(self.path.read_bytes(), b"changed")
        self.assertEqual(self.launch.call_count, 1)

    def test_managed_identity_is_required_before_publication(self):
        with (patch.object(browser, "installed_job", return_value=({}, self.job)),
              patch.object(activation.engine, "verify", side_effect=ValueError("identity")),
              patch.object(activation, "start") as start):
            with self.assertRaisesRegex(ValueError, "identity"):
                activation.activate(self.directory, "managed")
            start.assert_not_called()


class JobIdentityTest(unittest.TestCase):
    def test_missing_job_is_distinct_from_failed_inspection(self):
        for code in (0, 113, 1):
            result = subprocess.CompletedProcess([], code, stdout=b"path = /other\npid = 81\n")
            with patch.object(subprocess, "run", return_value=result):
                if code == 113:
                    self.assertIsNone(browser.job_pid("job"))
                else:
                    with self.assertRaises(ValueError):
                        browser.job_pid("job", source=Path("/ours"))
