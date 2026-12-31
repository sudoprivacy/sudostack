"""Refusals of the node installer; e2e_nexus_node.sh installs a real node."""
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parent))
import nexus_node

SPEC = {'schemaVersion': 1, 'archive': 'https://example.invalid/node.tar.gz', 'sha256': 'a' * 64,
        'advertise': '100.64.0.9:2126', 'peers': ['100.64.0.3:2126']}


class NexusNodeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def read(self, spec):
        path = self.root / 'node.json'
        path.write_text(json.dumps(spec))
        return nexus_node.read_spec(path)

    def test_node_file_is_exact(self):
        self.assertEqual(self.read(SPEC), SPEC)
        for change in [{'schemaVersion': 2}, {'role': 'voter'}, {'sha256': 'a' * 63}, {'sha256': 1},
                       {'archive': 'http://example.invalid/node.tar.gz'}, {'peers': []},
                       {'peers': ['100.64.0.9:2126']}, {'advertise': '0.0.0.0:2126'},
                       {'advertise': '8.8.8.8:2126'}, {'advertise': 'node:2126'},
                       {'advertise': '100.64.0.9'}, {'advertise': '100.64.0.9:70000'},
                       {'peers': ['100.64.0.3:2126"\nExecStart=/bin/sh']}]:
            with self.subTest(change), self.assertRaises(ValueError):
                self.read({**SPEC, **change})

    def test_only_releases_that_join_as_learners(self):
        for version in ['v0.8.29-rc.24', 'v0.8.29-rc.100', 'v0.8.29', 'v0.9.0-rc.1']:
            nexus_node.require_learner_release('nexusd-cluster ' + version + ' (plugin-abi 7)\n')
        for version in ['v0.8.29-rc.23', 'v0.8.28', 'v0.8.29-dev', 'unknown']:
            with self.subTest(version), self.assertRaises(ValueError):
                nexus_node.require_learner_release('nexusd-cluster ' + version + ' (plugin-abi 7)\n')

    def archive(self, *members):
        path = self.root / 'node.tar.gz'
        with tarfile.open(path, 'w:gz') as archive:
            for name, kind in members:
                member = tarfile.TarInfo(name)
                member.type, member.mode, member.linkname = kind, 0o755, '/etc/passwd'
                member.size = 4 if kind == tarfile.REGTYPE else 0
                archive.addfile(member, io.BytesIO(b'node') if member.size else None)
        return path

    def test_release_unpacks_only_regular_files_inside_its_directory(self):
        tree = self.root / 'tree'
        nexus_node.unpack(self.archive(('node/bin/run', tarfile.REGTYPE)), tree)
        self.assertEqual((tree / 'bin/run').read_bytes(), b'node')
        for number, member in enumerate([('node/../escape', tarfile.REGTYPE), ('node/link', tarfile.SYMTYPE),
                                         ('node/hard', tarfile.LNKTYPE), ('node', tarfile.REGTYPE)]):
            with self.subTest(member), self.assertRaises(ValueError):
                nexus_node.unpack(self.archive(member), self.root / str(number))
        with self.assertRaises(ValueError):
            nexus_node.unpack(self.archive(('a/x', tarfile.REGTYPE), ('b/x', tarfile.REGTYPE)), self.root / 'two')


if __name__ == '__main__':
    unittest.main()
