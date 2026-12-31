#!/usr/bin/env python3
"""Run one Nexus node on a Linux host as a system service.

The node joins an existing cluster and follows its shared zones as a learner.
Giving it a vote, or taking it out of the membership, is a separate cluster
operation (`nexusd-cluster join --as voter`, `nexusd-cluster remove-voter`).
"""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import platform
import pwd
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.request

from cohost import digest, publish, quoted

SERVICE = 'nexus-node'
UNIT = Path('/etc/systemd/system') / (SERVICE + '.service')
RELEASES = Path('/opt') / SERVICE
STATE = Path('/var/lib') / SERVICE
CERTIFICATE = STATE / 'data/tls/node.pem'
# On tmpfs and readable by root only: the token never reaches a disk here.
JOIN_ENVIRONMENT = Path('/run') / (SERVICE + '-join.env')
# Earlier releases ask for a vote in every zone they discover.
FIRST_LEARNER_RELEASE = (0, 8, 29, 24)
SPEC_KEYS = {'schemaVersion', 'archive', 'sha256', 'advertise', 'peers'}


def run(*command):
    return subprocess.run(command, check=True, capture_output=True, text=True, timeout=120)


def endpoint(value):
    """An overlay `IPv4:port`: the node listens on exactly the address it advertises."""
    host, separator, port = value.rpartition(':') if isinstance(value, str) else ('', '', '')
    if not separator or not re.fullmatch('[1-9][0-9]{0,4}', port) or int(port) > 65535:
        raise ValueError('Expected IPv4:port, got ' + repr(value))
    address = ipaddress.IPv4Address(host)
    if address.is_unspecified or address.is_multicast or address.is_global:
        raise ValueError('Use a private overlay address, got ' + host)
    return value


def read_spec(path):
    spec = json.loads(Path(path).read_text())
    if not isinstance(spec, dict) or set(spec) != SPEC_KEYS or spec['schemaVersion'] != 1:
        raise ValueError('A node file has exactly these keys: ' + ', '.join(sorted(SPEC_KEYS)))
    if not isinstance(spec['sha256'], str) or not re.fullmatch('[a-f0-9]{64}', spec['sha256']):
        raise ValueError('The release archive SHA256 is required')
    if not isinstance(spec['archive'], str) or not spec['archive'].startswith('https://'):
        raise ValueError('The release archive is fetched over https')
    if not isinstance(spec['peers'], list) or not spec['peers']:
        raise ValueError('Name at least one existing cluster member')
    if endpoint(spec['advertise']) in [endpoint(peer) for peer in spec['peers']]:
        raise ValueError('A node cannot be its own peer')
    return spec


def node_environment(spec):
    return {
        'NEXUSD_BIN': str(RELEASES / spec['sha256'] / 'nexusd-cluster'),
        'NEXUS_DATA_DIR': str(STATE / 'data'),
        'NEXUS_IDENTITY_DIR': str(STATE / 'identity'),
        'NEXUS_ADVERTISE_ADDR': spec['advertise'],
        'NEXUS_BIND_ADDR': spec['advertise'],
        'NEXUS_PEERS': ','.join(spec['peers']),
    }


def unit_text(spec):
    start = RELEASES / spec['sha256'] / 'scripts/cluster/start-joiner.sh'
    return '\n'.join([
        '[Unit]',
        'Description=Nexus cluster node',
        'Wants=network-online.target',
        'After=network-online.target',
        # The overlay address can appear long after boot.
        'StartLimitIntervalSec=0',
        '',
        '[Service]',
        'User=' + SERVICE,
        *('Environment=' + quoted(key + '=' + value)
          for key, value in node_environment(spec).items()),
        'EnvironmentFile=-' + str(JOIN_ENVIRONMENT),
        'ExecStart=' + quoted(str(start)),
        'WorkingDirectory=' + str(STATE),
        'StateDirectory=' + SERVICE,
        'StateDirectoryMode=0700',
        'UMask=0077',
        'Restart=always',
        'RestartSec=5',
        'LimitNOFILE=65536',
        'NoNewPrivileges=yes',
        'ProtectSystem=strict',
        'ProtectHome=yes',
        'PrivateTmp=yes',
        'PrivateDevices=yes',
        '',
        '[Install]',
        'WantedBy=multi-user.target',
        '',
    ])


def installed_environment():
    if not UNIT.exists():
        return {}
    return dict(re.findall('^Environment="([A-Z_]+)=(.*)"$', UNIT.read_text(), re.M))


def unpack(archive, destination):
    """Extract the regular files below the release's single top directory."""
    with tarfile.open(archive) as release:
        members = release.getmembers()
        if len({member.name.split('/')[0] for member in members}) != 1:
            raise ValueError('The release archive needs a single top directory')
        for member in members:
            if member.isdir():
                continue
            parts = member.name.split('/')[1:]
            if not member.isfile() or not parts or {'', '.', '..'} & set(parts):
                raise ValueError('Unexpected archive member: ' + member.name)
            target = destination.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with release.extractfile(member) as source, target.open('xb') as copy:
                shutil.copyfileobj(source, copy)
            target.chmod(0o755 if member.mode & 0o111 else 0o644)


