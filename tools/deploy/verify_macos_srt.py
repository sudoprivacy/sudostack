#!/usr/bin/env python3
"""Run a local command using the supplied macOS SRT installation."""

import argparse
import json
import os
from pathlib import Path
import platform
import subprocess
import tempfile


def verify(node, srt_cli, under_seatbelt=False):
    if platform.system() != "Darwin":
        raise ValueError("This check requires a macOS host")
    node = node.resolve(strict=True)
    srt_cli = srt_cli.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="macos-srt-") as directory:
        work = Path(directory).resolve()
        settings = work / "settings.json"
        settings.write_text(json.dumps({
            "network": {"allowedDomains": [], "deniedDomains": []},
            "filesystem": {"denyRead": [], "allowWrite": [str(work)], "denyWrite": []},
        }))
        env = {
            "HOME": str(work),
            "TMPDIR": str(work),
            "PATH": os.pathsep.join([str(node.parent), os.defpath]),
        }
        command = [node, srt_cli, "--settings", settings, "-c", "/usr/bin/uname -sm"]
        if under_seatbelt:
            profile = work / "outer.sb"
            profile.write_text('(version 1) (allow default) (deny file-write* (subpath (param "DOCS")))')
            parent = ["/usr/bin/sandbox-exec", "-D", f"DOCS={Path.home() / 'Documents'}", "-f", profile]
            # Check the parent independently, so its own startup failure is distinguishable.
            subprocess.run(parent + ["/usr/bin/true"], cwd=work, env=env, check=True, timeout=10)
            command = parent + command
        result = subprocess.run(command, cwd=work, env=env, text=True, capture_output=True,
                                check=True, timeout=30)
        expected = f"Darwin {platform.machine()}"
        if result.stdout.strip() != expected:
            raise ValueError(f"Unexpected workload output: {result.stdout.strip()}")
        return expected


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", type=Path, required=True)
    parser.add_argument("--srt-cli", type=Path, required=True)
    parser.add_argument("--under-seatbelt", action="store_true",
                        help="run inside an additional macOS Seatbelt profile to check nesting")
    args = parser.parse_args()
    try:
        print(verify(args.node, args.srt_cli, args.under_seatbelt))
    except subprocess.CalledProcessError as exc:
        parser.exit(exc.returncode if exc.returncode > 0 else 1,
                    f"Command exited {exc.returncode}. {(exc.stderr or '').strip()}\n")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        parser.exit(1, f"{exc}\n")
