"""Check a disposable browser sidecar across a caller-managed Pod replacement."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import secrets
import subprocess


WORKER = "ai-dev-browser-worker"


def snapshot(get, pod, placement):
    obj = get("pod", pod)
    spec, meta = obj["spec"], obj["metadata"]
    containers = {c["name"]: c for c in spec["containers"]}
    status = {c["name"]: c for c in obj["status"].get("containerStatuses", [])}
    if (meta.get("deletionTimestamp") or spec.get("runtimeClassName") != placement["runtimeClassName"]
            or set(containers) != {"runtime", WORKER} or status.keys() != containers.keys()
            or not all(c["ready"] for c in status.values())):
        raise ValueError("Expected a ready runtime and browser sidecar on the staged runtime class")
    worker = containers[WORKER]
    opt_in = [e.get("value") for e in worker["env"] if e["name"] == "AI_DEV_BROWSER_ALLOW_LOOPBACK_NAV"]
    if opt_in != ["1"] or worker["image"] != placement["browser"]["image"]:
        raise ValueError("Expected a disposable loopback fixture with the staged browser image")
    claims = {}
    for volume in spec["volumes"]:
        if volume["name"] in ("data", "browser-profiles"):
            claim = get("pvc", volume["persistentVolumeClaim"]["claimName"])
            if (claim["metadata"].get("deletionTimestamp") or claim["status"]["phase"] != "Bound"
                    or claim["spec"]["storageClassName"] != placement["storageClass"]):
                raise ValueError("Expected bound claims on the staged storage class")
            claims[volume["name"]] = claim["metadata"]["uid"]
    if len(set(claims.values())) != 2:
        raise ValueError("Expected separate Nexus and browser claims")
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

    before = snapshot(get, pod, placement)
    uid, claims, _ = before
    binding = {"context": context, "namespace": namespace, "pod": pod, "claims": claims,
               "release": hashlib.sha256(manifest).hexdigest()}
    if previous is None:
        phase, run = "first", secrets.token_hex(12)
        if probe(control, "--check-display")["private_display_checked"] is not True:
            raise ValueError("Missing display check")
    else:
        if (previous.get("phase") != "first" or previous.get("binding") != binding
                or not previous.get("podUID") or previous["podUID"] == uid
                or not re.fullmatch("[a-f0-9]{24}", previous.get("run", ""))):
            raise ValueError("Need the first receipt, a different Pod UID and the same candidate and claims")
        phase, run = "recreated", previous["run"]
    if probe(profile, phase, run)["phase"] != phase:
        raise ValueError("Unexpected profile check phase")
    if before != snapshot(get, pod, placement):
        raise ValueError("Runtime changed during qualification")
    return {"phase": phase, "run": run, "binding": binding, "podUID": uid}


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
