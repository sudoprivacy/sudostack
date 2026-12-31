"""Fixed operations the SudoCode ops agent may run (`actions/ops <action>`).

Each action is deterministic, prints a short human summary for the agent and
writes a JSON receipt under <state>/operations. Secrets (router key, Mosswork
admin password) are read and written by these scripts directly and are never
printed, so they never enter the model conversation.
"""

from __future__ import annotations

import argparse
import getpass
import json
import re
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hosted_common as hc  # noqa: E402

RUNTIME = Path(__file__).resolve().parent.parent
HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$|^\[?[0-9A-Fa-f:]+\]?$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_.-]{0,31}$", re.I)
JOB_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
FP_RE = re.compile(r"^SHA256:[A-Za-z0-9+/=]{20,}$")
MAX_WAIT = 90


class OpsError(Exception):
    pass


def out(line: str = "") -> None:
    print(line, flush=True)


def require_target(p: dict[str, Path]) -> dict[str, Any]:
    target = hc.load_target(p)
    if not target:
        raise OpsError("尚未选择部署目标。请先运行：ops authorize --local 或 ops authorize --host <主机> --user <用户>")
    return target


def target_label(target: dict[str, Any]) -> str:
    if target.get("mode") == "local":
        return "本机"
    return f"{target['user']}@{target['host']}:{target.get('port', 22)}"


def remote(p, target, script: str, *, timeout: float = 600, data: str | None = None,
           check: bool = True) -> subprocess.CompletedProcess:
    payload = (f"SUDOPRIVATE_DATA={shlex.quote(data)}\n" if data is not None else "") + script
    if target.get("mode") == "local":
        cmd = ["bash", "-s"]
    else:
        cmd = hc.ssh_base(p, target) + ["bash -s"]
    proc = subprocess.run(cmd, input=payload, text=True, capture_output=True, timeout=timeout)
    if check and proc.returncode != 0:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-8:]
        raise OpsError("目标机命令失败（退出码 %d）：\n%s" % (proc.returncode, "\n".join(tail)))
    return proc


# ── authorize ───────────────────────────────────────────────────────────────

def ensure_keypair(p) -> str:
    key = p["ssh"] / "id_ed25519"
    if not key.exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "sudoprivate-bootstrap",
                        "-f", str(key)], check=True)
    return (p["ssh"] / "id_ed25519.pub").read_text().strip()


def scan_host_keys(host: str, port: int) -> list[tuple[str, str]]:
    proc = subprocess.run(["ssh-keyscan", "-T", "10", "-p", str(port), host],
                          text=True, capture_output=True, timeout=30)
    lines = [l for l in proc.stdout.splitlines() if l.strip() and not l.startswith("#")]
    if not lines:
        raise OpsError(f"无法连接 {host}:{port} 获取主机公钥，请检查地址、端口和网络。")
    result = []
    for line in lines:
        fp = subprocess.run(["ssh-keygen", "-lf", "-"], input=line + "\n", text=True,
                            capture_output=True).stdout.split()
        if len(fp) >= 2:
            result.append((fp[1], line))
    return result


def act_authorize(p, a) -> dict[str, Any]:
    if a.local:
        uid = subprocess.run(["id", "-u"], text=True, capture_output=True).stdout.strip()
        target = {"mode": "local", "is_root": uid == "0", "host": "127.0.0.1"}
        hc.write_private_json(p["target"], target)
        out("部署目标已设为本机。")
        return {"target": "local"}
    if not a.host or not a.user:
        raise OpsError("远程目标需要 --host 和 --user（或使用 --local）。")
    if not HOST_RE.match(a.host) or not USER_RE.match(a.user):
        raise OpsError("主机名或用户名格式无效。")
    port = int(a.port)
    scanned = scan_host_keys(a.host, port)
    if not a.fingerprint:
        out(f"目标主机 {a.host}:{port} 的主机公钥指纹：")
        for fp, line in scanned:
            out(f"  {line.split()[1]:<22} {fp}")
        out("")
        out("请用户核对指纹（例如在目标机上运行 ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub）。")
        out(f"确认无误后运行：ops authorize --host {a.host} --user {a.user} --port {port} --fingerprint <上面的 SHA256:...>")
        return {"stage": "fingerprint_pending", "fingerprints": [fp for fp, _ in scanned]}
    if not FP_RE.match(a.fingerprint):
        raise OpsError("指纹格式应为 SHA256:...")
    if a.fingerprint not in {fp for fp, _ in scanned}:
        raise OpsError("指纹与目标主机当前提供的公钥不一致，已中止。可能是地址错误或存在中间人。")
    known = p["ssh"] / "known_hosts"
    existing = known.read_text().splitlines() if known.exists() else []
    lines = existing + [line for _, line in scanned if line not in existing]
    known.write_text("\n".join(lines) + "\n")
    known.chmod(0o600)

    pub = ensure_keypair(p)
    target = {"mode": "ssh", "host": a.host, "user": a.user, "port": port}
    probe = "id -u"
    proc = subprocess.run(hc.ssh_base(p, target) + [probe], text=True, capture_output=True, timeout=30)
    if proc.returncode != 0:
        # Fall back to the user's own SSH identities/agent, then install our key.
        fallback = subprocess.run(hc.ssh_base(p, target, own_key=False) + ["bash -s"],
                                  input=("umask 077; mkdir -p ~/.ssh; touch ~/.ssh/authorized_keys; "
                                         f"grep -qxF {shlex.quote(pub)} ~/.ssh/authorized_keys || "
                                         f"echo {shlex.quote(pub)} >> ~/.ssh/authorized_keys\n"),
                                  text=True, capture_output=True, timeout=30)
        if fallback.returncode == 0:
            proc = subprocess.run(hc.ssh_base(p, target) + [probe], text=True, capture_output=True, timeout=30)
    if proc.returncode != 0:
        pubfile = p["ssh"] / "id_ed25519.pub"
        out("无法用密钥登录目标机。请用户在另一个终端（不要在本对话中输入密码）运行：")
        out(f"  ssh-copy-id -i {pubfile} -p {port} -o UserKnownHostsFile={known} {a.user}@{a.host}")
        out("完成后再次运行同一条 ops authorize 命令。")
        return {"stage": "key_install_required"}
    target["is_root"] = proc.stdout.strip() == "0"
    hc.write_private_json(p["target"], target)
    out(f"已授权部署目标 {target_label(target)}（{'root' if target['is_root'] else '普通用户，需要免密 sudo'}）。")
    return {"stage": "authorized", "target": target_label(target), "is_root": target["is_root"]}


