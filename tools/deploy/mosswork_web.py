"""Qualify an existing MossWork web deployment or install its pinned Linux release."""

import argparse
import hashlib
import ipaddress
import json
import platform
import subprocess
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

TAG = "v0.0.11"
FILES = {
    "SHA256SUMS.txt": "922f383be1b9e9ca57b96e362e9f2bd0c0c1fad5423dccf331a3ba5e6ff64dc2",
    "install-moss-server.sh": "3e6464d23653f5f1f269656b5f72ab38eca48ac18e6a81b91e0da63535949414",
    f"moss-server-deploy-{TAG}.tar.gz": "e912c3037d525eb4f88b67422f8b5b19bac9817be119224d3fcea5f38c137035",
    f"moss-server-images-{TAG}-linux-amd64.tar.gz": "673c6e5b876bbe87e9016bd7eb4a0cfc0af1f3761635e4496795175f2265edc8",
}


def inspect_web(url):
    base = url.rstrip("/")
    parts = urlsplit(base)
    if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment or parts.path:
        raise ValueError("expected a service origin")
    if parts.scheme != "https" and not (
        parts.scheme == "http" and parts.hostname in ("127.0.0.1", "::1", "localhost")
    ):
        raise ValueError("use HTTPS or loopback HTTP")
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if parts.hostname in ("127.0.0.1", "::1", "localhost")
        else urllib.request.build_opener()
    )

    def read(path):
        with opener.open(base + path, timeout=15) as response:
            return json.load(response)

    readiness = read("/api/health/ready")
    clients = read("/api/auth/client-downloads")
    checks = readiness.get("checks", {})
    if (
        readiness.get("ok") is not True
        or checks.get("database") is not True
        or any(v is not True for v in checks.values())
    ):
        raise ValueError("MossWork readiness failed")
    if not clients.get("version") or not all(clients.get(k) for k in ("windows_url", "macos_url")):
        raise ValueError("MossWork client catalog incomplete")
    return {"product": "moss-server", "version": clients["version"], "checks": checks}


def install(assets, directory, bind, port):
    if platform.system() != "Linux" or platform.machine() not in ("x86_64", "amd64"):
        raise ValueError(f"{TAG} enterprise release requires a Linux AMD64 web host")
    if not 1 <= port <= 65535 or ipaddress.ip_address(bind).version != 4:
        raise ValueError("invalid bind address or port")
    for name, expected in FILES.items():
        with (assets / name).open("rb") as stream:
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != expected:
            raise ValueError(f"incorrect release asset: {name}")
    subprocess.run(
        [
            "bash",
            str(assets / "install-moss-server.sh"),
            "--offline-dir",
            str(assets),
            "--version",
            TAG,
            "--install-dir",
            str(directory),
            "--bind",
            bind,
            "--port",
            str(port),
        ],
        check=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    targets = subs.add_parser("inspect").add_mutually_exclusive_group(required=True)
    targets.add_argument("origin", nargs="?")
    targets.add_argument("--profile", type=Path, help="Deployment-owned MossWork web profile")
    deploy = subs.add_parser("install")
    deploy.add_argument("--assets", type=Path, required=True)
    deploy.add_argument("--install-dir", type=Path, required=True)
    deploy.add_argument("--bind", default="127.0.0.1")
    deploy.add_argument("--port", type=int, default=8088)
    args = parser.parse_args()
    if args.action == "inspect":
        origin = args.origin
        if args.profile:
            profile = json.loads(args.profile.read_bytes())
            if profile.get("product") != "mosswork":
                parser.error("expected a MossWork web profile")
            origin = profile["origin"]
        print(json.dumps(inspect_web(origin)))
    else:
        install(args.assets.resolve(strict=True), args.install_dir.resolve(), args.bind, args.port)


if __name__ == "__main__":
    main()
