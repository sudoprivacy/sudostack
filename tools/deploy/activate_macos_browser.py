"""Activate a provisioned browser for the current and future managed Mac desktop sessions."""

import argparse
import os
from pathlib import Path
import plistlib
import signal
import subprocess
import sys
import tempfile

import qualify_macos_browser as browser
import verify_macos_browser as engine


def owns_item(path, staged, expected):
    try:
        return not path.is_symlink() and path.samefile(staged) and path.read_bytes() == expected
    except FileNotFoundError:
        return False


def start(job, directory, confirm):
    """Publish one new login item. Never replace or unload a previous installation."""
    scope = f"gui/{os.getuid()}"
    key = scope + "/" + job["Label"]
    path = directory / browser.PLIST
    if browser.job_pid(key) is not None or path.is_symlink() or path.exists():
        raise ValueError("Existing browser job or login item. Check it with --installed")
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.resolve() != directory or directory.stat().st_uid != os.getuid():
        raise ValueError("Expected the desktop user's LaunchAgents directory")

    with tempfile.TemporaryDirectory(dir=directory, prefix=".browser-") as scratch:
        staged = Path(scratch) / "job"
        expected = plistlib.dumps(job)
        staged.write_bytes(expected)
        # Exclusive, atomic publication. Keep a link for ownership checks on rollback.
        os.link(staged, path)
        try:
            subprocess.run(["/bin/launchctl", "bootstrap", scope, path],
                           check=True, capture_output=True, timeout=15)
            browser.wait_for_job(job)
            confirm()
            if not owns_item(path, staged, expected) or not browser.job_pid(key, job["ProgramArguments"], source=path):
                raise RuntimeError("Browser changed during activation")
        except BaseException:
            rollback(key, path, staged, expected)
            raise


def rollback(key, path, staged, expected):
    # Bootstrap can time out after launchd has already registered the service.
    # Never boot out a job just because it shares our label.
    if not owns_item(path, staged, expected):
        raise RuntimeError("Login item changed. Refusing to remove a different installation")
    try:
        if browser.job_pid(key, source=path) is not None:
            subprocess.run(["/bin/launchctl", "bootout", key], check=True, capture_output=True, timeout=20)
            browser.wait_for(lambda: browser.job_pid(key) is None, 15, "Browser rollback did not finish")
    finally:
        if owns_item(path, staged, expected):
            path.unlink()


def activate(candidate, label):
    native, job = browser.installed_job(candidate)
    engine.verify(label, native)

    def confirm():
        engine.verify(label, native)
        browser.verify_installed(candidate)

    start(job, Path.home() / "Library/LaunchAgents", confirm)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine-label", required=True, help="Managed system LaunchDaemon label")
    args = parser.parse_args()
    if (sys.platform != "darwin" or os.getuid() == 0 or os.getuid() != os.geteuid()
            or os.getuid() != os.stat("/dev/console").st_uid):
        parser.error("Run as the browser user in the active Mac desktop")
    os.umask(0o077)
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, browser.interrupted)
    try:
        activate(Path(__file__).resolve().parent, args.engine_label)
    except (OSError, KeyError, IndexError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        reason = str(exc) if type(exc) in (ValueError, RuntimeError) else "Cannot activate the provisioned Aqua worker"
        parser.exit(1, reason + "\n")
    print("PASS new Aqua login item, managed identity, release and listeners")
