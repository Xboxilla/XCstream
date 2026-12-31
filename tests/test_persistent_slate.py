"""Persistent cache admission never treats retained files as validated media."""
from dataclasses import asdict
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from test_matched_slate import profile
from xcstream.matched_slate import MatchedSlateCache
from xcstream.runtime import XCstreamApp


class Builder:
    def __init__(self):
        self.built = []; self.validated = []; self.release = threading.Event(); self.release.set()

    def __call__(self, p, path, stop):
        self.built.append(p); path.write_bytes(b'valid:' + p.key.encode())

    def validate(self, p, path, stop):
        self.validated.append(p); self.release.wait(3)
        if path.read_bytes() != b'valid:' + p.key.encode(): raise ValueError('corrupt media')


class PersistentSlateTests(unittest.TestCase):
    def wait_for(self, condition):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if condition(): return
            time.sleep(.005)
        self.fail('cache worker deadline')

    def seed(self, root, p, size=None, schema=1):
        root.mkdir(exist_ok=True)
        (root / (p.key + '.json')).write_text(json.dumps({'schema':schema, 'profile':asdict(p)}))
        asset = root / (p.key + '.mp4')
        if size is None: asset.write_bytes(b'valid:' + p.key.encode())
        else:
            with asset.open('wb') as handle: handle.truncate(size)
        return asset

    def test_restart_requires_validation_then_reuses_without_encode_or_created_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = Builder(); created = []; p = profile()
            first = MatchedSlateCache(tmp, XCstreamApp(), build, created=lambda *args:created.append(args))
            first.request(p, context='T2: Channel — Programme')
            self.wait_for(lambda:first.lookup(p)); asset = first.lookup(p)
            self.assertTrue(first.shutdown()); before = asset.stat().st_mtime_ns
            self.assertEqual(len(created), 1)
            self.assertEqual(created[0][:2], (p, 'T2: Channel — Programme'))
            self.assertGreaterEqual(created[0][2], 0)
            build.release.clear()
            second = MatchedSlateCache(tmp, XCstreamApp(), build, created=lambda *args:created.append(args))
            try:
                self.assertIsNone(second.lookup(p))
                second.request(p); self.wait_for(lambda:build.validated)
                self.assertIsNone(second.lookup(p), 'in-flight validation is not readiness')
                for _ in range(20): second.request(p)
                build.release.set(); self.wait_for(lambda:second.lookup(p))
                self.assertEqual(build.built, [p]); self.assertEqual(build.validated, [p])
                self.assertEqual(asset.stat().st_mtime_ns, before); self.assertEqual(len(created), 1)
            finally: build.release.set(); self.assertTrue(second.shutdown())
            self.assertTrue(asset.is_file())

    def test_corrupt_media_regenerates_only_after_validation_rejects_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = profile(); root = Path(tmp)/'.xcstream-matched-slate-v1'
            asset = self.seed(root,p); asset.write_bytes(b'corrupt')
            build = Builder(); cache = MatchedSlateCache(tmp,XCstreamApp(),build)
            try:
                cache.request(p); self.wait_for(lambda:cache.lookup(p))
                self.assertEqual(build.validated, [p]); self.assertEqual(build.built, [p])
                self.assertEqual(cache._bytes, asset.stat().st_size)
            finally: self.assertTrue(cache.shutdown())

    def test_incomplete_invalid_incompatible_entries_and_unrelated_files(self):
        for kind in ('missing-metadata','missing-media','bad-json','incompatible','presentation','wrong-key','partial','symlink'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                p=profile(); root=Path(tmp)/'.xcstream-matched-slate-v1'
                asset=self.seed(root,p); metadata=root/(p.key+'.json')
                unrelated=Path(tmp)/'operator-file'; unrelated.write_text('keep')
                if kind=='missing-metadata': metadata.unlink()
                elif kind=='missing-media': asset.unlink()
                elif kind=='bad-json': metadata.write_text('not json')
                elif kind=='incompatible': self.seed(root,p,schema=99)
                elif kind=='presentation':
                    record=json.loads(metadata.read_text()); record['presentation']='old overlay'
                    metadata.write_text(json.dumps(record))
                elif kind=='wrong-key': metadata.write_text(json.dumps({'schema':1,'profile':asdict(profile(width=1280))}))
                elif kind=='partial': asset.rename(root/(p.key+'.partial.mp4'))
                else: asset.unlink(); asset.symlink_to(unrelated)
                build=Builder(); cache=MatchedSlateCache(tmp,XCstreamApp(),build)
                try:
                    self.assertIsNone(cache.lookup(p)); self.assertFalse(cache._stored)
                    cache.request(p); self.wait_for(lambda:cache.lookup(p))
                    self.assertEqual(build.built,[p]); self.assertEqual(build.validated,[])
                    self.assertEqual(unrelated.read_text(),'keep')
                finally: self.assertTrue(cache.shutdown())

    def test_restart_retains_assets_beyond_former_limits_without_loading_media(self):
        for count,size in ((35,1024),(10,32*1024**2),(1,32*1024**2+1)):
            with self.subTest(count=count,size=size), tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)/'.xcstream-matched-slate-v1'
                for i in range(count): self.seed(root,profile(width=640+i*2),size=size)
                cache=MatchedSlateCache(tmp,XCstreamApp(),Builder())
                try:
                    self.assertEqual(len(cache._stored),count)
                    self.assertEqual(len(list(root.glob('*.mp4'))),count)
                    self.assertEqual(cache._bytes,count*size)
                    self.assertFalse(cache._assets, 'inventory does not load or qualify media')
                    cache.request(profile(width=1920))
                    self.wait_for(lambda:cache.lookup(profile(width=1920)))
                finally: self.assertTrue(cache.shutdown())

    def test_cancelled_restart_validation_keeps_completed_asset_and_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=profile(); asset=self.seed(Path(tmp)/'.xcstream-matched-slate-v1',p)
            build=Builder(); build.release.clear(); cache=MatchedSlateCache(tmp,XCstreamApp(),build)
            cache.request(p); self.wait_for(lambda:build.validated)
            self.assertFalse(cache.shutdown(timeout=.01))
            with self.assertRaises(OSError): MatchedSlateCache(tmp,XCstreamApp(),Builder())
            build.release.set(); self.assertTrue(cache.shutdown())
            self.assertTrue(asset.is_file()); self.assertIsNone(cache.lookup(p))

    def test_metadata_publication_failure_leaves_no_unaccounted_media(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            reports=[]; cache=MatchedSlateCache(tmp,XCstreamApp(),Builder(),lambda:reports.append(True))
            replace=os.replace
            def failure(source,target):
                if str(target).endswith('.json'): raise OSError('injected metadata failure')
                return replace(source,target)
            try:
                with patch('xcstream.matched_slate.os.replace',side_effect=failure):
                    cache.request(profile()); self.wait_for(lambda:reports)
                self.assertIsNone(cache.lookup(profile())); self.assertEqual(cache._bytes,0)
                self.assertFalse(list(cache.root.glob('*.mp4')))
                cache.request(profile()); self.wait_for(lambda:cache.lookup(profile()))
            finally: self.assertTrue(cache.shutdown())

    def test_changed_validated_asset_is_not_reused_and_normal_request_can_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            build=Builder(); cache=MatchedSlateCache(tmp,XCstreamApp(),build); p=profile()
            try:
                cache.request(p); self.wait_for(lambda:cache.lookup(p))
                asset=cache.lookup(p); asset.write_bytes(b'damaged after validation')
                self.assertIsNone(cache.lookup(p))
                cache.request(p); self.wait_for(lambda:cache.lookup(p))
                self.assertEqual(build.built,[p,p]); self.assertEqual(build.validated,[p])
            finally: self.assertTrue(cache.shutdown())


if __name__ == '__main__': unittest.main()
