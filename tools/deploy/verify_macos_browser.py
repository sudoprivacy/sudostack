#!/usr/bin/env python3
"""Check a staged browser's native.json against a live managed Mac service."""

import argparse
import json
import os
from pathlib import Path
import platform
import re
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


def verify(label, native):
    import pwd

    def uid(field):
        name = native.get(field)
        if not isinstance(name, str) or not name:
            raise ValueError("Missing native browser or engine account")
        return pwd.getpwnam(name).pw_uid

    browser, engine = uid("account"), uid("engineAccount")
    if min(browser, engine) <= 0 or browser == engine:
        raise ValueError("Expected distinct non-root identities")
    if os.geteuid() != browser or os.stat("/dev/console").st_uid != browser:
        raise ValueError("Run in the intended browser user's active desktop session")
    pid = daemon_pid(label)
    snapshot = command("/bin/ps", "-axo", "pid=,ppid=,uid=,comm=")
    verify_tree(snapshot, pid, engine)
    if daemon_pid(label) != pid or os.stat("/dev/console").st_uid != browser:
        raise ValueError("Desktop session or managed service changed during verification")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine-label", required=True, help="Managed system LaunchDaemon label")
    args = parser.parse_args()
    if platform.system() != "Darwin":
        parser.error("Run this check on the target Mac")
    try:
        native = json.load(sys.stdin)
        if not isinstance(native, dict):
            raise ValueError("Expected native.json on stdin")
        verify(args.engine_label, native)
    except (OSError, KeyError, subprocess.SubprocessError, ValueError) as exc:
        reason = str(exc) if type(exc) is ValueError else "Cannot read the staged identity or live service"
        parser.exit(1, reason + "\n")
    print("PASS active desktop and managed Nexus match the two distinct staged service accounts")


if __name__ == "__main__":
    main()
