"""Qualify a disposable Aqua browser or check the installed worker against its release."""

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
from xml.parsers.expat import ExpatError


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


def check_installed_sdk(install, revision):
    # Inspect only the installed venv. Do not import site hooks or execute its interpreter.
    venv = install / "venv"
    sites = list((venv / "lib").glob("python*/site-packages"))
    if (len(sites) != 1 or not (venv / "pyvenv.cfg").is_file()
            or not os.access(venv / "bin/python3", os.X_OK)):
        raise ValueError("Expected a single installed browser virtual environment")
    site = sites[0]
    # A replacement can leave the directory mtime unchanged. Enumerate the
    # wheel metadata on disk without relying on the interpreter's finder cache.
    if site.resolve(strict=True) != site:
        raise ValueError("Installed SDK directory must stay inside the browser environment")
    packages = [path for path in site.iterdir()
                if re.fullmatch(r"ai[-_.]dev[-_.]browser(?:-.*)?\.(?:dist|egg)-info", path.name, re.I)]
    module = site / "ai_dev_browser/__init__.py"
    if (len(packages) != 1 or packages[0].is_symlink() or not packages[0].is_dir()
            or not module.is_file() or module.resolve() != module):
        raise ValueError("Expected exactly one installed ai-dev-browser package")
    info = packages[0]
    if not (info / "METADATA").is_file() or any((info / name).is_symlink()
                                                for name in ("METADATA", "direct_url.json")):
        raise ValueError("Expected local browser SDK metadata")
    dist = metadata.Distribution.at(info)
    if re.sub(r"[-_.]+", "-", dist.name or "").lower() != "ai-dev-browser":
        raise ValueError("Unexpected browser SDK distribution")
    check_sdk(dist, revision)


def release_files(candidate):
    # Only copy declared files for a disposable test. The installed check
    # reads the approved adapter files as bytes, never imports them.
    files = {}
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
        files[name] = data
    return json.loads(files["native.json"]), plistlib.loads(files[PLIST]), files


def verified_files(candidate, root):
    native, job, files = release_files(candidate)
    for name, data in files.items():
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_bytes(data)
    return native, job


def staged_arguments(job, native):
    args = list(job["ProgramArguments"])
    if job["LimitLoadToSessionType"] != "Aqua" or job["Label"] + ".plist" != PLIST:
        raise ValueError("Expected an Aqua browser job")
    if args[args.index("--host") + 1] != "127.0.0.1":
        raise ValueError("Expected a loopback browser")
    offset = args.index("--native-accounts") + 1
    if args[offset:offset + 2] != [native["account"], native["engineAccount"]]:
        raise ValueError("Account binding mismatch")
    prefix = native["root"] + "/"
    if (not Path(prefix).is_absolute() or ".." in Path(prefix).parts
            or args[:4] != [prefix + "venv/bin/python3", "-E", "-s", prefix + "adapter/container_serve.py"]):
        raise ValueError("Browser program does not match the staged root")
    for option, name in (("--managed-profiles", "profiles"), ("--profile-root", "run"),
                         ("--credential-directory", "credentials")):
        if args[args.index(option) + 1] != prefix + name:
            raise ValueError("Browser state does not match the staged root")
    return args


def isolated_job(job, native, root, port, env):
    args = staged_arguments(job, native)
    for option in ("--controller-ip", "--controller-tls-directory"):
        if option in args:
            pos = args.index(option)
            del args[pos:pos + 2]
    args[args.index("--port") + 1] = str(port)
    prefix = native["root"] + "/"
    for name in ("venv/bin/python3", "adapter/container_serve.py", "profiles", "credentials", "run"):
        args[args.index(prefix + name)] = sys.executable if name == "venv/bin/python3" else str(root / name)
    # Aqua supplies the login account's HOME and default keychain. Only the
    # probe clients need a private HOME. Never copy the caller's HOME to Chrome.
    worker_env = {k: v for k, v in env.items() if k != "HOME"}
    return {
        "Label": job["Label"] + ".test-" + secrets.token_hex(10),
        "LimitLoadToSessionType": "Aqua", "RunAtLoad": True, "Umask": job["Umask"],
        "ProgramArguments": args, "WorkingDirectory": str(root), "EnvironmentVariables": worker_env,
        "StandardErrorPath": str(root / "stderr.log"), "StandardOutPath": str(root / "stdout.log"),
    }


