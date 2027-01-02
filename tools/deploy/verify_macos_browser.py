#!/usr/bin/env python3
"""Check a staged browser's native.json against a live managed Mac service."""

import argparse
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import sys


def command(*args):
    return subprocess.check_output(args, text=True, errors="replace", stderr=subprocess.PIPE, timeout=10)


def daemon_pid(label):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{1,127}", label):
        raise ValueError("Invalid managed service label")
    # launchctl also reports environment variables. Never return or log its output.
    state = command("/bin/launchctl", "print", "system/" + label)
    pid = re.search(r"(?m)^\s*pid = ([1-9][0-9]*)$", state)
    if not pid or not re.search(r"(?m)^\s*state = running$", state):
        raise ValueError("Managed LaunchDaemon is not running")
    if not re.search(r"(?m)^\s*NEXUS_MANAGED_CHILD_PROFILE => /[^\n]+$", state):
        raise ValueError("Expected a managed child profile in the loaded job")
    return int(pid[1])


def verify_tree(snapshot, root, engine):
    # A fleet host can also run a separate Nexus node for business operations.
    # Only the selected job's subtree qualifies, including a launcher wrapper.
    processes = {}
    children = {}
    for row in snapshot.splitlines():
        fields = row.split(None, 3)
        if len(fields) < 4:
            continue
        pid, parent, uid = map(int, fields[:3])
        processes[pid] = (uid, Path(fields[3]).name)
        children.setdefault(parent, []).append(pid)
    if root not in processes or processes[root][0] != engine:
        raise ValueError("The loaded job does not run as the staged engine account")
    pending = [root]
    nodes = 0
    while pending:
        pid = pending.pop()
        if pid not in processes:
            raise ValueError("Managed process tree changed during inspection")
        uid, executable = processes.pop(pid)
        if executable in ("nexusd-cluster", "scode") and uid != engine:
            raise ValueError("Managed process account differs from the staged engine account")
        if executable == "nexusd-cluster":
            nodes += 1
        pending.extend(children.get(pid, ()))
    if nodes != 1:
        raise ValueError("Expected exactly one nexusd-cluster under the managed job")


def storage_snapshot(base, browser):
    """Validate the path from the filesystem root before trusting private directories."""
    engine = os.getuid()
    snapshot = {}
    for directory in (*reversed(base.parents), base):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("Expected a direct browser installation path")
        # An owner can restore write access. A writable parent can replace
        # its child even when the child itself is read-only to the engine.
        sticky_parent = directory != base and info.st_mode & stat.S_ISVTX
        if info.st_uid == engine or (os.access(directory, os.W_OK) and not sticky_parent):
            raise ValueError("The engine can modify the browser installation path")
        snapshot[directory] = info
    for name in ("profiles", "run"):
        directory = base / name
        info = directory.lstat()
        if (info.st_uid != browser or not stat.S_ISDIR(info.st_mode)
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError("Expected private browser-owned directories")
        snapshot[directory] = info
    if os.path.samestat(snapshot[base / "profiles"], snapshot[base / "run"]):
        raise ValueError("Expected distinct profile and run directories")
    return snapshot


def verify_storage(root, browser):
    """Check the installed directories as the engine, without enumerating their contents."""
    base = Path(root) if isinstance(root, str) else Path()
    if (not base.is_absolute() or len(base.parts) < 3 or ".." in base.parts
            or str(base) != root or root.startswith("//")):
        raise ValueError("Expected the staged native install root")
    before = storage_snapshot(base, browser)
    for path in (base / "profiles", base / "run"):
        # ACLs can grant individual rights even with mode 0700. Checking
        # combined flags would miss a grant of just one of those rights.
        if any(os.access(path, right) for right in (os.R_OK, os.W_OK, os.X_OK)):
            raise ValueError("Engine has access to private browser storage")
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except PermissionError:
            pass
        else:
            os.close(fd)
            raise ValueError("Engine can open private browser storage")
    after = storage_snapshot(base, browser)
    for path, old in before.items():
        new = after[path]
        if (not os.path.samestat(old, new) or old.st_uid != new.st_uid
                or old.st_gid != new.st_gid or old.st_mode != new.st_mode):
            raise ValueError("Browser storage changed during verification")


def verify(label, native, *, as_engine=False):
    import pwd

    def uid(field):
        name = native.get(field)
        if not isinstance(name, str) or not name:
            raise ValueError("Missing native browser or engine account")
        return pwd.getpwnam(name).pw_uid

    browser, engine = uid("account"), uid("engineAccount")
    if min(browser, engine) <= 0 or browser == engine:
        raise ValueError("Expected distinct non-root identities")
    if as_engine and (os.getuid() != engine or os.geteuid() != engine):
        raise ValueError("Run the storage check as the staged engine account")
    if not as_engine and os.geteuid() != browser:
        raise ValueError("Run the preflight as the browser desktop user")
    if os.stat("/dev/console").st_uid != browser:
        raise ValueError("Expected the browser user's active desktop session")
    pid = daemon_pid(label)
    snapshot = command("/bin/ps", "-axo", "pid=,ppid=,uid=,comm=")
    verify_tree(snapshot, pid, engine)
    if as_engine:
        verify_storage(native.get("root"), browser)
    if daemon_pid(label) != pid or os.stat("/dev/console").st_uid != browser:
        raise ValueError("Desktop session or managed service changed during verification")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine-label", required=True, help="Managed system LaunchDaemon label")
    parser.add_argument("--as-engine", action="store_true",
                        help="After installation, check private browser directories as the running engine user")
    args = parser.parse_args()
    if platform.system() != "Darwin":
        parser.error("Run this check on the target Mac")
    try:
        native = json.load(sys.stdin)
        if not isinstance(native, dict):
            raise ValueError("Expected native.json on stdin")
        verify(args.engine_label, native, as_engine=args.as_engine)
    except (OSError, KeyError, subprocess.SubprocessError, ValueError) as exc:
        reason = (str(exc) if type(exc) is ValueError else
                  "Cannot verify the staged identity, live service or installed browser directories")
        parser.exit(1, reason + "\n")
    if args.as_engine:
        print("PASS managed engine denied access to installed browser profiles and run state")
        return
    print("PASS active desktop and managed Nexus match the two distinct staged service accounts")


if __name__ == "__main__":
    main()
