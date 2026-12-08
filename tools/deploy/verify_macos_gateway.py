#!/usr/bin/env python3
"""Read the executable digest and health of a gateway listening on this Mac."""

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys


def command(*argv):
    return subprocess.check_output(argv, text=True, stderr=subprocess.PIPE, timeout=12)


def listener(port):
    pids = set(command("/usr/sbin/lsof", "-nP", "-a", f"-iTCP:{port}",
                       "-sTCP:LISTEN", "-t").split())
    if len(pids) != 1 or not next(iter(pids)).isdecimal():
        raise ValueError(f"Expected one listening process on TCP {port}")
    return pids.pop()


def maps_executable(pid, file_stat):
    fields = command("/usr/sbin/lsof", "-nP", "-a", "-p", pid, "-d", "txt", "-FfDi")
    device = inode = None
    for line in fields.splitlines():
        if line.startswith("f"):
            device = inode = None
        elif line.startswith("D"):
            device = int(line[1:], 16)
        elif line.startswith("i"):
            inode = int(line[1:])
        if (device, inode) == (file_stat.st_dev, file_stat.st_ino):
            return True
    return False


def verify(port, health_path, expected):
    if sys.platform != "darwin":
        raise ValueError("Run this check on the Mac serving the gateway")
    if not 1 <= port <= 65535 or not health_path.startswith("/") or health_path.startswith("//"):
        raise ValueError("Expected a local TCP port and a health endpoint path")
    if not re.fullmatch("[0-9a-f]{64}", expected):
        raise ValueError("Expected a lowercase SHA-256 digest")
    pid = listener(port)
    binary = Path(command("/bin/ps", "-p", pid, "-o", "comm=").strip())
    if not binary.is_absolute():
        raise ValueError("The listening process has no absolute executable path")
    with binary.open("rb") as program:
        before = os.fstat(program.fileno())
        if not maps_executable(pid, before):
            raise ValueError("The file at the launch path is no longer mapped by the listener")
        digest = hashlib.sha256()
        for chunk in iter(lambda: program.read(1024 * 1024), b""):
            digest.update(chunk)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", health_path)
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError(f"Loopback health returned HTTP {response.status}")
            payload = response.read(65537)
            if len(payload) > 65536:
                raise ValueError("Health response exceeds 64 KiB")
            body = json.loads(payload)
            if not isinstance(body, dict) or body.get("status") not in ("ok", "healthy"):
                raise ValueError("The listener did not report healthy")
        finally:
            conn.close()
        after = os.fstat(program.fileno())
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("The executable changed during the check")
        if listener(port) != pid or not maps_executable(pid, after):
            raise ValueError("The listening process changed during the check")
    sha = digest.hexdigest()
    return {"host": platform.node(), "binary": binary.name, "sha256": sha,
            "matches_expected": sha == expected, "health": body["status"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--health-path", default="/health")
    parser.add_argument("--expected-sha256", required=True)
    args = parser.parse_args()
    try:
        result = verify(args.port, args.health_path, args.expected_sha256)
    except (OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Gateway verification failed: {exc}\n")
    print(json.dumps(result, sort_keys=True))
    sys.exit(0 if result["matches_expected"] else 2)
