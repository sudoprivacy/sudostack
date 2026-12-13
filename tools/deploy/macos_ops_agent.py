"""Prepare the device's SudoCode or managed Nexus service for launchd."""

import argparse
import errno
import fcntl
import grp
import hashlib
from ipaddress import IPv4Address
import json
import platform
import plistlib
import pwd
import os
from pathlib import Path
import pty
import re
import signal
import struct
import subprocess
import sys
import termios


def run():
    root = Path(__file__).resolve().parent.parent
    config = root / 'config'
    workspace = root / 'workspace'
    scode = root / 'bin' / 'scode'
    env = {
        **os.environ, 'TERM': 'xterm-256color',
        'SCODE_GLOBAL_CONFIG_DIR': str(config),
        'SUDO_CODE_CONFIG_HOME': str(config),
        'SCODE_PROJECT_CONFIG_DIR': str(workspace / '.scode'),
    }
    settings = json.loads((config / 'settings.json').read_text())
    agent = settings['agentName']
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,95}', agent):
        raise ValueError('Invalid device Agent name')
    # The native child-manifest boundary expects a zone-safe path. Keep the
    # per-Agent store separate from the Mac application support directory.
    store = Path.home() / '.local' / 'share' / 'sudocode' / 'ops-agents' / agent
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    if store.resolve() != store or store.stat().st_uid != os.getuid():
        raise ValueError('The device account must own its subagent store')
    env['SUDOCODE_AGENT_STORE'] = str(store)
    command = [
        str(scode), '--allow-broad-cwd', '--auth', 'proxy', '--account', settings['auth_profile'],
        '--model', settings['model'], '--permission-mode', settings['permissions']['defaultMode'],
    ]
    with (root / 'run' / 'agent.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        data = subprocess.check_output(
            [str(scode), '--output-format', 'json', '--resume', 'list'],
            cwd=workspace, env=env, timeout=15,
        )
        sessions = json.loads(data)['sessions']
        marker = root / 'run' / 'session.json'
        if marker.exists():
            session = json.loads(marker.read_text())['id']
            if not any(row['id'] == session for row in sessions):
                raise RuntimeError('Managed SudoCode session is missing')
        elif len(sessions) > 1:
            raise RuntimeError('Several sessions are present; select the device session first')
        elif sessions:
            session = sessions[0]['id']
            with marker.open('x') as output:
                json.dump({'id': session}, output)
        else:
            session = None
        if session:
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,110}', session):
                raise ValueError('Unexpected native SudoCode session ID')
            command.extend(('--resume', session))

        pid, terminal = pty.fork()
        if pid == 0:
            os.chdir(workspace)
            os.execve(scode, command, env)

        def forward(signum, _frame):
            try:
                os.kill(pid, signum)
            except ProcessLookupError:
                pass

        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, forward)

        fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack('HHHH', 40, 120, 0, 0))
        print(json.dumps({'event': 'started', 'pid': pid, 'resume': bool(session)}), flush=True)
        # Drain the REPL output without recording user prompts or model responses.
        # CPR replies let the native terminal client query the emulated cursor.
        tail = b''
        try:
            while True:
                try:
                    data = os.read(terminal, 8192)
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    break
                if not data:
                    break
                chunks = (tail + data).split(b'\x1b[6n')
                for _ in chunks[:-1]:
                    os.write(terminal, b'\x1b[1;1R')
                tail = chunks[-1][-3:]
        finally:
            os.close(terminal)
        _, status = os.waitpid(pid, 0)
        return os.waitstatus_to_exitcode(status)


def service_identity(root, label):
    if platform.system() != 'Darwin' or os.getuid() == 0:
        raise ValueError('Prepare the Mac service from the intended non-root device account')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{1,127}', label):
        raise ValueError('Invalid launchd label')
    root = root.resolve(strict=True)
    owner = pwd.getpwuid(os.getuid())
    if root.stat().st_uid != owner.pw_uid:
        raise ValueError('The device account must own its runtime')
    return root, owner


def service_spec(root, label, owner, arguments, workdir):
    return {
        'Label': label,
        'ProgramArguments': arguments,
        'UserName': owner.pw_name,
        'GroupName': grp.getgrgid(owner.pw_gid).gr_name,
        'WorkingDirectory': str(workdir),
        'RunAtLoad': True,
        'KeepAlive': True,
        'ThrottleInterval': 20,
        'ExitTimeOut': 25,
        'ProcessType': 'Background',
        'Umask': 0o077,
        'StandardOutPath': str(root / 'run' / 'launcher.log'),
        'StandardErrorPath': str(root / 'run' / 'launcher-error.log'),
        'EnvironmentVariables': {
            'HOME': owner.pw_dir,
            'PATH': '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin',
        },
    }


