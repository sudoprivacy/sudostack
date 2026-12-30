"""Run both Enterprise browser probes in a disposable, loopback-only Aqua job."""

import argparse
from contextlib import contextmanager
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import ProxyHandler, build_opener


PLIST = "com.sudoprivacy.owner-browser.plist"


def check_sdk(dist, revision):
    # A wheel built from the pin carries its Git suffix. A VCS install
    # records the full commit in its PEP 610 metadata.
    source = json.loads(dist.read_text("direct_url.json") or "{}")
    vcs = source.get("vcs_info")
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Invalid SDK pin")
    if vcs is not None:
        if vcs.get("vcs") == "git" and vcs.get("commit_id") == revision:
            return
    else:
        suffix = dist.version.partition("+")[2]
        if re.fullmatch("[0-9a-f]{10,40}", suffix) and revision.startswith(suffix):
            return
    raise ValueError("Use a venv built from the staged ai-dev-browser revision")


def verified_files(candidate, root):
    # Only materialize declared files in the private test directory. Stray
    # modules and the target installation's state must never be imported.
    release = json.loads((candidate / "release.json").read_bytes())
    required = {PLIST, "native.json", "adapter/container_serve.py",
                "checks/verify_control.py", "checks/verify_profile.py"}
    if release["placement"] != "macos" or not required <= release["sha256"].keys():
        raise ValueError("Expected a Mac browser candidate with both checks")
    for name, digest in release["sha256"].items():
        if name not in required and not re.fullmatch("adapter/[a-z][a-z0-9_]*[.]py", name):
            continue
        path = candidate / name
        if path.resolve() != path:
            raise ValueError("Unexpected candidate symlink")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Digest mismatch for {name}")
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_bytes(data)
    return json.loads((root / "native.json").read_bytes()), plistlib.loads((root / PLIST).read_bytes())


def isolated_job(job, native, root, port, env):
    args = list(job["ProgramArguments"])
    if job["LimitLoadToSessionType"] != "Aqua" or job["Label"] + ".plist" != PLIST:
        raise ValueError("Expected an Aqua browser job")
    if args[args.index("--host") + 1] != "127.0.0.1":
        raise ValueError("Expected a loopback browser")
    offset = args.index("--native-accounts") + 1
    if args[offset:offset + 2] != [native["account"], native["engineAccount"]]:
        raise ValueError("Account binding mismatch")
    for option in ("--controller-ip", "--controller-tls-directory"):
        if option in args:
            pos = args.index(option)
            del args[pos:pos + 2]
    args[args.index("--port") + 1] = str(port)
    prefix = native["root"] + "/"
    for name in ("venv/bin/python3", "adapter/container_serve.py", "profiles", "credentials", "run"):
        args[args.index(prefix + name)] = sys.executable if name == "venv/bin/python3" else str(root / name)
    # Copy no job-wide environment, sockets or paths from the deployed service.
    return {
        "Label": job["Label"] + ".test-" + secrets.token_hex(10),
        "LimitLoadToSessionType": "Aqua", "RunAtLoad": True, "Umask": job["Umask"],
        "ProgramArguments": args, "WorkingDirectory": str(root), "EnvironmentVariables": env,
        "StandardErrorPath": str(root / "stderr.log"), "StandardOutPath": str(root / "stdout.log"),
    }


def wait_for(predicate, seconds, reason):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= deadline:
            raise RuntimeError(reason)
        time.sleep(0.2)


def job_pid(key):
    state = subprocess.run(["/bin/launchctl", "print", key], capture_output=True, timeout=8)
    if state.returncode:
        return None
    match = re.search(rb"(?m)^\s*pid = ([0-9]+)$", state.stdout)
    return int(match[1]) if match else 0


def idle(root):
    commands = subprocess.check_output(["/bin/ps", "-Aww", "-o", "args="], timeout=8)
    return not any(b"--user-data-dir=" in line and bytes(root) in line for line in commands.splitlines())