# ── inspect ─────────────────────────────────────────────────────────────────

PROBE = r"""
set +e
kv(){ printf '%s=%s\n' "$1" "$2"; }
kv os "$(uname -s)"
kv arch "$(uname -m)"
kv kernel "$(uname -r)"
if [ -r /etc/os-release ]; then . /etc/os-release; kv distro "${PRETTY_NAME:-}"; fi
kv cpus "$(getconf _NPROCESSORS_ONLN 2>/dev/null)"
kv mem_kb "$(awk '/MemTotal/{print $2}' /proc/meminfo 2>/dev/null)"
d=/opt; [ -d /opt ] || d=/
kv disk_free_kb "$(df -Pk "$d" 2>/dev/null | awk 'NR==2{print $4}')"
if [ "$(id -u)" = 0 ]; then kv sudo root; elif sudo -n true 2>/dev/null; then kv sudo nopasswd; else kv sudo password_required; fi
kv docker "$(docker --version 2>/dev/null)"
kv compose "$( (docker compose version 2>/dev/null || sudo -n docker compose version 2>/dev/null) | head -1)"
kv docker_running "$( (docker info >/dev/null 2>&1 || sudo -n docker info >/dev/null 2>&1) && echo yes || echo no)"
for t in curl tar sha256sum; do kv "has_$t" "$(command -v $t >/dev/null && echo yes || echo no)"; done
if command -v ss >/dev/null; then kv port_busy "$(ss -ltnH 2>/dev/null | awk '{print $4}' | grep -c ":$PORT\$")"; fi
kv router_http "$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$ROUTER/models")"
kv github_http "$(curl -s -o /dev/null -m 10 -w '%{http_code}' https://github.com)"
if [ "$(id -u)" = 0 ]; then S=; else S="sudo -n "; fi
kv existing_install "$( $S test -e "$INSTALL_DIR/current" 2>/dev/null && echo yes || echo no)"
kv installed_version "$( $S sed -n 's/^MOSSWORK_RELEASE_TAG=//p' "$INSTALL_DIR/.env" 2>/dev/null | head -1)"
kv installed_port "$( $S sed -n 's/^MOSSWORK_PORT=//p' "$INSTALL_DIR/.env" 2>/dev/null | head -1)"
kv docker_root_free_kb "$(df -Pk /var/lib/docker 2>/dev/null | awk 'NR==2{print $4}')"
kv primary_ipv4 "$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)"
kv time_utc "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
"""


def router_base(p, lock: dict[str, Any]) -> str:
    """The router the wizard verified (it may be a --router-url override), else the pinned default."""
    saved = hc.read_json(p["secrets"] / "router.json") or {}
    return str(saved.get("base_url") or lock["router"]["baseUrl"]).rstrip("/")


def evaluate(facts: dict[str, str], lock: dict[str, Any], port: int,
             router_url: str | None = None) -> list[dict[str, str]]:
    checks: list[dict[str, str]] = []

    def add(name: str, status: str, detail: str) -> None:
        checks.append({"check": name, "status": status, "detail": detail})

    add("系统", "ok" if facts.get("os") == "Linux" else "fail",
        f"{facts.get('distro') or facts.get('os')}（Mosswork Server 需要 Linux）")
    arch = facts.get("arch", "")
    add("架构", "ok" if arch in lock["mosswork"]["targetArch"] else "fail",
        f"{arch}（MVP 只支持 amd64；arm64 镜像尚未发布）")
    sudo = facts.get("sudo")
    add("权限", "ok" if sudo in ("root", "nopasswd") else "fail",
        {"root": "root", "nopasswd": "免密 sudo"}.get(sudo or "", "sudo 需要密码；MVP 需要 root 或免密 sudo"))
    docker = facts.get("docker", "")
    compose = facts.get("compose", "")
    add("Docker", "ok" if docker and compose else "warn",
        f"{docker or '未安装'}；{compose or 'Compose v2 未安装'}" + ("" if docker and compose else "（可运行 ops docker-install）"))
    if docker and compose and facts.get("docker_running") != "yes":
        add("Docker 服务", "fail", "Docker 已安装但服务未运行（需要在目标机上执行 sudo systemctl start docker）")
    for tool in ("curl", "tar", "sha256sum"):
        if facts.get(f"has_{tool}") != "yes":
            add(f"工具 {tool}", "fail", "缺失")
    mem_gb = int(facts.get("mem_kb") or 0) / 1024 / 1024
    rec_mem = int(lock["mosswork"].get("requirements", {}).get("recommendedMemoryGiB", 8))
    add("内存", "ok" if mem_gb >= rec_mem else "warn", f"{mem_gb:.1f} GiB（建议 ≥ {rec_mem} GiB）")
    req = lock["mosswork"].get("requirements", {})
    min_disk, rec_disk = int(req.get("minDiskGiB", 20)), int(req.get("recommendedDiskGiB", 40))
    free_kb = [int(v) for v in (facts.get("disk_free_kb"), facts.get("docker_root_free_kb")) if (v or "").isdigit()]
    disk_gb = min(free_kb) / 1024 / 1024 if free_kb else 0
    add("磁盘", "ok" if disk_gb >= rec_disk else ("warn" if disk_gb >= min_disk else "fail"),
        f"/opt 和 Docker 数据目录可用 {disk_gb:.0f} GiB（建议 ≥ {rec_disk} GiB，最少 {min_disk} GiB；"
        f"安装包约 {req.get('downloadGiB', 4)} GiB，导入后镜像更大）")
    if facts.get("port_busy", "0") not in ("", "0") and facts.get("existing_install") != "yes":
        add("端口", "warn", f"{port} 已被占用，需要换一个端口")
    router = facts.get("router_http", "000")
    add("SudoRouter 连通", "ok" if router in ("200", "401") else "fail",
        f"{router_url or lock['router']['baseUrl']} → HTTP {router}")
    gh = facts.get("github_http", "000")
    add("下载源连通", "ok" if gh.startswith(("2", "3")) else "fail", f"github.com → HTTP {gh}")
    if facts.get("existing_install") == "yes":
        installed = facts.get("installed_version") or "未知版本"
        wanted = lock["mosswork"]["version"]
        if installed == wanted:
            add("已有安装", "ok", f"{lock['mosswork']['installDir']} 已安装 Mosswork {installed}（与锁定版本一致，可直接 ops mosswork-adopt 接管）")
        elif version_tuple(installed) and version_tuple(installed) < version_tuple(wanted):
            add("已有安装", "warn", f"{lock['mosswork']['installDir']} 已安装 Mosswork {installed}，可升级到 {wanted}（ops mosswork-upgrade）")
        else:
            add("已有安装", "fail", f"{lock['mosswork']['installDir']} 已安装 Mosswork {installed}，不是本向导支持升级的版本（锁定 {wanted}）")
    return checks