def prepare(root, label):
    """Produce a system LaunchDaemon plist for an already enrolled device."""
    root, owner = service_identity(root, label)
    config = root / 'config'
    if not (config / 'sudocode.json').is_file():
        raise ValueError('Configure the approved model account before installing the service')
    for directory in (root / 'run', root / 'workspace'):
        if directory.is_symlink():
            raise ValueError(f'Device directory cannot be redirected: {directory}')
        directory.mkdir(exist_ok=True, mode=0o700)
        if directory.stat().st_uid != owner.pw_uid:
            raise ValueError('The device account must own its workspace and runtime state')
    launcher = root / 'bin' / 'launch-device-agent.py'
    if not launcher.is_file() or launcher.is_symlink():
        raise ValueError('Install this launcher under the runtime bin directory first')
    if not (root / 'bin' / 'scode').is_file():
        raise ValueError('Install the selected SudoCode release first')
    env = {**os.environ, 'SCODE_GLOBAL_CONFIG_DIR': str(config), 'SUDO_CODE_CONFIG_HOME': str(config),
           'SCODE_PROJECT_CONFIG_DIR': str(root / 'workspace' / '.scode')}
    setup = subprocess.check_output(
        [str(root / 'bin' / 'scode'), '--output-format', 'json', 'setup', '--check'],
        env=env, cwd=root / 'workspace', timeout=20,
    )
    agent = json.loads(setup).get('agent') or {}
    settings = json.loads((config / 'settings.json').read_text())
    if agent.get('credential') != 'ready' or agent.get('name') != settings.get('agentName'):
        raise ValueError('The configured device Agent credential is not ready')
    return service_spec(
        root, label, owner, [sys.executable, '-I', '-B', str(launcher)], root / 'workspace',
    )


def prepare_managed(root, label, daemon_sha256, bind):
    """Render one authenticated node over its original, initialized state."""
    root, owner = service_identity(root, label)
    address, _, port = bind.rpartition(':')
    if not IPv4Address(address).is_loopback or not port.isdecimal() or not 0 < int(port) < 65536:
        raise ValueError('The managed node requires a numeric IPv4 loopback address and port')
    daemon = root / 'bin' / 'nexusd-cluster'
    scode = root / 'bin' / 'scode'
    profile = root / 'config' / 'managed-child.json'
    data, identity, workspace = (root / name for name in ('data', 'identity', 'workspace'))
    for path in (root, daemon, scode, profile, data, identity, workspace, root / 'run'):
        if path.resolve(strict=True) != path or path.stat().st_uid != owner.pw_uid:
            raise ValueError(f'Managed service path must belong to the device account: {path}')
        if path.stat().st_mode & 0o022:
            raise ValueError(f'Managed service path is writable by another account: {path}')
    with daemon.open('rb') as binary:
        observed_digest = hashlib.file_digest(binary, 'sha256').hexdigest()
    if not re.fullmatch(r'[a-f0-9]{64}', daemon_sha256) or observed_digest != daemon_sha256:
        raise ValueError('Nexus executable checksum mismatch')
    subprocess.run(['/usr/bin/codesign', '--verify', '--strict', str(daemon)],
                   check=True, capture_output=True, timeout=10)
    for path in (data / '.node_id', data / 'tls' / 'ca.pem',
                 data / 'root' / 'raft' / 'raft.redb', data / 'metastore.redb',
                 identity / 'identity.json'):
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError(f'Original Nexus state is required: {path}')
    binding = json.loads(profile.read_text())
    launch = binding.get('launch') or {}
    if (launch.get('cmd'), launch.get('args'), launch.get('cwd')) != (
        str(scode), ['acp', 'managed'], str(workspace),
    ) or (binding.get('connection') or {}).get('endpoint') != f'https://{bind}':
        raise ValueError('The managed profile must use this runtime and authenticated loopback endpoint')
    spec = service_spec(root, label, owner, [
        str(daemon), '--data-dir', str(data), '--identity-dir', str(identity),
        '--bind-addr', bind, '--advertise-addr', bind,
    ], workspace)
    spec['EnvironmentVariables']['NEXUS_MANAGED_CHILD_PROFILE'] = str(profile)
    return spec


def main():
    if len(sys.argv) == 1:
        return run()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prepare', type=Path, required=True, metavar='RUNTIME')
    parser.add_argument('--label', required=True)
    parser.add_argument('--managed-daemon-sha256')
    parser.add_argument('--bind', default='127.0.0.1:2126')
    args = parser.parse_args()
    try:
        if args.managed_daemon_sha256:
            spec = prepare_managed(args.prepare, args.label, args.managed_daemon_sha256, args.bind)
        else:
            spec = prepare(args.prepare, args.label)
        sys.stdout.buffer.write(plistlib.dumps(spec))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f'{exc}\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
