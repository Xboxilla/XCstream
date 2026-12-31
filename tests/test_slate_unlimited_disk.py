"""Disk library size is not an admission policy; media stays on disk."""
import errno
import os
from fractions import Fraction
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import patch

import test_persistent_slate as persistent
from test_matched_slate import profile
from xcstream.matched_slate import MatchedSlateCache, SyntheticSlateBuilder
from xcstream.runtime import XCstreamApp


class DiskLibrary(unittest.TestCase):
    wait_for = persistent.PersistentSlateTests.wait_for

    @unittest.skipUnless(os.environ.get('XCSTREAM_REAL_CACHE')=='1','Opt-in real persistent media library')
    def test_valid_mp4_library_past_all_limits_and_restart_reuse(self):
        import time
        root=Path(__file__).resolve().parents[1]
        class PaddedBuilder(SyntheticSlateBuilder):
            built=0;validated=0
            def __call__(self,p,path,stop):
                super().__call__(p,path,stop)
                # A legal sparse MP4 free box exercises disk limits without
                # filling the owner's disk or allocating media in memory.
                size=(33 if self.built==0 else 9)*1024**2
                with path.open('ab') as f:
                    f.write(size.to_bytes(4,'big')+b'free');f.truncate(f.tell()+size-8)
                self.validate(p,path,stop);self.built+=1
            def validate(self,*args):
                super().validate(*args);self.validated+=1
        with tempfile.TemporaryDirectory() as tmp:
            from xcstream.media_tools import discover_pair
            build=PaddedBuilder(*discover_pair(root),['null'])
            ps=[profile(width=320+i*2,height=180,frame_rate=Fraction(25),audio_codec='aac',
                        channels=2,channel_layout='stereo') for i in range(34)]
            errors=[];started=time.monotonic();tracemalloc.start()
            try:
                for restart in range(2):
                    cache=MatchedSlateCache(tmp,XCstreamApp(),build,failure=errors.append)
                    try:
                        for p in ps:cache.request(p)
                        deadline=time.monotonic()+150
                        while time.monotonic()<deadline and not errors and not all(cache.lookup(p) for p in ps):time.sleep(.05)
                        self.assertEqual(errors,[])
                        self.assertTrue(all(cache.lookup(p) for p in ps))
                        self.assertGreater(cache._bytes,256*1024**2)
                        self.assertEqual(len(cache._stored),34)
                        self.assertEqual(build.built,34)
                    finally:self.assertTrue(cache.shutdown())
                _,peak=tracemalloc.get_traced_memory()
                self.assertLess(peak,16*1024**2)
                self.assertEqual(build.validated,102) # original, padded, restart full decode
                print(f'Real persistent cache: 34 MP4 assets, {cache._bytes/1024**2:.2f} MiB; '
                      f'102 validations; Python peak {peak/1024**2:.3f} MiB; {time.monotonic()-started:.2f}s')
            finally:tracemalloc.stop()

    def test_prepare_and_restart_over_all_old_limits_without_media_in_memory(self):
        class SparseBuilder:
            def __init__(self): self.built = []; self.validated = []
            def __call__(self, p, path, stop):
                self.built.append(p.key)
                with path.open('wb') as f:
                    f.write(p.key.encode()); f.truncate(33*1024**2)
            def validate(self, p, path, stop):
                with path.open('rb') as f:
                    assert f.read(64) == p.key.encode()
                assert path.stat().st_size == 33*1024**2
                self.validated.append(p.key)
        with tempfile.TemporaryDirectory() as tmp:
            build = SparseBuilder(); profiles = [profile(width=640+2*i) for i in range(34)]
            tracemalloc.start()
            try:
                for restart in range(2):
                    cache = MatchedSlateCache(tmp, XCstreamApp(), build)
                    try:
                        for p in profiles: cache.request(p)
                        self.wait_for(lambda:all(cache.lookup(p) for p in profiles))
                        self.assertEqual(cache._bytes, 34*33*1024**2)
                        self.assertEqual(len(cache._stored), 34)
                    finally: self.assertTrue(cache.shutdown())
                _, peak = tracemalloc.get_traced_memory()
                self.assertLess(peak, 4*1024**2, 'library media must not accumulate in Python memory')
                self.assertEqual(len(build.built), 34)
                self.assertEqual(len(build.validated), 34)
                print(f'cache fixture: 1122 MiB logical disk, 34 assets; Python peak {peak/1024**2:.3f} MiB')
            finally: tracemalloc.stop()

    def test_disk_errors_preserve_other_assets_and_release_job_for_retry(self):
        for code in (errno.ENOSPC, errno.EDQUOT, errno.EACCES, errno.EIO):
            with self.subTest(errno=code), tempfile.TemporaryDirectory() as tmp:
                errors=[]; builder=persistent.Builder(); cache=MatchedSlateCache(tmp,XCstreamApp(),builder,failure=errors.append)
                p=profile(); other=profile(width=640)
                try:
                    cache.request(p); self.wait_for(lambda:cache.lookup(p))
                    def fail(p, path, stop):
                        path.write_bytes(b'partial')
                        raise OSError(code, 'sensitive path must not be logged')
                    cache.builder=fail
                    cache.request(other); self.wait_for(lambda:errors)
                    self.wait_for(lambda:cache._worker is None)
                    self.assertTrue(cache.lookup(p)); self.assertIsNone(cache.lookup(other))
                    self.assertFalse(cache._claims); self.assertFalse(list(cache.root.glob('*.partial.*')))
                    self.assertIn('filesystem error:', errors[0].cause)
                    self.assertNotIn('sensitive',errors[0].cause)
                    cache.builder=builder; cache.request(other); self.wait_for(lambda:cache.lookup(other))
                finally: cache.shutdown()

    def test_cleanup_failure_does_not_strand_worker_or_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            errors=[]; p=profile(); other=profile(width=640)
            def build(p, path, stop): raise OSError(errno.ENOSPC, 'full')
            cache=MatchedSlateCache(tmp,XCstreamApp(),build,failure=errors.append)
            unlink=Path.unlink
            def fail(path,*a,**kw):
                if path.name == p.key+'.partial.mp4': raise PermissionError(errno.EACCES,'denied')
                return unlink(path,*a,**kw)
            try:
                with patch.object(Path,'unlink',fail):
                    cache.request(p); self.wait_for(lambda:len(errors)==2)
                    self.wait_for(lambda:cache._worker is None)
                self.assertFalse(cache._claims)
                cache.builder=persistent.Builder(); cache.request(other); self.wait_for(lambda:cache.lookup(other))
                self.assertTrue(any(e.stage=='partial cleanup' for e in errors))
            finally: cache.shutdown()

    def test_inventory_access_failure_preserves_completed_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=profile();cache=MatchedSlateCache(tmp,XCstreamApp(),persistent.Builder())
            cache.request(p);self.wait_for(lambda:cache.lookup(p));asset=cache.lookup(p)
            self.assertTrue(cache.shutdown());errors=[];original=Path.stat
            def deny(path,*args,**kwargs):
                if path==asset:raise PermissionError(errno.EACCES,'private path')
                return original(path,*args,**kwargs)
            with patch.object(Path,'stat',deny):
                second=MatchedSlateCache(tmp,XCstreamApp(),persistent.Builder(),failure=errors.append)
            try:
                self.assertTrue(asset.exists());self.assertTrue(asset.with_suffix('.json').exists())
                self.assertFalse(second._stored);self.assertEqual(errors[0].stage,'cache inventory')
            finally:second.shutdown()


if __name__ == '__main__': unittest.main()
