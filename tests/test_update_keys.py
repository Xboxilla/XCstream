"""Ephemeral test keys only. No production signing material is created."""
import importlib.util
from pathlib import Path
import stat
import os
import tempfile
import unittest
from cryptography.hazmat.primitives import serialization
from tuf.api.metadata import Metadata

PATH = Path(__file__).resolve().parents[1]/'packaging/setup_update_keys.py'
spec = importlib.util.spec_from_file_location('setup_update_keys', PATH)
keys = importlib.util.module_from_spec(spec); spec.loader.exec_module(keys)


class OfflineKeysTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/'owner-keys'
        self.passwords = {n: 'disposable-test-passphrase-'+n for n in keys.NAMES}

    def test_encrypted_keys_permissions_and_public_root_threshold(self):
        digest = keys.create_keys(self.path, self.passwords)
        self.assertEqual(len(digest), 64)
        metadata = Metadata.from_file(str(self.path/'public/root.json'))
        self.assertEqual(metadata.signed.roles['root'].threshold, 2)
        self.assertEqual(len(metadata.signed.roles['root'].keyids), 3)
        for role in ('targets','snapshot','timestamp'):
            self.assertEqual(len(metadata.signed.roles[role].keyids), 1)
        signatures = list(metadata.signatures.items())
        metadata.signed.verify_delegate('root', metadata.signed_bytes, dict(signatures[:2]))
        with self.assertRaises(Exception):
            metadata.signed.verify_delegate('root', metadata.signed_bytes, dict(signatures[:1]))
        for name in keys.NAMES:
            path = self.path/'private'/(name+'.pem')
            self.assertIn(b'ENCRYPTED PRIVATE KEY',path.read_bytes())
            with self.assertRaises(ValueError):
                serialization.load_pem_private_key(path.read_bytes(),b'wrong')
        self.assertNotIn(b'PRIVATE', (self.path/'public/root.json').read_bytes())

    @unittest.skipUnless(os.name=='posix','Owner offline key setup supports POSIX permissions, not Windows ACLs')
    def test_offline_private_key_permissions(self):
        keys.create_keys(self.path,self.passwords)
        for name in keys.NAMES:
            self.assertEqual(stat.S_IMODE((self.path/'private'/(name+'.pem')).stat().st_mode),0o600)

    def test_existing_destination_not_overwritten(self):
        self.path.mkdir(); sentinel=self.path/'keep'; sentinel.write_text('unchanged')
        with self.assertRaises(FileExistsError): keys.create_keys(self.path,self.passwords)
        self.assertEqual(sentinel.read_text(),'unchanged')
        self.assertEqual(list(self.path.iterdir()),[sentinel])

    def test_bad_passwords_do_not_create_destination(self):
        for passwords in ({},dict(self.passwords,targets='short')):
            with self.assertRaises(ValueError): keys.create_keys(self.path,passwords)
            self.assertFalse(self.path.exists())

    def test_tampered_root_signature_rejected(self):
        keys.create_keys(self.path,self.passwords)
        metadata=Metadata.from_file(str(self.path/'public/root.json'))
        metadata.signed.version+=1
        with self.assertRaises(Exception):
            metadata.signed.verify_delegate('root',metadata.signed_bytes,metadata.signatures)


if __name__ == '__main__': unittest.main()