def wait_for(predicate, seconds, reason):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= deadline:
            raise RuntimeError(reason)
        time.sleep(0.2)


def job_pid(key, expected_args=None, *, source=None):
    state = subprocess.run(["/bin/launchctl", "print", key], capture_output=True, timeout=8)
    if state.returncode == 113:  # launchctl service not found
        return None
    if state.returncode:
        raise ValueError("Cannot inspect the browser job")
    if source is not None:
        path = re.search(rb"(?m)^\s*path = (.+)$", state.stdout)
        if not path or path[1] != os.fsencode(source):
            raise ValueError("Browser job belongs to another installation")
    if expected_args is not None:
        # Inspect only this job. Its launchctl output can include private
        # environment values and must never be printed or returned.
        block = re.search(rb"(?ms)^\s*arguments = \{\n(.*?)^\s*\}$", state.stdout)
        program = re.search(rb"(?m)^\s*program = (.+)$", state.stdout)
        if (not program or program[1] != os.fsencode(expected_args[0]) or not block
                or [line.strip() for line in block[1].splitlines()] != list(map(os.fsencode, expected_args))):
            raise ValueError("Loaded browser arguments differ from the release")
    match = re.search(rb"(?m)^\s*pid = ([0-9]+)$", state.stdout)
    return int(match[1]) if match else 0


def owns_listeners(pid, addresses):
    result = subprocess.run(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid),
                             "-iTCP", "-sTCP:LISTEN", "-Fnu"], capture_output=True, timeout=8)
    fields = result.stdout.splitlines()
    return (not result.returncode and f"p{pid}".encode() in fields
            and f"u{os.getuid()}".encode() in fields
            and sorted(row[1:] for row in fields if row.startswith(b"n")) == sorted(addresses))


def verify_running(job, *, source=None):
    args = job["ProgramArguments"]
    key = f"gui/{os.getuid()}/" + job["Label"]
    pid = job_pid(key, args, source=source)
    addresses = listeners(args)
    if not pid or not owns_listeners(pid, addresses):
        raise ValueError("Expected the desktop worker to own exactly the staged listeners")
    if job_pid(key, args, source=source) != pid or os.stat("/dev/console").st_uid != os.getuid():
        raise ValueError("Browser job or desktop changed during verification")


def listeners(args):
    port = args[args.index("--port") + 1]
    addresses = [f"127.0.0.1:{port}".encode()]
    if "--controller-ip" in args:
        ip = args[args.index("--controller-ip") + 1]
        addresses.append((f"[{ip}]:8099" if ":" in ip else f"{ip}:8099").encode())
    return addresses


def installed_job(candidate):
    import pwd

    native, job, files = release_files(candidate)
    staged_arguments(job, native)
    if pwd.getpwnam(native["account"]).pw_uid != os.getuid():
        raise ValueError("Run as the staged browser account")
    install = Path(native["root"]).resolve(strict=True)
    for name, data in files.items():
        if name.startswith("adapter/"):
            path = install / name
            if path.resolve() != path or not path.is_file() or path.read_bytes() != data:
                raise ValueError("Installed browser adapter differs from the release")
    check_installed_sdk(install, native["aiDevBrowser"])
    return native, job


def check_login_override(scope, label):
    # launchd can disable a login item independently of its plist. Do not
    # log the other services in this user's bootstrap domain.
    raw = subprocess.check_output(["/bin/launchctl", "print-disabled", scope],
                                  stderr=subprocess.PIPE, timeout=8)
    block = re.search(rb"(?ms)^\s*disabled services = \{(.*?)^\s*\}", raw)
    if not block:
        raise ValueError("Cannot verify the desktop login policy")
    target = b'"' + os.fsencode(label) + b'"'
    for line in block[1].splitlines():
        if line.strip().startswith(target) and line.split() != [target, b"=>", b"enabled"]:
            raise ValueError("The browser login item is disabled or has an unknown override")