def stage(spec):
    """Place the verified release in a directory named by its archive digest."""
    target = RELEASES / spec['sha256']
    if target.is_dir():
        return
    RELEASES.mkdir(mode=0o755, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.stage-', dir=RELEASES) as directory:
        archive, tree = Path(directory) / 'archive', Path(directory) / 'tree'
        with urllib.request.urlopen(spec['archive'], timeout=60) as source, \
                archive.open('xb') as copy:
            shutil.copyfileobj(source, copy)
        if digest(archive) != spec['sha256']:
            raise ValueError('The downloaded release does not match its SHA256')
        tree.mkdir()
        unpack(archive, tree)
        for path in [tree, *(path for path in tree.rglob('*') if path.is_dir())]:
            path.chmod(0o755)
        tree.rename(target)


def require_learner_release(version):
    match = re.match(r'nexusd-cluster v(\d+)\.(\d+)\.(\d+)(?:-rc\.(\d+))?(?= )', version)
    if not match:
        raise ValueError('Unrecognized release: ' + version.strip())
    # A final release follows all of its candidates.
    if tuple(int(part or 1 << 32) for part in match.groups()) < FIRST_LEARNER_RELEASE:
        raise ValueError('This release would ask for a vote when it joins; use v0.8.29-rc.24 or later')


def running():
    """The live process and the digest of the executable it runs."""
    pid = int(run('systemctl', 'show', SERVICE, '--property=MainPID', '--value').stdout or 0)
    try:
        return {'pid': pid, 'binarySha256': digest(Path('/proc') / str(pid) / 'exe')} if pid else None
    except FileNotFoundError:
        return None


def wait(condition, seconds, failure):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.5)
    raise ValueError(failure + '; see: journalctl -u ' + SERVICE)


def enroll(token_file, seconds):
    """Start once with the cluster's join token, until the node has its certificate."""
    token = Path(token_file).read_text().strip()
    if not re.fullmatch(r'[\x21-\x7e]+', token):
        raise ValueError('The join token file does not hold one token')
    JOIN_ENVIRONMENT.unlink(missing_ok=True)
    publish(JOIN_ENVIRONMENT, ('NEXUS_JOIN_TOKEN=' + token + '\n').encode(), 0o600)
    try:
        run('systemctl', 'restart', SERVICE)
        wait(CERTIFICATE.exists, seconds, 'The node did not enroll')
    finally:
        JOIN_ENVIRONMENT.unlink(missing_ok=True)


def apply(spec, token_file, seconds):
    """Make this host run what the node file says."""
    address = installed_environment().get('NEXUS_ADVERTISE_ADDR', spec['advertise'])
    if address != spec['advertise']:
        raise ValueError('This node is known to its cluster as ' + address +
                         '; an address change is a membership change')
    enrolled = CERTIFICATE.exists()
    if not enrolled and not token_file:
        raise ValueError('A node that has not enrolled needs --join-token-file')
    stage(spec)
    require_learner_release(run(node_environment(spec)['NEXUSD_BIN'], '--version').stdout)
    try:
        pwd.getpwnam(SERVICE)
    except KeyError:
        run('useradd', '--system', '--user-group', '--home-dir', str(STATE), '--no-create-home',
            '--shell', '/usr/sbin/nologin', SERVICE)
    text = unit_text(spec)
    changed = not UNIT.exists() or UNIT.read_text() != text
    if changed:
        replacement = UNIT.with_name('.' + UNIT.name + '.new')
        replacement.unlink(missing_ok=True)
        publish(replacement, text.encode(), 0o644)
        replacement.replace(UNIT)
    run('systemctl', 'daemon-reload')
    run('systemctl', 'enable', SERVICE)
    if not enrolled:
        enroll(token_file, seconds)
    # The process that enrolled carries the token in its environment until it restarts.
    run('systemctl', 'restart' if changed or not enrolled else 'start', SERVICE)
    expected = digest(node_environment(spec)['NEXUSD_BIN'])
    wait(lambda: (running() or {}).get('binarySha256') == expected, seconds,
         'The requested release did not start')
    wait(lambda: status()['healthy'], seconds, 'The node did not become healthy')
    return status()


def status():
    """Show the process and the node's own live audit of its replicas."""
    process, environment = running(), installed_environment()
    report = {'service': SERVICE, 'process': process, 'healthy': False, 'audit': None}
    if process and environment:
        audit = subprocess.run(
            ['runuser', '-u', SERVICE, '--', environment['NEXUSD_BIN'], 'doctor', '--live',
             '--data-dir', environment['NEXUS_DATA_DIR']],
            env={'PATH': os.environ['PATH'], **environment}, cwd='/',
            capture_output=True, text=True, timeout=60)
        lines = (audit.stdout + audit.stderr).splitlines()
        # A node that has yet to join holds only its own root zone.
        joined = any(line.startswith("## zone '") and line != "## zone 'root'" for line in lines)
        report.update(healthy=audit.returncode == 0 and joined, audit=lines)
    return report


def remove():
    """Stop the service and drop its unit; the node's identity and data stay."""
    if UNIT.exists():
        run('systemctl', 'disable', '--now', SERVICE)
        UNIT.unlink()
        run('systemctl', 'daemon-reload')
    return {'service': SERVICE, 'installed': False, 'retained': str(STATE)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    action = commands.add_parser('apply', help=apply.__doc__)
    action.add_argument('spec', type=Path)
    action.add_argument('--join-token-file', type=Path)
    action.add_argument('--wait', type=int, default=120, metavar='SECONDS')
    commands.add_parser('status', help=status.__doc__)
    commands.add_parser('remove', help=remove.__doc__)
    options = parser.parse_args()
    if platform.system() != 'Linux' or os.geteuid() != 0:
        parser.error('Run as root on the Linux host that carries the node')
    try:
        if options.command == 'apply':
            report = apply(read_spec(options.spec), options.join_token_file, options.wait)
        else:
            report = status() if options.command == 'status' else remove()
    except subprocess.CalledProcessError as error:
        raise SystemExit(str(error) + '\n' + error.stderr)
    except (ValueError, OSError, tarfile.TarError) as error:
        raise SystemExit('nexus-node: ' + str(error))
    print(json.dumps(report, indent=2))
    if options.command == 'status' and not report['healthy']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
