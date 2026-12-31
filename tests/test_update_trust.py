"""Actual TUF signature verification using disposable offline repositories."""
from datetime import datetime,timedelta,timezone
import hashlib
import tempfile
import unittest
from urllib.parse import urlsplit
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from securesystemslib.signer import CryptoSigner
from tuf.api.metadata import Metadata,Root,Targets,TargetFile,Snapshot,Timestamp,MetaFile
from tuf.api.exceptions import DownloadHTTPError
from tuf.ngclient import Updater
from tuf.ngclient.fetcher import FetcherInterface
from xcstream.update_catalog import select_release
from xcstream.update_trust import verified_release
from test_update_catalog import release


class Fetcher(FetcherInterface):
    def __init__(self,data):self.data=data
    def _fetch(self,url):
        name=urlsplit(url).path.rsplit('/',1)[-1]
        if name not in self.data:raise DownloadHTTPError('Missing fixture',404)
        yield self.data[name]


class TrustTests(unittest.TestCase):
    def repository(self,custom=None,*,expired=False,tamper=False):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        signers={r:CryptoSigner(Ed25519PrivateKey.generate()) for r in ('root','targets','snapshot','timestamp')}
        expires=datetime.now(timezone.utc)+timedelta(days=1)
        root=Root(expires=expires)
        for role,key in signers.items():root.add_key(key.public_key,role)
        def signed(value,role):
            m=Metadata(value);m.sign(signers[role]);return m.to_bytes()
        anchor=signed(root,'root')
        ad=select_release([release()],'0.9.11-beta','darwin-arm64')
        fields=custom if custom is not None else dict(version=ad.tag,target=ad.target,highlights=['Signed highlight'])
        target=TargetFile(ad.size,{'sha256':hashlib.sha256(b'fixture').hexdigest()},ad.package_name,
                          {'custom':fields})
        targets=signed(Targets(expires=expires,targets={ad.package_name:target}),'targets')
        if tamper: targets=targets.replace(b'Signed highlight',b'Unsafe highlight')
        def meta(data):return MetaFile(1,len(data),{'sha256':hashlib.sha256(data).hexdigest()})
        snapshot=signed(Snapshot(expires=expires,meta={'targets.json':meta(targets)}),'snapshot')
        timestamp=signed(Timestamp(expires=datetime.now(timezone.utc)-timedelta(days=1) if expired else expires,
                                   snapshot_meta=meta(snapshot)),'timestamp')
        updater=Updater(temp.name,'https://fixture.invalid/',fetcher=Fetcher({
            'timestamp.json':timestamp,'1.snapshot.json':snapshot,'1.targets.json':targets}),bootstrap=anchor)
        return updater,ad

    def test_authenticated_highlights_and_five_item_limit(self):
        updater,ad=self.repository(dict(version='v0.9.12-beta',target='darwin-arm64',highlights=[str(i) for i in range(8)]))
        self.assertEqual(verified_release(updater,ad).highlights,('0','1','2','3','4'))

    def test_missing_highlights_omitted(self):
        updater,ad=self.repository(dict(version='v0.9.12-beta',target='darwin-arm64'))
        self.assertEqual(verified_release(updater,ad).highlights,())

    def test_tampered_signature_and_expired_metadata_fail_closed(self):
        for args in (dict(tamper=True),dict(expired=True)):
            with self.subTest(args=args):
                updater,ad=self.repository(**args)
                with self.assertRaises(Exception):verified_release(updater,ad)

    def test_wrong_version_platform_and_terminal_controls_rejected(self):
        base=dict(version='v0.9.12-beta',target='darwin-arm64')
        for changes in (dict(version='v0.9.13-beta'),dict(target='windows-arm64'),
                        dict(highlights=['\x1b]8;;https://evil.invalid\x07link']),dict(highlights='not a list')):
            with self.subTest(changes=changes):
                updater,ad=self.repository(base|changes)
                with self.assertRaises(ValueError):verified_release(updater,ad)


if __name__=='__main__':unittest.main()