def login_item(job):
    # A temporary bootstrap with identical arguments disappears on logout.
    # Accept a per-user or a managed system login item, never competing copies.
    paths = [base / "Library/LaunchAgents" / PLIST for base in (Path.home(), Path("/"))]
    items = [p for p in paths if p.is_symlink() or p.exists()]
    if len(items) != 1:
        raise ValueError("Expected one persistent browser login item")
    path = items[0]
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("Expected a regular browser login item")
    try:
        current = plistlib.dumps(plistlib.loads(path.read_bytes()))
    except (plistlib.InvalidFileException, ExpatError, TypeError, ValueError, OverflowError):
        raise ValueError("Invalid browser login item") from None
    if current != plistlib.dumps(job):
        raise ValueError("Browser login item differs from the release")
    return path


def verify_installed(candidate):
    _, job = installed_job(candidate)
    source = login_item(job)
    check_login_override(f"gui/{os.getuid()}", job["Label"])
    verify_running(job, source=source)


def idle(root):
    commands = subprocess.check_output(["/bin/ps", "-Aww", "-o", "args="], timeout=8)
    return not any(b"--user-data-dir=" in line and bytes(root) in line for line in commands.splitlines())


@contextmanager
def service(root, job):
    scope = f"gui/{os.getuid()}"
    key = scope + "/" + job["Label"]
    path = root / "isolated.plist"
    path.write_bytes(plistlib.dumps(job))
    if job_pid(key) is not None or not idle(root):
        raise RuntimeError("Unexpected job or browser before startup")
    try:
        subprocess.run(["/bin/launchctl", "bootstrap", scope, path], check=True, capture_output=True, timeout=15)
        wait_for_job(job)
        if not idle(root):
            raise RuntimeError("Chrome started before demand")
        yield
        wait_for(lambda: idle(root), 15, "Chrome still running after release")
    finally:
        if job_pid(key) is not None:
            subprocess.run(["/bin/launchctl", "bootout", key], check=True, capture_output=True, timeout=20)
        wait_for(lambda: job_pid(key) is None and idle(root), 15, "Test job or Chrome still running")


def wait_for_job(job):
    key = f"gui/{os.getuid()}/" + job["Label"]
    args = job["ProgramArguments"]
    port = args[args.index("--port") + 1]
    opener = build_opener(ProxyHandler({}))

    def ready():
        pid = job_pid(key)
        if not pid:
            return False
        # Never send a test credential to an unrelated process racing to bind.
        if not owns_listeners(pid, listeners(args)):
            return False
        try:
            with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=1) as response:
                return response.status == 200 and job_pid(key) == pid
        except OSError:
            return False

    wait_for(ready, 30, "Aqua worker did not become ready on its expected listeners")
    verify_running(job)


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
        with service(root, launch):
            if phase == "first":
                probe("verify_control.py")
            probe("verify_profile.py", phase, marker, "--native-profiles", root / "profiles")


def interrupted(*_):
    # Pipe selectors retry InterruptedError. Exit through the cleanup contexts.
    raise SystemExit("Browser qualification interrupted")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--chrome", type=Path, help="Run disposable probes with this absolute Chrome executable")
    mode.add_argument("--installed", action="store_true", help="Read-only check of the running desktop worker")
    args = parser.parse_args()
    if (sys.platform != "darwin" or os.getuid() == 0 or os.getuid() != os.geteuid()
            or os.getuid() != os.stat("/dev/console").st_uid):
        parser.error("Run as the browser user in the active Mac desktop")
    candidate = Path(__file__).resolve().parent
    if args.installed:
        try:
            verify_installed(candidate)
        except (OSError, KeyError, IndexError, TypeError, ValueError, subprocess.SubprocessError) as exc:
            reason = str(exc) if type(exc) is ValueError else "Unable to verify the installed desktop worker"
            parser.exit(1, reason + "\n")
        print("PASS installed Aqua worker matches staged adapter files, SDK pin, login item, arguments, identity and listeners")
        sys.exit(0)
    if not args.chrome.is_absolute() or not args.chrome.is_file() or not os.access(args.chrome, os.X_OK):
        parser.error("Choose the installed Chrome executable")
    os.umask(0o077)
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, interrupted)
    with tempfile.TemporaryDirectory(dir="/private/tmp", prefix="owner-browser-") as temp:
        run(candidate, Path(temp), args.chrome)
    print("PASS isolated Aqua worker, control, restart and cleanup")
