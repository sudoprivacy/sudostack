import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import verify_macos_browser as check


class ManagedBrowserTests(unittest.TestCase):
    snapshot = """11 1 501 /usr/local/bin/nexusd-cluster
21 1 387 /usr/bin/python3
23 22 387 /var/Managed Work/bin/scode
22 21 387 /var/Managed Work/bin/nexusd-cluster
"""
    native = {"account": "desktop", "engineAccount": "ops"}
    job = """state = running
    NEXUS_MANAGED_CHILD_PROFILE => /service/config/managed-child.json
    pid = 21
"""

    def test_scope_is_the_selected_launchd_job(self):
        check.verify_tree(self.snapshot, 21, 387)
        check.verify_tree(self.snapshot, 22, 387)
        for snapshot in [
            self.snapshot.replace("22 21", "22 1"),
            self.snapshot + "24 21 387 /bin/nexusd-cluster\n",
            self.snapshot.replace("21 1 387", "21 1 501"),
            self.snapshot.replace("22 21 387", "22 21 501"),
            self.snapshot.replace("23 22 387", "23 22 501"),
        ]:
            with self.subTest(snapshot=snapshot), self.assertRaises(ValueError):
                check.verify_tree(snapshot, 21, 387)

    def test_loaded_job_must_be_managed_and_running(self):
        for state in [self.job.replace("running", "waiting"), self.job.replace("PROFILE", "OTHER"),
                      self.job.replace("pid =", "last pid =")]:
            with patch.object(check, "command", return_value=state), self.assertRaises(ValueError):
                check.daemon_pid("managed.ops")
        with patch.object(check, "command") as command, self.assertRaises(ValueError):
            check.daemon_pid("../other")
        command.assert_not_called()

    def verify(self, native, *, current=501, console=501, after=None):
        users = {"desktop": 501, "alias": 501, "ops": 387, "other": 520, "root": 0}
        lookup = SimpleNamespace(getpwnam=lambda name: SimpleNamespace(pw_uid=users[name]))
        with (patch.dict(sys.modules, {"pwd": lookup}),
              patch.object(check.os, "geteuid", return_value=current, create=True),
              patch.object(check.os, "stat", return_value=SimpleNamespace(st_uid=console)),
              patch.object(check, "command", side_effect=[self.job, self.snapshot, after or self.job])):
            check.verify("managed.ops", native)

    def test_identity_checks_use_resolved_uids_and_console(self):
        self.verify(self.native)
        for engine in ("alias", "desktop", "root", "other"):
            with self.subTest(engine=engine), self.assertRaises(ValueError):
                self.verify(dict(self.native, engineAccount=engine))
        with self.assertRaisesRegex(ValueError, "desktop"):
            self.verify(self.native, current=387)
        with self.assertRaisesRegex(ValueError, "desktop"):
            self.verify(self.native, console=0)

    def test_launchd_restart_invalidates_the_process_snapshot(self):
        with self.assertRaisesRegex(ValueError, "changed during"):
            self.verify(self.native, after=self.job.replace("pid = 21", "pid = 31"))
