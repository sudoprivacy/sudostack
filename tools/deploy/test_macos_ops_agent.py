"""The managed launchd job must name its original node and pinned runtime."""

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from macos_ops_agent import prepare_managed


class ManagedLaunchdTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.label = 'dev.sudo.nexus-managed-fixture'
        self.bind = '127.0.0.1:2128'
        self.owner = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid(),
                                     pw_name='device', pw_dir=str(self.root))
        for directory in ('bin', 'config', 'data/tls', 'data/root/raft',
                          'identity', 'workspace', 'run'):
            (self.root / directory).mkdir(parents=True, mode=0o700)
        for name in ('bin/nexusd-cluster', 'bin/scode', 'data/.node_id',
                     'data/tls/ca.pem', 'data/metastore.redb',
                     'data/root/raft/raft.redb', 'identity/identity.json'):
            (self.root / name).write_bytes(b'fixture')
        self.sha256 = hashlib.sha256(b'fixture').hexdigest()
        (self.root / 'config/managed-child.json').write_text(json.dumps({
            'connection': {'endpoint': f'https://{self.bind}'},
            'launch': {
                'cmd': str(self.root / 'bin/scode'), 'args': ['acp', 'managed'],
                'cwd': str(self.root / 'workspace'),
            },
        }))

    def prepare(self, sha256=None, bind=None):
        with (patch('macos_ops_agent.service_identity', return_value=(self.root, self.owner)),
              patch('macos_ops_agent.subprocess.run') as codesign):
            result = prepare_managed(self.root, self.label, sha256 or self.sha256, bind or self.bind)
            codesign.assert_called_once()
            return result

    def test_launches_original_node_as_device_account(self):
        job = self.prepare()
        self.assertEqual(job['UserName'], 'device')
        self.assertTrue(job['KeepAlive'])
        self.assertEqual(job['ProgramArguments'], [
            str(self.root / 'bin/nexusd-cluster'), '--data-dir', str(self.root / 'data'),
            '--identity-dir', str(self.root / 'identity'),
            '--bind-addr', self.bind, '--advertise-addr', self.bind,
        ])
        self.assertEqual(job['EnvironmentVariables']['NEXUS_MANAGED_CHILD_PROFILE'],
                         str(self.root / 'config/managed-child.json'))

    def test_refuses_changed_binary_or_mismatched_listener(self):
        with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
            self.prepare(sha256='1' * 64)
        with self.assertRaisesRegex(ValueError, 'authenticated loopback endpoint'):
            self.prepare(bind='127.0.0.1:2228')

    def test_refuses_missing_original_state(self):
        (self.root / 'identity/identity.json').unlink()
        with self.assertRaises(FileNotFoundError):
            self.prepare()