@contextmanager
def service(root, job, port):
    scope = f"gui/{os.getuid()}"
    key = scope + "/" + job["Label"]
    path = root / "isolated.plist"
    path.write_bytes(plistlib.dumps(job))
    if job_pid(key) is not None or not idle(root):
        raise RuntimeError("Unexpected job or browser before startup")
    opener = build_opener(ProxyHandler({}))

    def ready():
        pid = job_pid(key)
        if not pid:
            return False
        # Never send a test credential to an unrelated process racing to bind.
        listeners = subprocess.run(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid),
                                    "-iTCP", "-sTCP:LISTEN", "-Fn"], capture_output=True, timeout=8)
        addresses = [row for row in listeners.stdout.splitlines() if row.startswith(b"n")]
        if listeners.returncode or addresses != [f"n127.0.0.1:{port}".encode()]:
            return False
        try:
            with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=1) as response:
                return response.status == 200 and job_pid(key) == pid
        except OSError:
            return False

    try:
        subprocess.run(["/bin/launchctl", "bootstrap", scope, path], check=True, capture_output=True, timeout=15)
        wait_for(ready, 30, "Isolated Aqua worker did not become ready on its private port")
        if not idle(root):
            raise RuntimeError("Chrome started before demand")
        yield
        wait_for(lambda: idle(root), 15, "Chrome still running after release")
    finally:
        if job_pid(key) is not None:
            subprocess.run(["/bin/launchctl", "bootout", key], check=True, capture_output=True, timeout=20)
        wait_for(lambda: job_pid(key) is None and idle(root), 15, "Test job or Chrome still running")


def run(candidate, root, chrome):
    native, job = verified_files(candidate, root)
    check_sdk(metadata.distribution("ai-dev-browser"), native["aiDevBrowser"])
    for name in ("home", "tmp", "profiles", "run", "credentials"):
        (root / name).mkdir(mode=0o700)
    for role in ("host", "ai"):
        (root / "credentials" / (role + "-token")).write_text(secrets.token_hex(32) + "\n")
    env = {"HOME": str(root / "home"), "TMPDIR": str(root / "tmp"), "LANG": "en_US.UTF-8",
           "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "AI_DEV_BROWSER_ALLOW_LOOPBACK_NAV": "1",
           "AI_DEV_BROWSER_CHROME": str(chrome)}
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    launch = isolated_job(job, native, root, port, env)

    def probe(script, *args):
        token = (root / "credentials/host-token").read_text().strip()
        result = subprocess.run([sys.executable, "-IB", root / "checks" / script, *args, "--port", str(port)],
                                env=dict(env, AI_DEV_BROWSER_WORKER_HOST_TOKEN=token),
                                cwd=root, capture_output=True, timeout=135)
        if result.returncode:
            raise RuntimeError(f"{script} failed in the isolated worker")
        print(result.stdout.decode().strip(), flush=True)

    marker = secrets.token_hex(8)
    for phase in ("first", "recreated"):
        with service(root, launch, port):
            if phase == "first":
                probe("verify_control.py")
            probe("verify_profile.py", phase, marker, "--native-profiles", root / "profiles")


def interrupted(*_):
    # Pipe selectors retry InterruptedError. Exit through the cleanup contexts.
    raise SystemExit("Browser qualification interrupted")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chrome", type=Path, required=True, help="Absolute Chrome executable path")
    args = parser.parse_args()
    if sys.platform != "darwin" or os.getuid() == 0 or os.getuid() != os.stat("/dev/console").st_uid:
        parser.error("Run as the browser user in the active Mac desktop")
    if not args.chrome.is_absolute() or not args.chrome.is_file() or not os.access(args.chrome, os.X_OK):
        parser.error("Choose the installed Chrome executable")
    os.umask(0o077)
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, interrupted)
    with tempfile.TemporaryDirectory(dir="/private/tmp", prefix="owner-browser-") as temp:
        run(Path(__file__).resolve().parent, Path(temp), args.chrome)
    print("PASS isolated Aqua worker, control, restart and cleanup")