def version_tuple(tag: str) -> tuple[int, ...] | None:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", (tag or "").strip())
    return tuple(int(x) for x in match.groups()) if match else None


def act_inspect(p, a) -> dict[str, Any]:
    target = require_target(p)
    lock = hc.load_lock(RUNTIME)
    port = int(a.port or lock["mosswork"]["defaultPort"])
    router_url = router_base(p, lock)
    env = (f"PORT={port}\nROUTER={shlex.quote(router_url)}\n"
           f"INSTALL_DIR={shlex.quote(lock['mosswork']['installDir'])}\n")
    proc = remote(p, target, env + PROBE, timeout=90)
    facts = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
    checks = evaluate(facts, lock, port, router_url)
    out(f"目标 {target_label(target)} 检查结果：")
    icon = {"ok": "✓", "warn": "!", "fail": "✗"}
    for c in checks:
        out(f"  {icon[c['status']]} {c['check']}: {c['detail']}")
    blocking = [c for c in checks if c["status"] == "fail"]
    out("")
    out("结论：" + ("可以部署。" if not blocking else f"有 {len(blocking)} 项不满足，需先处理。"))
    if not blocking:
        target["is_root"] = facts.get("sudo") == "root"
        target["inspected"] = {"arch": facts.get("arch"), "docker": facts.get("docker_running") == "yes",
                               "primary_ipv4": facts.get("primary_ipv4") or None,
                               "installed_version": facts.get("installed_version") or None,
                               "installed_port": facts.get("installed_port") or None}
        hc.write_private_json(p["target"], target)
    return {"facts": facts, "checks": checks, "deployable": not blocking, "_ok": not blocking}


# ── jobs ────────────────────────────────────────────────────────────────────

JOB_START = r"""
J="$HOME/.sudoprivate-bootstrap/jobs/$JOB"
if [ -f "$J/pid" ] && [ ! -f "$J/rc" ] && kill -0 "$(cat "$J/pid")" 2>/dev/null; then
  echo "already_running"; exit 0
fi
mkdir -p "$J"; rm -f "$J/rc" "$J/log"
printf '%s\n' "$SUDOPRIVATE_DATA" > "$J/run.sh"
cat > "$J/wrap.sh" <<'WRAP'
J="$1"; bash "$J/run.sh"; echo $? > "$J/rc"
WRAP
if command -v setsid >/dev/null; then L=setsid; else L=; fi
nohup $L bash "$J/wrap.sh" "$J" > "$J/log" 2>&1 < /dev/null &
echo $! > "$J/pid"
echo "started"
"""

JOB_STATUS = r"""
J="$HOME/.sudoprivate-bootstrap/jobs/$JOB"
[ -d "$J" ] || { echo "state=missing"; exit 0; }
if [ -f "$J/rc" ]; then echo "state=finished"; echo "rc=$(cat "$J/rc")";
elif [ -f "$J/pid" ] && kill -0 "$(cat "$J/pid")" 2>/dev/null; then echo "state=running";
else echo "state=lost"; fi
echo "---log---"
tail -n "$LINES" "$J/log" 2>/dev/null | sed -e 's/\x1b\[[0-9;]*[A-Za-z]//g'
"""


def start_job(p, target, name: str, script: str) -> str:
    proc = remote(p, target, f"JOB={name}\n" + JOB_START, data=script, timeout=60)
    return proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else "unknown"


def job_status(p, target, name: str, lines: int = 25) -> tuple[str, int | None, str]:
    proc = remote(p, target, f"JOB={name}\nLINES={lines}\n" + JOB_STATUS, timeout=60)
    head, _, log = proc.stdout.partition("---log---\n")
    kv = dict(l.split("=", 1) for l in head.splitlines() if "=" in l)
    rc = int(kv["rc"]) if kv.get("rc", "").strip().lstrip("-").isdigit() else None
    return kv.get("state", "unknown"), rc, log.rstrip()


