"""Stage a browser for one execution environment. Never contacts a live cluster or service."""

import argparse
import hashlib
import ipaddress
import json
from pathlib import Path
import plistlib
import re
import subprocess


def checked_name(value):
    if not isinstance(value, str) or len(value) > 253 or not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
        for part in value.split(".")
    ):
        raise ValueError("Invalid resource name")
    return value


def private_address(value):
    address = ipaddress.ip_address(value)
    private = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7")
    if "%" in value or not any(address in ipaddress.ip_network(net) for net in private):
        raise ValueError("Use a private management address")
    return address


def revocation_source(config_map, endpoint):
    if (config_map is None) == (endpoint is None):
        raise ValueError("Choose one signed revocation source")
    if endpoint is None:
        return {"revocationConfigMap": checked_name(config_map)}
    match = re.fullmatch(r"(?:([0-9.]+)|\[([a-fA-F0-9:]+)\]):([1-9][0-9]{0,4})", endpoint)
    if not match or int(match[3]) > 65535:
        raise ValueError("Expected a private revocation endpoint")
    address = private_address(match[1] or match[2])
    if address.version != (4 if match[1] else 6):
        raise ValueError("Only IPv6 addresses require brackets")
    return {"revocationEndpoint": endpoint}


def placement(runtime, storage, image, revocation=None, *, endpoint=None):
    if runtime.get("kind") != "RuntimeClass" or runtime.get("handler") != "runsc":
        raise ValueError("Expected a runsc RuntimeClass")
    if (storage.get("kind") != "StorageClass" or storage.get("reclaimPolicy") != "Retain"
            or storage.get("volumeBindingMode") != "WaitForFirstConsumer"):
        raise ValueError("Expected retained storage with delayed binding")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*(?::[0-9]+)?(?:/[a-z0-9][a-z0-9._-]*)*/ai-dev-browser-worker@sha256:[0-9a-f]{64}", image):
        raise ValueError("Pin the browser worker image by digest")
    return {
        "runtimeClassName": checked_name(runtime["metadata"]["name"]),
        "storageClass": checked_name(storage["metadata"]["name"]),
        **revocation_source(revocation, endpoint),
        "browser": {"image": image, "controller": True},
    }


def native_service(target, root, account, port, *, engine_account, controller_ip=None):
    if account == engine_account or any(
        not user or user == "root" or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", user)
        for user in (account, engine_account)
    ):
        raise ValueError("Use distinct non-root browser and engine accounts")
    if (len(Path(root).parts) < 3 or not re.fullmatch(r"/[a-zA-Z0-9_./-]+", root) or ".." in Path(root).parts
            or str(Path(root)) != root or root.startswith("//")):
        raise ValueError("Use an absolute, dedicated installation path")
    if not 1024 <= port <= 65535:
        raise ValueError("Use a non-privileged loopback port")
    label = "com.sudoprivacy.owner-browser"
    command = [root + "/venv/bin/python3", "-E", "-s", root + "/adapter/container_serve.py",
               "--host", "127.0.0.1", "--port", str(port),
               "--managed-profiles", root + "/profiles", "--native-accounts", account, engine_account]
    if controller_ip is not None:
        address = private_address(controller_ip)
        if port == 8099:
            raise ValueError("Use a separate controller port")
        command += ["--controller-ip", str(address), "--controller-tls-directory", root + "/controller-tls"]
    if target == "macos":
        command += ["--display", "native", "--credential-directory", root + "/credentials",
                    "--profile-root", root + "/run", "--temporary-sessions"]
        # Loaded in the browser account's GUI bootstrap domain. A daemon cannot own its Aqua windows.
        return label + ".plist", plistlib.dumps({
            "Label": label, "ProgramArguments": command, "LimitLoadToSessionType": "Aqua",
            "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 10, "Umask": 0o077,
        })
    if target != "linux":
        raise ValueError("Unknown native placement")
    command += ["--display", "x11", "--credential-directory", "%d",
                "--profile-root", "/run/sudo-owner-browser", "--temporary-sessions"]
    return "sudo-owner-browser.service", f"""[Unit]
Description=Owner browser
After=network.target
[Service]
Type=simple
User={account}
TasksMax=1024
UMask=0077
RuntimeDirectory=sudo-owner-browser
RuntimeDirectoryMode=0700
StateDirectory=sudo-owner-browser
StateDirectoryMode=0700
Environment=HOME=/var/lib/sudo-owner-browser
LoadCredential=host-token:{root}/credentials/host-token
LoadCredential=ai-token:{root}/credentials/ai-token
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths={root}/profiles
ExecStart={' '.join(command)}
Restart=on-failure
RestartSec=10
[Install]
WantedBy=multi-user.target
""".encode()


SITE_CHECKS = {
    "macos": ("verify_macos_browser.py", "qualify_macos_browser.py", "activate_macos_browser.py"),
    "kubernetes": ("qualify_kubernetes_browser.py",),
    "linux": (),
}


def verify_site_revision(revision, target):
    # A site pins the staging code and its consumer together. Unrelated
    # commits on the same checkout do not affect the staged output.
    if not isinstance(revision, str) or not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Pin a SudoStack commit in the site profile")
    repo = Path(__file__).resolve().parents[2]
    sources = ["tools/deploy/owner_browser.py"]
    sources.extend("tools/deploy/" + check for check in SITE_CHECKS[target])
    if target == "kubernetes":
        sources += ["packages/user-runtime/" + part for part in
                    ("src", "package.json", "package-lock.json", "tsconfig.json")]
    git = ["git", "-C", str(repo)]
    diff = subprocess.run([*git, "diff", "--no-ext-diff", "--quiet", revision + "^{commit}", "--", *sources],
                          stderr=subprocess.DEVNULL)
    if diff.returncode or subprocess.check_output([*git, "ls-files", "--others", "--exclude-standard",
                                                  "--", *sources]):
        raise ValueError(f"Use the SudoStack deployment sources at {revision}")
    return revision


