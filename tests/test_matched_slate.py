from dataclasses import replace
from fractions import Fraction
from pathlib import Path
import tempfile
import threading
import time
import unittest

from xcstream.continuity import ContinuityProfile
from xcstream.matched_slate import MatchedSlateCache, SlateProfile
from xcstream.runtime import XCstreamApp


def profile(**changes):
    return SlateProfile.from_continuity(replace(ContinuityProfile(
        video_codec='h264',width=1920,height=1080,frame_rate=Fraction(30000,1001),
        pixel_format='yuv420p',bit_depth=8,audio_codec='ac3',sample_rate=48000,
        channel_layout='5.1(side)',channels=6), **changes))


class MatchedSlateTests(unittest.TestCase):
    def test_profile_diagnostics_describe_actual_contract_without_probe(self):
        self.assertEqual(profile(frame_rate=Fraction(60000,1001),audio_codec='aac',
            channel_layout='stereo',channels=2).description,
            'H.264 1920x1080p59.94 8-bit (yuv420p) · AAC 48kHz stereo (2ch)')
        self.assertEqual(profile(video_codec='hevc',width=3840,height=2160,
            pixel_format='yuv420p10le',bit_depth=10,sample_rate=44100).description,
            'HEVC 3840x2160p29.97 10-bit (yuv420p10le) · AC3 44.1kHz 5.1(side) (6ch)')

    def test_created_callback_once_per_published_asset_never_hit_or_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            created=[]; failed=[]
            def build(p,path,stop):
                if p.width == 640: raise ValueError('not validated')
                path.write_bytes(b'validated')
            cache=MatchedSlateCache(tmp,XCstreamApp(),build,lambda:failed.append(True),
                                    created=lambda p, context, elapsed:created.append(p))
            try:
                for _ in range(20): cache.request(profile())
                self.wait_for(lambda:len(created)==1)
                for _ in range(20): cache.request(profile())
                cache.request(profile(width=1280))
                self.wait_for(lambda:len(created)==2)
                cache.request(profile(width=640));self.wait_for(lambda:failed)
                self.assertEqual(created,[profile(),profile(width=1280)])
            finally:self.assertTrue(cache.shutdown())

    def wait_for(self, predicate):
        deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            if predicate(): return
            time.sleep(.005)
        self.fail('Asynchronous cache did not reach expected state')

    def test_normalized_media_contract_excludes_every_source_identity(self):
        p=profile()
        self.assertEqual(p,profile(frame_rate=Fraction(60000,2002)))
        self.assertEqual(p.key,profile(video_profile='High',decoder_config_fingerprint='other').key)
        for change in (dict(width=1280),dict(height=720),dict(frame_rate=Fraction(60)),
                       dict(video_codec='hevc'),dict(audio_codec='aac'),dict(sample_rate=44100),
                       dict(channel_layout='stereo',channels=2),dict(pixel_format='yuv420p10le',bit_depth=10)):
            self.assertNotEqual(p.key,profile(**change).key)
        for change in (dict(video_codec='unknown'),dict(frame_rate=None),dict(channel_layout=''),
                       dict(width=0),dict(audio_codec=''),dict(channels=1),dict(bit_depth=10)):
            self.assertIsNone(profile(**change))

    def test_synthetic_command_preserves_contract_and_has_no_provider_input(self):
        p=profile(); cmd=p.command('ffmpeg',Path('out.mp4'),['drawtext=text=test'])
        self.assertIn('-nostdin',cmd)
        self.assertEqual(cmd[cmd.index('-pix_fmt')+1],'yuv420p')
        self.assertEqual(cmd[cmd.index('-c:a')+1],'ac3')
        self.assertEqual(cmd[cmd.index('-r')+1],'30000/1001')
        self.assertEqual(cmd[cmd.index('-ac')+1],'6')
        self.assertEqual(cmd.count('lavfi'),2)

    def test_asynchronous_deduplication_and_reuse_across_callers(self):
        with tempfile.TemporaryDirectory() as tmp:
            entered=threading.Event(); release=threading.Event(); calls=[]
            def build(p,path,stop):
                calls.append(p.key); entered.set(); release.wait(3)
                path.write_bytes(b'validated media')
            cache=MatchedSlateCache(tmp,XCstreamApp(),build)
            try:
                p=profile()
                callers=[threading.Thread(target=cache.request,args=(p,)) for _ in range(20)]
                for t in callers:t.start()
                for t in callers:t.join(1); self.assertFalse(t.is_alive())
                self.assertTrue(entered.wait(1)); self.assertIsNone(cache.lookup(p))
                self.assertEqual(len(calls),1)
                release.set(); self.wait_for(lambda:cache.lookup(p))
                asset=cache.lookup(p)
                for _ in range(20): cache.request(profile())
                self.assertEqual(cache.lookup(p),asset); self.assertEqual(len(calls),1)
                cache.request(profile(width=1280))
                self.wait_for(lambda:cache.lookup(profile(width=1280)))
                self.assertEqual(len(calls),2)
            finally: release.set(); self.assertTrue(cache.shutdown())
            self.assertEqual(len(list(cache.root.glob('*.mp4'))), 2)

    def test_failure_is_not_published_and_later_request_can_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls=[]; reports=[]
            def build(p,path,stop):
                calls.append(p);path.write_bytes(b'partial')
                if len(calls)==1: raise ValueError('validation failed')
            cache=MatchedSlateCache(tmp,XCstreamApp(),build,lambda:reports.append(True))
            try:
                cache.request(profile());self.wait_for(lambda:reports)
                self.assertIsNone(cache.lookup(profile()))
                self.assertFalse(list(cache.root.glob('*.mp4')))
                cache.request(profile());self.wait_for(lambda:cache.lookup(profile()))
                self.assertEqual(len(calls),2)
            finally:self.assertTrue(cache.shutdown())

    def test_shutdown_fences_late_publication_and_new_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            entered=threading.Event(); release=threading.Event()
            def build(p,path,stop):
                entered.set();release.wait(3);path.write_bytes(b'late')
            cache=MatchedSlateCache(tmp,XCstreamApp(),build)
            cache.request(profile());self.assertTrue(entered.wait(1))
            self.assertFalse(cache.shutdown(timeout=.01))
            cache.request(profile(width=1280));self.assertIsNone(cache.lookup(profile()))
            release.set();self.assertTrue(cache.shutdown())
            self.assertFalse(list(cache.root.glob('*.mp4')))
            cache.request(profile());self.assertFalse(cache._pending)

    def test_startup_cleans_only_stale_owned_artifacts_not_fixed_slate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'.xcstream-matched-slate-v1';root.mkdir()
            for suffix in ('.mp4','.partial.mp4'): (root/(profile().key+suffix)).write_bytes(b'old')
            unrelated=root/'operator-note.txt';unrelated.write_text('keep')
            fixed=Path(tmp)/'.xcstream-outage-slate.mp4';fixed.write_bytes(b'fixed')
            cache=MatchedSlateCache(tmp,XCstreamApp(),lambda *a:None)
            try:
                self.assertFalse(list(root.glob('*.mp4')))
                with self.assertRaises(OSError): MatchedSlateCache(tmp,XCstreamApp(),lambda *a:None)
            finally:self.assertTrue(cache.shutdown())
            self.assertEqual(unrelated.read_text(),'keep');self.assertEqual(fixed.read_bytes(),b'fixed')

    def test_shutdown_before_request_never_creates_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            app=XCstreamApp();cache=MatchedSlateCache(tmp,app,lambda *a:self.fail('builder ran'))
            app.request_shutdown();cache.request(profile())
            self.assertIsNone(cache._worker);self.assertTrue(cache.shutdown())


if __name__=='__main__':unittest.main()
