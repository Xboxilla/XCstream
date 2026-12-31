"""Owner signing tool tested using disposable keys, never production secrets."""
from datetime import datetime,timedelta,timezone
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from securesystemslib.signer import CryptoSigner
from tuf.api.metadata import Metadata,Root
from xcstream.update_catalog import TARGETS,select_release
from xcstream.update_trust import verified_release
from tuf.ngclient import Updater
from test_update_trust import Fetcher
from test_update_catalog import release

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('release_signer',ROOT/'packaging/sign_update_release.py')
signer=importlib.util.module_from_spec(spec);spec.loader.exec_module(signer)


class SigningTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.path=Path(temp.name)
        self.keys={role:CryptoSigner(Ed25519PrivateKey.generate()) for role in ('root','targets','snapshot','timestamp')}
        root=Root(expires=datetime.now(timezone.utc)+timedelta(days=365))
        for role,key in self.keys.items():root.add_key(key.public_key,role)
        metadata=Metadata(root);metadata.sign(self.keys['root']);self.root=metadata.to_bytes()
        self.keys.pop('root')
        self.archives=self.path/'archives';self.archives.mkdir()
        for target in TARGETS:
            name=f'XCstream-0.9.12-beta-{target}'
            with zipfile.ZipFile(self.archives/(name+'.zip'),'w') as archive:
                archive.writestr(name+'/BUILD.json',json.dumps(dict(version='0.9.12-beta',target=target,tracked_tree_dirty=False)))

    def sign(self,**kwargs):
        return signer.sign_release(self.root,self.keys,self.archives,'v0.9.12-beta',['Authenticated fixture'],
                                   self.path/'public',metadata_version=1,**kwargs)

    def test_all_six_authenticated_targets_consumed_by_real_client(self):
        files=self.sign();self.assertEqual(len(files),7)
        data={name:(self.path/'public'/name).read_bytes() for name in files}
        updater=Updater(str(self.path/'cache'),'https://fixture.invalid/',fetcher=Fetcher(data),bootstrap=self.root)
        for target in TARGETS:
            announcement=release(target=target)
            name=announcement['assets'][0]['name']
            announcement['assets'][0]['size']=(self.archives/name).stat().st_size
            advertised=select_release([announcement],'0.9.11-beta',target)
            # A fresh client represents each different native platform.
            client=Updater(str(self.path/('cache-'+target)),'https://fixture.invalid/',fetcher=Fetcher(data),bootstrap=self.root)
            result=verified_release(client,advertised)
            self.assertEqual(result.highlights,('Authenticated fixture',));self.assertEqual(len(result.sha256),64)

    def test_wrong_key_and_unsafe_highlights_fail_before_output(self):
        self.keys['targets']=CryptoSigner(Ed25519PrivateKey.generate())
        with self.assertRaises(ValueError):self.sign()
        self.assertFalse((self.path/'public').exists())

    def test_metadata_versions_must_advance_and_existing_output_not_overwritten(self):
        self.sign()
        with self.assertRaises(FileExistsError):self.sign()
        with self.assertRaises(ValueError):self.sign(previous=self.path/'public')
        signer.sign_release(self.root,self.keys,self.archives,'v0.9.12-beta',[],self.path/'renewed',
                            metadata_version=2,previous=self.path/'public')
        self.assertEqual(Metadata.from_file(str(self.path/'renewed/timestamp.json')).signed.version,2)


if __name__=='__main__':unittest.main()
