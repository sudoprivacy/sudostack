"""Check a disposable browser sidecar across a caller-managed Pod replacement."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import secrets
import subprocess


WORKER = "ai-dev-browser-worker"
MOUNTS = {"runtime": ("data", "/data"), WORKER: ("browser-profiles", "/var/lib/adb-profiles")}


def valid_id(value):
    return isinstance(value, str) and bool(value) and not any(c.isspace() for c in value)


def validate_first(previous, target):
    if (not isinstance(previous, dict) or previous.get("phase") != "first"
            or not valid_id(previous.get("podUID"))
            or not isinstance(previous.get("run"), str) or not re.fullmatch("[a-f0-9]{24}", previous["run"])
            or not isinstance(previous.get("binding"), dict)
            or previous["binding"].keys() != target.keys() | {"claims"}):
        raise ValueError("Invalid first-phase receipt")
    for field, value in target.items():
        if previous["binding"][field] != value:
            raise ValueError(f"First-phase {field} mismatch")


def snapshot(get, pod, placement):
    obj = get("pod", pod)
    spec, meta = obj["spec"], obj["metadata"]
    containers = {c["name"]: c for c in spec["containers"]}
    status = {c["name"]: c for c in obj["status"].get("containerStatuses", [])}
    if (not valid_id(meta.get("uid")) or meta.get("deletionTimestamp")
            or spec.get("runtimeClassName") != placement["runtimeClassName"]
            or set(containers) != MOUNTS.keys() or status.keys() != containers.keys()
            or not all(c["ready"] is True and valid_id(c.get("containerID")) for c in status.values())):
        raise ValueError("Expected a ready runtime and browser sidecar on the staged runtime class")
    worker = containers[WORKER]
    opt_in = [e.get("value") for e in worker["env"] if e["name"] == "AI_DEV_BROWSER_ALLOW_LOOPBACK_NAV"]
    if opt_in != ["1"] or worker["image"] != placement["browser"]["image"]:
        raise ValueError("Expected a disposable loopback fixture with the staged browser image")
    # Verify the two application roots before executing any probe. The
    # controller checks the full admission policy, including setup and debug.
    volumes = {v["name"]: v["persistentVolumeClaim"] for v in spec["volumes"] if "persistentVolumeClaim" in v}
    if volumes.keys() != {name for name, _ in MOUNTS.values()}:
        raise ValueError("Expected only Nexus and browser claims")
    claims = {}
    for role, (name, path) in MOUNTS.items():
        mounts = [m for m in containers[role].get("volumeMounts", []) if m["name"] in volumes]
        if (len(mounts) != 1 or mounts[0]["name"] != name or mounts[0]["mountPath"] != path
                or any(mounts[0].get(key) for key in ("readOnly", "subPath", "subPathExpr"))
                or volumes[name].get("readOnly")):
            raise ValueError("Expected separate writable Nexus and browser mounts")
        claim = get("pvc", volumes[name]["claimName"])
        uid, volume = claim["metadata"].get("uid"), claim["spec"].get("volumeName")
        if (not valid_id(uid) or not valid_id(volume) or claim["metadata"].get("deletionTimestamp")
                or claim["status"]["phase"] != "Bound"
                or claim["spec"]["storageClassName"] != placement["storageClass"]):
            raise ValueError("Expected bound claims on the staged storage class")
        claims[name] = {"uid": uid, "volumeName": volume}
    if any(len({c[key] for c in claims.values()}) != len(claims) for key in ("uid", "volumeName")):
        raise ValueError("Expected separate Nexus and browser claims and volumes")
    return meta["uid"], claims, {name: c["containerID"] for name, c in status.items()}


def qualify(root, context, namespace, pod, previous=None):
    manifest = (root / "release.json").read_bytes()
    release = json.loads(manifest)
    if release["placement"] != "kubernetes":
        raise ValueError("Use a Kubernetes candidate")

    def checked(name):
        data = (root / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != release["sha256"][name]:
            raise ValueError(f"Candidate digest mismatch for {name}")
        return data

    placement = json.loads(checked("user-runtime.json"))
    control, profile = checked("checks/verify_control.py"), checked("checks/verify_profile.py")
    kubectl = ["kubectl", "--context", context, "--namespace", namespace]

    def get(kind, name):
        return json.loads(subprocess.check_output([*kubectl, "get", kind, name, "-o", "json"], timeout=30))

    def probe(script, *args):
        command = [*kubectl, "exec", "-i", pod, "-c", WORKER, "--", "python3", "-IB", "-", *args]
        result = subprocess.run(command, input=script, check=True, stdout=subprocess.PIPE, timeout=180)
        return json.loads(result.stdout)

    target = {"context": context, "namespace": namespace, "pod": pod,
              "release": hashlib.sha256(manifest).hexdigest()}
    if previous is not None:
        validate_first(previous, target)
    before = snapshot(get, pod, placement)
    uid, claims, _ = before

    def ensure_unchanged():
        if before != snapshot(get, pod, placement):
            raise ValueError("Runtime changed during qualification")

    if previous is None:
        phase, run = "first", secrets.token_hex(12)
        if probe(control, "--check-display")["private_display_checked"] is not True:
            raise ValueError("Missing display check")
        ensure_unchanged()
    else:
        if previous["binding"]["claims"] != claims:
            raise ValueError("First-phase claim binding mismatch")
        if previous["podUID"] == uid:
            raise ValueError("Replace the Pod first: expected a different Pod UID")
        phase, run = "recreated", previous["run"]
    if probe(profile, phase, run)["phase"] != phase:
        raise ValueError("Unexpected profile check phase")
    ensure_unchanged()
    return {"phase": phase, "run": run, "binding": {**target, "claims": claims}, "podUID": uid}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("context", "namespace", "pod"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument("--after", type=Path, help="First-phase receipt from this candidate")
    args = parser.parse_args()
    if any(not value or value.startswith("-") for value in (args.context, args.namespace, args.pod)):
        parser.error("Use an explicit context, namespace and Pod")
    try:
        previous = json.loads(args.after.read_bytes()) if args.after else None
        if args.after and not isinstance(previous, dict):
            raise ValueError("Invalid first-phase receipt")
        print(json.dumps(qualify(Path(__file__).resolve().parent, args.context, args.namespace, args.pod, previous)))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Qualification failed: {exc}\n")


if __name__ == "__main__":
    main()