def act_job_status(p, a) -> dict[str, Any]:
    if not JOB_RE.match(a.name):
        raise OpsError("任务名无效")
    target = require_target(p)
    deadline = time.time() + min(max(int(a.wait or 0), 0), MAX_WAIT)
    while True:
        state, rc, log = job_status(p, target, a.name)
        if state != "running" or time.time() >= deadline:
            break
        time.sleep(5)
    label = {"running": "进行中", "finished": "已结束", "missing": "不存在", "lost": "进程已退出但无结果"}.get(state, state)
    out(f"任务 {a.name}：{label}" + (f"，退出码 {rc}" if rc is not None else ""))
    if log:
        out("最近日志：")
        out(log)
    if state == "running":
        out(f"\n仍在进行。稍后运行：ops job-status {a.name} --wait {MAX_WAIT}")
    done_ok = state == "finished" and rc == 0
    if done_ok and a.name in ("mosswork-install", "mosswork-upgrade"):
        target = require_target(p)
        pending = target.get("mosswork_pending")
        if pending:
            target["mosswork"] = pending
            target.pop("mosswork_pending", None)
            hc.write_private_json(p["target"], target)
    return {"job": a.name, "state": state, "rc": rc, "_ok": done_ok or state == "running",
            "_receipt": state != "running"}


def act_docker_install(p, a) -> dict[str, Any]:
    target = require_target(p)
    lock = hc.load_lock(RUNTIME)
    have = remote(p, target, "docker --version 2>/dev/null && (docker compose version 2>/dev/null || sudo -n docker compose version)",
                  check=False, timeout=60)
    if have.returncode == 0 and "Compose" in have.stdout:
        out("目标机已安装 Docker 和 Compose v2，无需安装。")
        return {"skipped": True}
    sudo = hc.sudo_prefix(target)
    mirror = " --mirror Aliyun" if a.mirror == "aliyun" else ""
    script = (
        "set -euo pipefail\n"
        f"curl -fsSL --retry 3 {shlex.quote(lock['docker']['installerUrl'])} -o /tmp/sudoprivate-get-docker.sh\n"
        f"{sudo}sh /tmp/sudoprivate-get-docker.sh{mirror}\n"
        f"{sudo}systemctl enable --now docker || true\n"
        f"{sudo}docker compose version\n"
    )
    state = start_job(p, target, "docker-install", script)
    out(f"Docker 安装任务：{state}。运行 ops job-status docker-install --wait {MAX_WAIT} 查看进度。")
    return {"job": "docker-install", "state": state, "_receipt": False}


def act_mosswork_install(p, a) -> dict[str, Any]:
    target = require_target(p)
    lock = hc.load_lock(RUNTIME)
    mw = lock["mosswork"]
    port = int(a.port or mw["defaultPort"])
    if not (1 <= port <= 65535):
        raise OpsError("端口无效")
    try:
        socket.inet_pton(socket.AF_INET6 if ":" in a.bind else socket.AF_INET, a.bind)
    except OSError:
        raise OpsError("监听地址无效") from None
    sudo = hc.sudo_prefix(target)
    script = installer_script(mw, sudo, f"--port {port} --bind {shlex.quote(a.bind)}")
    target["mosswork_pending"] = {"version": mw["version"], "port": port, "bind": a.bind, "installDir": mw["installDir"]}
    hc.write_private_json(p["target"], target)
    state = start_job(p, target, "mosswork-install", script)
    out(f"Mosswork {mw['version']} 安装任务：{state}（端口 {port}，监听 {a.bind}）。")
    out(f"首次安装需要下载约 {mw.get('requirements', {}).get('downloadGiB', 4)} GiB。"
        f"运行 ops job-status mosswork-install --wait {MAX_WAIT} 查看进度。")
    return {"job": "mosswork-install", "state": state, "port": port, "bind": a.bind, "_receipt": False}


def installer_script(mw: dict[str, Any], sudo: str, args: str) -> str:
    """Download the pinned installer, check its digest, and run it for the pinned version."""
    return (
        "set -euo pipefail\n"
        'cd "$(mktemp -d)"\n'
        f"curl -fsSL --retry 3 -o install-moss-server.sh {shlex.quote(mw['installerUrl'])}\n"
        f"echo '{mw['installerSha256']}  install-moss-server.sh' | sha256sum -c -\n"
        f"{sudo}bash install-moss-server.sh --version {shlex.quote(mw['version'])} "
        f"--install-dir {shlex.quote(mw['installDir'])} {args}\n"
    )


INSTALLED = r"""
if [ "$(id -u)" = 0 ]; then S=; else S="sudo -n "; fi
$S test -e "$INSTALL_DIR/current" || { echo "state=missing"; exit 0; }
echo "state=present"
$S sed -n -e 's/^\(MOSSWORK_RELEASE_TAG\|MOSSWORK_PORT\|MOSSWORK_BIND_ADDRESS\|MOSSWORK_ENTERPRISE_PORT\|MOSSWORK_ENTERPRISE_LAN_HOST\|MOSSWORK_ENTERPRISE_ORIGIN\|MOSSWORK_COMPANY_URL\)=/\1=/p' "$INSTALL_DIR/.env"
"""


def installed_mosswork(p, target, install_dir: str) -> dict[str, str] | None:
    """Read the deployed release and its network settings from the install directory."""
    proc = remote(p, target, f"INSTALL_DIR={shlex.quote(install_dir)}\n" + INSTALLED, timeout=60)
    values = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
    if values.get("state") != "present":
        return None
    return {k: v.strip().strip('"') for k, v in values.items()}