def stage(args):
    site = json.loads(args.site.read_text())
    if (not isinstance(site, dict) or set(site) - {"sudostack", "placements"}
            or not isinstance(site.get("placements"), list) or args.target not in site["placements"]):
        raise ValueError("Placement is not enabled at this site")
    stack = verify_site_revision(site.get("sudostack"), args.target)
    if not re.fullmatch("[0-9a-f]{40}", args.revision):
        raise ValueError("Pin an Enterprise commit")

    def source(path):
        return subprocess.check_output(["git", "-C", str(args.enterprise), "show",
                                        args.revision + ":deploy/ai-dev-browser/" + path])

    def encoded(value):
        return (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()

    files = {}
    if args.target == "kubernetes":
        if (not all([args.runtime, args.storage, args.image]) or args.root or args.account
                or args.engine_account is not None or args.port is not None or args.controller_ip is not None):
            raise ValueError("Provide only runtime, storage, image and issuer revocation source for Kubernetes")
        if b"AI_DEV_BROWSER_CONTROLLER_POD_IP" not in source("container_serve.py"):
            raise ValueError("Enterprise worker lacks the private Pod controller listener")
        fragment = placement(json.loads(args.runtime.read_text()), json.loads(args.storage.read_text()),
                             args.image, args.crl_config_map, endpoint=args.crl_endpoint)
        files["user-runtime.json"] = encoded(fragment)
        files["browser.json"] = source("seccomp-chrome.json")
        if json.loads(files["browser.json"]).get("defaultAction") != "SCMP_ACT_ERRNO":
            raise ValueError("Unexpected Chrome seccomp default")
    else:
        if not args.root or any(arg is not None for arg in (args.runtime, args.storage, args.image,
                                                            args.crl_config_map, args.crl_endpoint)):
            raise ValueError("Native placement needs an install root and no Kubernetes options")
        name, content = native_service(args.target, args.root, args.account, 8098 if args.port is None else args.port,
                                       engine_account=args.engine_account, controller_ip=args.controller_ip)
        files[name] = content
        try:
            modules = source("runtime-files.txt").decode("ascii").splitlines()
        except (subprocess.CalledProcessError, UnicodeError) as exc:
            raise ValueError("Pin an Enterprise worker with a native adapter manifest") from exc
        if ("container_serve.py" not in modules or len(set(modules)) != len(modules)
                or any(not re.fullmatch(r"[a-z][a-z0-9_]*[.]py", item)
                       or item.startswith(("test_", "verify_")) for item in modules)):
            raise ValueError("Invalid native adapter manifest")
        for script in modules:
            files["adapter/" + script] = source(script)
        worker = files["adapter/container_serve.py"]
        if b"--credential-directory" not in worker or b"--native-accounts" not in worker:
            raise ValueError("Enterprise worker lacks native identity and credential checks")
        if args.controller_ip is not None and b"--controller-tls-directory" not in files["adapter/container_serve.py"]:
            raise ValueError("Enterprise version lacks private controller TLS")
        link = subprocess.check_output(["git", "-C", str(args.enterprise), "ls-tree",
                                        args.revision, "ai-dev-browser"], text=True)
        if not re.fullmatch(r"160000 commit [0-9a-f]{40}\tai-dev-browser\n?", link):
            raise ValueError("Missing pinned ai-dev-browser source")
        files["native.json"] = encoded({"account": args.account, "engineAccount": args.engine_account,
                                        "root": args.root,
                                        "aiDevBrowser": link.split()[2]})
    checks = {}
    for check in SITE_CHECKS[args.target]:
        checks[check] = subprocess.check_output([
            "git", "-C", str(Path(__file__).resolve().parents[2]), "show",
            stack + ":tools/deploy/" + check,
        ])
    for probe in ("verify_control.py", "verify_profile.py"):
        checks["checks/" + probe] = source(probe)
    if any(not data.strip() for data in checks.values()):
        raise ValueError("Empty browser qualification probe")
    files.update(checks)
    files["release.json"] = encoded({"sudostack": stack, "enterprise": args.revision, "placement": args.target,
                                     "sha256": {path: hashlib.sha256(data).hexdigest()
                                                for path, data in files.items()}})
    args.output.mkdir(mode=0o700)
    for path, data in files.items():
        target = args.output / path
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", type=Path, required=True)
    parser.add_argument("--enterprise", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--target", choices=("kubernetes", "linux", "macos"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--runtime", type=Path)
    parser.add_argument("--storage", type=Path)
    parser.add_argument("--image")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--crl-config-map", help="Issuer-maintained ConfigMap containing revocation.pem")
    source.add_argument("--crl-endpoint", help="Private Nexus enrollment IP:port for native signed CRL refresh")
    parser.add_argument("--account", help="Native browser service account")
    parser.add_argument("--engine-account", help="Account running the native Agent engine")
    parser.add_argument("--root")
    parser.add_argument("--port", type=int)
    parser.add_argument("--controller-ip", help="Native only. Opt into a private management listener on TCP 8099")
    stage(parser.parse_args())


if __name__ == "__main__":
    main()
