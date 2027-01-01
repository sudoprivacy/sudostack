import os
from pathlib import Path
import stat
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

    def verify(self, native, *, current=501, console=501, after=None, as_engine=False, real=None):
        users = {"desktop": 501, "alias": 501, "ops": 387, "other": 520, "root": 0}
        lookup = SimpleNamespace(getpwnam=lambda name: SimpleNamespace(pw_uid=users[name]))
        with (patch.dict(sys.modules, {"pwd": lookup}),
              patch.object(check.os, "getuid", return_value=current if real is None else real, create=True),
              patch.object(check.os, "geteuid", return_value=current, create=True),
              patch.object(check.os, "stat", return_value=SimpleNamespace(st_uid=console)),
              patch.object(check, "command", side_effect=[self.job, self.snapshot, after or self.job])):
            check.verify("managed.ops", native, as_engine=as_engine)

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

    def test_post_install_requires_the_engine_and_a_stable_managed_job(self):
        native = dict(self.native, root="/opt/owner-browser")
        with patch.object(check, "verify_storage") as storage:
            self.verify(native)
            for user, real in ((501, 501), (387, 501), (0, 0), (520, 520)):
                with self.subTest(user=user, real=real), self.assertRaises(ValueError):
                    self.verify(native, current=user, real=real, as_engine=True)
            with self.assertRaisesRegex(ValueError, "desktop"):
                self.verify(native, current=387, as_engine=True, console=0)
            storage.assert_not_called()
            self.verify(native, current=387, as_engine=True)
            storage.assert_called_once_with(native["root"], 501)
            with self.assertRaisesRegex(ValueError, "changed during"):
                self.verify(native, current=387, as_engine=True, after=self.job.replace("pid = 21", "pid = 31"))


@unittest.skipUnless(os.name == "posix", "requires POSIX directory access checks")
class EngineStorageTests(unittest.TestCase):
    root = "/opt/owner-browser"

    @staticmethod
    def info(mode=stat.S_IFDIR | 0o700, owner=501, inode=17):
        return SimpleNamespace(st_uid=owner, st_mode=mode, st_dev=1, st_ino=inode)

    def test_probes_each_permission_without_opening_profile_contents(self):
        with (patch.object(Path, "lstat", return_value=self.info()),
              patch.object(os, "access", return_value=False) as access,
              patch.object(os, "open", side_effect=PermissionError) as opened):
            check.verify_storage(self.root, 501)
            for child in ("profiles", "run"):
                path = Path(self.root, child)
                for mode in (os.R_OK, os.W_OK, os.X_OK):
                    access.assert_any_call(path, mode)
                opened.assert_any_call(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            self.assertEqual(opened.call_count, 2)

    def test_a_single_extra_right_or_a_writable_install_root_rejects_the_check(self):
        for name, right in [("", os.W_OK)] + [
            (child, mode) for child in ("run", "profiles") for mode in (os.R_OK, os.W_OK, os.X_OK)
        ]:
            def access(path, mode):
                return path == Path(self.root, name) and mode == right

            with (self.subTest(name=name, right=right),
                  patch.object(Path, "lstat", return_value=self.info()),
                  patch.object(os, "access", side_effect=access),
                  patch.object(os, "open", side_effect=PermissionError),
                  self.assertRaises(ValueError)):
                check.verify_storage(self.root, 501)

    def test_directory_can_neither_be_missing_nor_replaced_nor_shared(self):
        for value in (None, "", "/", "relative", "/root/../wrong", []):
            with self.subTest(value=value), self.assertRaises(ValueError):
                check.verify_storage(value, 501)
        for wrong in (self.info(owner=387), self.info(stat.S_IFLNK | 0o700),
                      self.info(stat.S_IFDIR | 0o750), self.info(stat.S_IFREG | 0o700),
                      self.info(inode=18), FileNotFoundError(), PermissionError()):
            with (self.subTest(info=wrong), patch.object(os, "access", return_value=False),
                  patch.object(os, "open", side_effect=PermissionError),
                  patch.object(Path, "lstat", side_effect=[self.info(), wrong, self.info(), self.info()]),
                  self.assertRaises((ValueError, OSError))):
                check.verify_storage(self.root, 501)

    def test_unexpected_success_closes_descriptor_and_io_errors_do_not_count_as_denial(self):
        with (patch.object(Path, "lstat", return_value=self.info()),
              patch.object(os, "access", return_value=False),
              patch.object(os, "open", side_effect=[53, OSError("unavailable")]),
              patch.object(os, "close") as close):
            with self.assertRaises(ValueError):
                check.verify_storage(self.root, 501)
            close.assert_called_once_with(53)
            with self.assertRaises(OSError):
                check.verify_storage(self.root, 501)