def act_mosswork_adopt(p, a) -> dict[str, Any]:
    """Take over a Mosswork already installed at the pinned version (for example by an earlier run)."""
    target = require_target(p)
    mw = hc.load_lock(RUNTIME)["mosswork"]
    found = installed_mosswork(p, target, mw["installDir"])
    if not found:
        raise OpsError(f"{mw['installDir']} 下没有 Mosswork 安装。")
    if found.get("MOSSWORK_RELEASE_TAG") != mw["version"]:
        raise OpsError(f"已安装 {found.get('MOSSWORK_RELEASE_TAG') or '未知版本'}，与锁定版本 {mw['version']} 不同；"
                       "请先运行 ops mosswork-upgrade。")
    target["mosswork"] = {"version": mw["version"], "port": int(found.get("MOSSWORK_PORT") or mw["defaultPort"]),
                          "bind": found.get("MOSSWORK_BIND_ADDRESS") or "0.0.0.0", "installDir": mw["installDir"]}
    target.pop("mosswork_pending", None)
    hc.write_private_json(p["target"], target)
    out(f"已接管 {mw['installDir']} 的 Mosswork {mw['version']}（端口 {target['mosswork']['port']}）。")
    return {"version": mw["version"], "port": target["mosswork"]["port"]}


UPGRADE_BACKUP = r"""
umask 077
backups={backups}
{sudo}install -d -m 700 "$backups"
need_kb=$({sudo}du -sk {install_dir} | awk '{{print $1}}')
free_kb=$(df -Pk "$backups" | awk 'NR==2{{print $4}}')
[ "$free_kb" -gt "$need_kb" ] || {{ echo "备份空间不足：需要约 $((need_kb/1024)) MiB，可用 $((free_kb/1024)) MiB" >&2; exit 1; }}
archive="$backups/moss-server-$(date +%Y%m%d-%H%M%S).tar.gz"
{sudo}bash {install_dir}/stop.sh
trap '{sudo}bash {install_dir}/start.sh' EXIT
project=$({sudo}sed -n 's/^MOSSWORK_PROJECT_NAME=//p' {install_dir}/.env | head -1)
volume=$({sudo}docker volume inspect -f '{{{{.Mountpoint}}}}' "${{project:-moss-server}}_enterprise_workspaces" 2>/dev/null || true)
{sudo}tar -C {parent} -czf "$archive" {name}
if [ -n "$volume" ]; then {sudo}tar -C "$volume" -czf "${{archive%.tar.gz}}-enterprise-workspaces.tar.gz" .; fi
{sudo}bash {install_dir}/start.sh
trap - EXIT
echo "backup=$archive"
"""


def act_mosswork_upgrade(p, a) -> dict[str, Any]:
    """Back up the installation (data, keys, settings), then run the pinned installer with --upgrade."""
    target = require_target(p)
    mw = hc.load_lock(RUNTIME)["mosswork"]
    found = installed_mosswork(p, target, mw["installDir"])
    if not found:
        raise OpsError(f"{mw['installDir']} 下没有 Mosswork 安装，请使用 ops mosswork-install。")
    current = found.get("MOSSWORK_RELEASE_TAG") or ""
    if current == mw["version"]:
        out(f"已是 {mw['version']}，无需升级。运行 ops mosswork-adopt 接管即可。")
        return {"skipped": True, "version": current}
    if not version_tuple(current) or version_tuple(current) > version_tuple(mw["version"]):
        raise OpsError(f"已安装版本 {current or '未知'} 不能升级到 {mw['version']}。")
    if current not in mw.get("upgradableFrom", []):
        out(f"注意：{current} → {mw['version']} 的升级路径未经验证，务必保留备份。")
    sudo = hc.sudo_prefix(target)
    install_dir = mw["installDir"].rstrip("/")
    parent, name = install_dir.rsplit("/", 1)
    backup = "" if a.skip_backup else UPGRADE_BACKUP.format(
        sudo=sudo, backups=shlex.quote(a.backup_dir), install_dir=shlex.quote(install_dir),
        parent=shlex.quote(parent or "/"), name=shlex.quote(name))
    script = backup + installer_script(mw, sudo, "--upgrade")
    port = int(found.get("MOSSWORK_PORT") or mw["defaultPort"])
    target["mosswork_pending"] = {"version": mw["version"], "port": port,
                                  "bind": found.get("MOSSWORK_BIND_ADDRESS") or "0.0.0.0",
                                  "installDir": mw["installDir"], "upgradedFrom": current}
    hc.write_private_json(p["target"], target)
    state = start_job(p, target, "mosswork-upgrade", script)
    out(f"Mosswork {current} → {mw['version']} 升级任务：{state}。"
        + ("已跳过备份。" if a.skip_backup else f"升级前会停止服务并把安装目录完整备份到 {a.backup_dir}（数据库、密钥、配置）。"))
    out(f"运行 ops job-status mosswork-upgrade --wait {MAX_WAIT} 查看进度。")
    return {"job": "mosswork-upgrade", "state": state, "from": current, "to": mw["version"], "_receipt": False}


def console_port_of(found: dict[str, str], info: dict[str, Any]) -> int | None:
    """The Enterprise console port, or None for releases that ship without the console (v0.0.11 and earlier)."""
    port = found.get("MOSSWORK_ENTERPRISE_PORT")
    if (port or "").isdigit():
        return int(port)
    mw = hc.load_lock(RUNTIME)["mosswork"]
    installed = version_tuple(found.get("MOSSWORK_RELEASE_TAG") or info.get("version") or "")
    # Settings unreadable: the pinned release (and anything newer) ships the console on its default port.
    return int(mw.get("consolePort", 8780)) if installed and installed >= version_tuple(mw["version"]) else None


CONSOLE_HOST = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


def console_host(target, inspected: dict[str, Any] | None) -> str | None:
    """The host employees' browsers use to reach the deployment."""
    if target.get("mode") == "local":
        return (inspected or {}).get("primary_ipv4")
    return target.get("host")


def act_console_configure(p, a) -> dict[str, Any]:
    """Point the Enterprise console's sign-in at the address users open (HTTP intranet access)."""
    target = require_target(p)
    info = mosswork_info(target)
    found = installed_mosswork(p, target, info["installDir"]) or {}
    console_port = console_port_of(found, info)
    if console_port is None:
        out(f"Mosswork {found.get('MOSSWORK_RELEASE_TAG') or info.get('version') or ''} 没有企业控制台，跳过。")
        return {"changed": False, "console": False}
    if found.get("MOSSWORK_ENTERPRISE_ORIGIN") or found.get("MOSSWORK_COMPANY_URL", "").startswith("https://"):
        out("企业控制台已配置 HTTPS 入口，保持现有设置。")
        return {"changed": False, "origin": found.get("MOSSWORK_ENTERPRISE_ORIGIN") or found.get("MOSSWORK_COMPANY_URL")}
    if (found.get("MOSSWORK_BIND_ADDRESS") or info.get("bind")) == "127.0.0.1":
        out("Mosswork 只监听 127.0.0.1，企业控制台需要通过反向代理访问，跳过。")
        return {"changed": False}
    host = (a.host or console_host(target, target.get("inspected")) or "").strip()
    if not host or not CONSOLE_HOST.match(host):
        raise OpsError("无法确定用户浏览器访问的主机地址，请用 --host 指定（IP 或主机名）。")
    if found.get("MOSSWORK_ENTERPRISE_LAN_HOST") == host:
        out(f"企业控制台已使用 http://{host}:{console_port}，无需修改。")
        return {"changed": False, "url": f"http://{host}:{console_port}"}
    sudo = hc.sudo_prefix(target)
    env = shlex.quote(info["installDir"].rstrip("/") + "/.env")
    script = (
        "set -euo pipefail\n"
        f"{sudo}sed -i '/^MOSSWORK_ENTERPRISE_LAN_HOST=/d' {env}\n"
        f"echo 'MOSSWORK_ENTERPRISE_LAN_HOST={host}' | {sudo}tee -a {env} >/dev/null\n"
        f"{sudo}bash {shlex.quote(info['installDir'].rstrip('/') + '/start.sh')}\n"
    )
    remote(p, target, script, timeout=600)
    out(f"企业控制台入口：http://{host}:{console_port}（登录跳转 http://{host}:{info['port']}）。")
    return {"changed": True, "url": f"http://{host}:{console_port}"}


# ── Mosswork API access ─────────────────────────────────────────────────────

class Tunnel:
    """Local port forward to the target's loopback Mosswork port."""

    def __init__(self, p, target, port: int):
        self.p, self.target, self.port = p, target, port
        self.proc: subprocess.Popen | None = None
        self.base = f"http://127.0.0.1:{port}"

    def __enter__(self) -> "Tunnel":
        if self.target.get("mode") == "local":
            return self
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            local = s.getsockname()[1]
        args = hc.ssh_base(self.p, self.target)
        args[1:1] = ["-N", "-o", "ExitOnForwardFailure=yes", "-L", f"127.0.0.1:{local}:127.0.0.1:{self.port}"]
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(50):
            if self.proc.poll() is not None:
                raise OpsError("SSH 端口转发失败：" + (self.proc.stderr.read().decode()[-300:] if self.proc.stderr else ""))
            try:
                with socket.create_connection(("127.0.0.1", local), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.2)
        self.base = f"http://127.0.0.1:{local}"
        return self

    def __exit__(self, *exc) -> None:
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def mosswork_info(target) -> dict[str, Any]:
    info = target.get("mosswork")
    if not info:
        raise OpsError("尚未完成 Mosswork 安装（先运行 ops mosswork-install，并等待 job-status 显示成功）。")
    return info


ADMIN_SECRET = "mosswork-admin.json"


def admin_password_hint(p) -> str:
    """How the user replaces a saved admin password that no longer works (never through the chat)."""
    command = f"{shlex.quote(str(p['workspace'] / 'actions' / 'ops'))} mosswork-admin-password"
    return ("这通常是因为首次登录后改过密码。请用户另开一个终端运行下面这条命令，"
            "按提示输入当前的管理员账号和密码（输入不显示）：\n"
            f"  {command}\n"
            "不要在对话中发送密码。用户回复「已完成」后，再重新运行刚才失败的动作。")


def admin_credentials(p, target, info) -> dict[str, str]:
    cached = hc.read_json(p["secrets"] / ADMIN_SECRET)
    if cached and cached.get("stale"):
        # Retrying a rejected password would lock the admin account.
        raise OpsError("保存的 Mosswork 管理员密码已失效。" + admin_password_hint(p))
    if cached and cached.get("username") and cached.get("password"):
        return cached
    path = shlex.quote(info["installDir"] + "/initial-admin.json")
    proc = remote(p, target, f"{hc.sudo_prefix(target)}cat {path}", timeout=30)
    creds = json.loads(proc.stdout)
    hc.write_private_json(p["secrets"] / ADMIN_SECRET, {
        "username": creds["username"], "password": creds["password"], "source": "initial-admin.json"})
    return creds


def mosswork_login(p, base: str, creds) -> str:
    try:
        resp = hc.http_json("POST", f"{base}/api/auth/login",
                            {"username": creds["username"], "password": creds["password"]})
    except hc.HttpError as err:
        if err.status == 401:
            hc.write_private_json(p["secrets"] / ADMIN_SECRET, {
                "username": creds["username"], "password": creds["password"],
                "source": creds.get("source", "initial-admin.json"), "stale": True})
            raise OpsError(f"Mosswork 管理员 {creds['username']} 登录失败：保存的密码不对。"
                           + admin_password_hint(p)) from None
        if err.status == 429:
            raise OpsError(f"Mosswork 管理员账号暂时被锁定（登录失败次数过多）：{hc.error_message(err.body)}。"
                           "请等锁定解除后再重试，不要反复尝试。") from None
        raise OpsError(f"Mosswork 管理员登录失败（HTTP {err.status}）：{hc.error_message(err.body)}。") from None
    return resp["access_token"]


def act_mosswork_admin_password(p, a) -> dict[str, Any]:
    """Run by the user in their own terminal (the agent cannot): check and save the current admin password."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise OpsError("这条命令需要用户本人在终端里运行（会提示输入密码）。")
    target = require_target(p)
    info = mosswork_info(target)
    cached = hc.read_json(p["secrets"] / ADMIN_SECRET) or {}
    default_user = cached.get("username") or "admin"
    try:
        username = input(f"Mosswork 管理员账号 [{default_user}]: ").strip() or default_user
        password = getpass.getpass("当前密码（输入不显示）: ")
    except (EOFError, KeyboardInterrupt):
        raise OpsError("已取消，保存的密码未修改。") from None
    if not password:
        raise OpsError("没有输入密码，保存的密码未修改。")
    with Tunnel(p, target, info["port"]) as tunnel:
        try:
            hc.http_json("POST", f"{tunnel.base}/api/auth/login", {"username": username, "password": password})
        except hc.HttpError as err:
            if err.status == 401:
                raise OpsError("账号或密码不对，保存的密码未修改。确认后再运行一次（多次输错会锁定账号）。") from None
            if err.status == 429:
                raise OpsError(f"账号暂时被锁定：{hc.error_message(err.body)}。请等锁定解除后再运行。") from None
            raise OpsError(f"登录检查失败（HTTP {err.status}）：{hc.error_message(err.body)}。保存的密码未修改。") from None
    hc.write_private_json(p["secrets"] / ADMIN_SECRET, {"username": username, "password": password, "source": "user"})
    out(f"已验证并保存 {username} 的密码（{p['secrets'] / ADMIN_SECRET}，仅当前用户可读）。")
    out("回到部署助手的对话，回复「已完成」。")
    return {"username": username, "verified": True}


def act_mosswork_configure(p, a) -> dict[str, Any]:
    target = require_target(p)
    info = mosswork_info(target)
    router = hc.read_json(p["secrets"] / "router.json")
    if not router or not router.get("api_key"):
        raise OpsError("没有找到 SudoRouter 凭证。请退出并重新运行 Start.command 完成登录。")
    models = hc.chat_models(router.get("models") or [])
    model = a.model or router.get("default_model") or (models[0] if models else None)
    if not model or (models and model not in models):
        raise OpsError(f"模型 {model} 不在可用列表中。可选：{', '.join(models[:30])}")
    chosen = models if a.all_models else [model]
    body = {
        "kind": "openai",
        "base_url": router["base_url"],
        "api_key": router["api_key"],
        "models": [{"id": m, "name": m, "enabled": True, "input": ["text"]} for m in chosen],
        "note": "Configured by SudoCode hosted bootstrap (SudoRouter)",
    }
    creds = admin_credentials(p, target, info)
    with Tunnel(p, target, info["port"]) as tunnel:
        token = mosswork_login(p, tunnel.base, creds)
        providers = hc.http_json("GET", f"{tunnel.base}/api/admin/providers", token=token) or []
        existing = next((x for x in providers if x.get("name") == a.provider_name), None)
        if existing:
            row = hc.http_json("PATCH", f"{tunnel.base}/api/admin/providers/{existing['id']}", body, token=token)
        else:
            row = hc.http_json("POST", f"{tunnel.base}/api/admin/providers", {"name": a.provider_name, **body}, token=token)
        hc.http_json("PUT", f"{tunnel.base}/api/providers/active-model",
                     {"provider_name": a.provider_name, "model": model}, token=token)
    out(f"已在 Mosswork 中{'更新' if existing else '创建'}模型服务「{a.provider_name}」：{router['base_url']}")
    out(f"已启用模型 {len(chosen)} 个，默认模型 {model}。")
    return {"provider_id": row.get("id"), "provider": a.provider_name, "base_url": router["base_url"],
            "models": chosen, "active_model": model, "updated": bool(existing)}


def act_healthcheck(p, a) -> dict[str, Any]:
    target = require_target(p)
    info = mosswork_info(target)
    creds = admin_credentials(p, target, info)
    with Tunnel(p, target, info["port"]) as tunnel:
        token = mosswork_login(p, tunnel.base, creds)
        active = hc.http_json("GET", f"{tunnel.base}/api/providers/active-model", token=token) or {}
        providers = hc.http_json("GET", f"{tunnel.base}/api/admin/providers", token=token) or []
        row = next((x for x in providers if x.get("name") == active.get("provider_name")), None)
        if not row:
            raise OpsError("Mosswork 中没有配置默认模型服务，请先运行 ops mosswork-configure。")
        test = hc.http_json("POST", f"{tunnel.base}/api/admin/providers/{row['id']}/test",
                            {"model_id": active.get("model")}, token=token, timeout=90)
    ok = bool(test.get("ok", test.get("success", True))) if isinstance(test, dict) else True
    host = target.get("host", "127.0.0.1")
    url = f"http://{host}:{info['port']}"
    direct = None
    if target.get("mode") != "local":
        try:
            with socket.create_connection((host, info["port"]), timeout=5):
                direct = True
        except OSError:
            direct = False
    found = installed_mosswork(p, target, info["installDir"]) or {}
    installed = found.get("MOSSWORK_RELEASE_TAG") or info.get("version") or ""
    pinned = hc.load_lock(RUNTIME)["mosswork"]["version"]
    console_port = console_port_of(found, info)
    console_ready = console_url = None
    if console_port is not None:
        probe = remote(p, target, f"curl -s -o /dev/null -m 20 -w '%{{http_code}}' http://127.0.0.1:{console_port}/health/ready",
                       check=False, timeout=60)
        console_ready = probe.stdout.strip() == "200"
        console_host_name = found.get("MOSSWORK_ENTERPRISE_LAN_HOST")
        console_url = (found.get("MOSSWORK_ENTERPRISE_ORIGIN")
                       or (f"http://{console_host_name}:{console_port}" if console_host_name else None))
    out(f"Mosswork 服务：正常（管理员可登录）")
    out(f"模型调用测试（{active.get('provider_name')}/{active.get('model')}）：{'通过' if ok else '失败'}")
    if not ok:
        out("  详情：" + json.dumps(test, ensure_ascii=False)[:400])
    out(f"访问地址：{url}" + ("" if direct in (None, True) else "（本机无法直连该端口，需开放防火墙或使用反向代理）"))
    if console_port is None:
        out(f"企业控制台：Mosswork {installed or '当前版本'} 没有企业控制台（升级到 {pinned} 后提供）")
    else:
        out(f"企业控制台：{'正常' if console_ready else '未就绪'}"
            + (f"，地址 {console_url}（用同一个管理员账号点「企业统一登录」）" if console_url
               else "；尚未设置访问地址，运行 ops console-configure"))
    out(f"管理员账号：{creds['username']}；密码保存在 {p['secrets'] / ADMIN_SECRET}，"
        "请用户自己查看（cat），首次登录后修改密码。改过密码后，以后运维时助手会提示在终端更新保存的密码。")
    return {"url": url, "direct_reachable": direct, "model_test": test, "console_ready": console_ready,
            "console_url": console_url, "_ok": ok and console_ready is not False}


def act_status(p, a) -> dict[str, Any]:
    target = hc.load_target(p)
    router = hc.read_json(p["secrets"] / "router.json") or {}
    out(f"部署目标：{target_label(target) if target else '未设置'}")
    out(f"SudoRouter：{router.get('base_url', '未配置')}，默认模型 {router.get('default_model', '-')}，"
        f"可用模型 {len(hc.chat_models(router.get('models') or []))} 个")
    if target and target.get("mosswork"):
        m = target["mosswork"]
        out(f"Mosswork：{m['version']} 已安装，端口 {m['port']}")
    elif target and target.get("mosswork_pending"):
        out("Mosswork：安装中或未完成（ops job-status mosswork-install）")
    else:
        out("Mosswork：未安装")
    latest: dict[str, dict] = {}
    for f in sorted(p["operations"].glob("*.json")):
        r = hc.read_json(f) or {}
        latest[r.get("action", "?")] = r
    if latest:
        out("最近操作：" + "，".join(f"{k}={'成功' if v.get('ok') else '失败'}" for k, v in latest.items()))
    return {"_receipt": False}


def act_receipts(p, a) -> dict[str, Any]:
    files = sorted(p["operations"].glob("*.json"))[-int(a.last):]
    for f in files:
        r = hc.read_json(f) or {}
        out(f"{r.get('finishedAt')}  {r.get('action'):<20} {'成功' if r.get('ok') else '失败'}  {f.name}")
    if not files:
        out("暂无操作回执。")
    return {"_receipt": False}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ops", description="SudoCode hosted-linux 部署动作")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("status")
    s = sub.add_parser("authorize")
    s.add_argument("--local", action="store_true")
    s.add_argument("--host")
    s.add_argument("--user")
    s.add_argument("--port", default="22")
    s.add_argument("--fingerprint")
    s = sub.add_parser("inspect")
    s.add_argument("--port")
    s = sub.add_parser("docker-install")
    s.add_argument("--mirror", choices=["default", "aliyun"], default="default")
    s = sub.add_parser("mosswork-install")
    s.add_argument("--port")
    s.add_argument("--bind", default="0.0.0.0")
    sub.add_parser("mosswork-adopt")
    s = sub.add_parser("mosswork-upgrade")
    s.add_argument("--backup-dir", default="/srv/moss-server-backups")
    s.add_argument("--skip-backup", action="store_true")
    s = sub.add_parser("console-configure")
    s.add_argument("--host")
    s = sub.add_parser("job-status")
    s.add_argument("name")
    s.add_argument("--wait", default="0")
    s = sub.add_parser("mosswork-configure")
    s.add_argument("--model")
    s.add_argument("--all-models", action="store_true")
    s.add_argument("--provider-name", default="sudorouter")
    sub.add_parser("healthcheck")
    sub.add_parser("mosswork-admin-password")  # user-run only: not in hc.ACTIONS, so the guard refuses it
    s = sub.add_parser("receipts")
    s.add_argument("--last", default="10")
    return parser


HANDLERS: dict[str, Callable[[Any, Any], dict[str, Any]]] = {
    "status": act_status,
    "authorize": act_authorize,
    "inspect": act_inspect,
    "docker-install": act_docker_install,
    "mosswork-install": act_mosswork_install,
    "mosswork-adopt": act_mosswork_adopt,
    "mosswork-upgrade": act_mosswork_upgrade,
    "console-configure": act_console_configure,
    "job-status": act_job_status,
    "mosswork-configure": act_mosswork_configure,
    "healthcheck": act_healthcheck,
    "mosswork-admin-password": act_mosswork_admin_password,
    "receipts": act_receipts,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    p = hc.paths()
    hc.ensure_dirs(p)
    started = hc.utc_now()
    safe_args = {k: v for k, v in vars(args).items() if k != "action"}
    try:
        result = HANDLERS[args.action](p, args)
        ok = bool(result.pop("_ok", True))
        if result.pop("_receipt", True):
            receipt = hc.write_receipt(p, args.action, ok, safe_args, result, started)
            out(f"\n回执：{receipt}")
        return 0 if ok else 1
    except (OpsError, hc.HttpError, subprocess.TimeoutExpired, OSError, ValueError, KeyError) as err:
        message = str(err)
        if isinstance(err, hc.HttpError):
            message = f"{err} {hc.error_message(err.body)}"
        out(f"失败：{message}")
        receipt = hc.write_receipt(p, args.action, False, safe_args, {"error": message}, started)
        out(f"回执：{receipt}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
