"""Bounded worker scheduling and diagnostics; no provider or runtime storage."""
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
import tempfile
import os
import threading
import time
import unittest
from unittest.mock import patch

from xcstream.continuity import ContinuityProfile
from xcstream.custom_slate import CustomSlateCache, CustomVideoBuilder
from xcstream.matched_slate import MatchedSlateCache, SlateBuildError, SyntheticSlateBuilder
from xcstream.runtime import XCstreamApp
from test_matched_slate import profile
import test_acquisition_recent_events as runtime


class SlatePriority(unittest.TestCase):
    def wait(self, condition):
        deadline = time.monotonic() + 3
        while not condition() and time.monotonic() < deadline: time.sleep(.005)
        self.assertTrue(condition())

    def test_five_tuners_global_default_priority_single_worker_and_immediate_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'custom.mp4'; source.write_bytes(b'fixture')
            entered=threading.Event(); release=threading.Event(); order=[]; pending=[]; ready=[]
            active=0; maximum=0
            def build(p, path, stop):
                nonlocal active, maximum
                active+=1; maximum=max(maximum,active)
                order.append(('custom' if hasattr(p,'source_version') else 'default',p.width,p.video_codec))
                entered.set(); self.assertTrue(release.wait(3))
                path.write_bytes(b'validated fixture'); active-=1
            cache=CustomSlateCache(tmp,XCstreamApp(),build,custom_video=str(source),
                                   pending=lambda p,c:pending.append(p),created=lambda p,c,elapsed:ready.append(p))
            try:
                profiles=[profile(width=w,video_codec='hevc' if w>=3000 else 'h264',
                                  height=2160 if w>=3000 else 1080) for w in (1920,1280,2560,3200,3840)]
                cache.request(profiles[0],context='T1'); self.assertTrue(entered.wait(1))
                for i,p in enumerate(profiles[1:],2): cache.request(p,context=f'T{i}')
                started=time.thread_time()  # what it takes itself, not what else the computer does
                for _ in range(100):
                    for p in profiles: self.assertIsNone(cache.select(p))
                self.assertLess(time.thread_time()-started,.5)
                release.set(); self.wait(lambda:len(ready)==10)
                self.assertEqual([kind for kind,_,_ in order],['default']*5+['custom']*5)
                self.assertEqual(maximum,1)
                self.assertEqual(len(pending),10)
                for p in profiles:
                    self.assertEqual(cache.select(p).kind,'CUSTOM_MATCHED')
                    cache.request(p)
                self.assertEqual(len(pending),10)
            finally: release.set(); cache.shutdown()

    def test_running_custom_not_preempted_but_pending_defaults_go_next(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'custom.mp4'; source.write_bytes(b'fixture')
            active_custom=threading.Event(); release=threading.Event(); order=[]
            def build(p,path,stop):
                custom=hasattr(p,'source_version'); order.append((custom,p.width))
                if custom and p.width==1920: active_custom.set(); self.assertTrue(release.wait(3))
                path.write_bytes(b'ok')
            cache=CustomSlateCache(tmp,XCstreamApp(),build,custom_video=str(source))
            try:
                cache.request(profile()); self.assertTrue(active_custom.wait(1))
                cache.request(profile(width=1280)); cache.request(profile(width=640))
                release.set(); self.wait(lambda:len(order)==6)
                self.assertEqual(order,[(False,1920),(True,1920),(False,1280),(False,640),(True,1280),(True,640)])
            finally: release.set(); cache.shutdown()

    def test_pending_timeout_validation_and_deduplication(self):
        for stage,cause in (('media generation','timed out (120s)'),
                            ('media probe/decode validation','codec/profile mismatch')):
            with self.subTest(stage=stage),tempfile.TemporaryDirectory() as tmp:
                failed=[]; pending=[]
                def build(*args): raise SlateBuildError(cause,stage)
                cache=MatchedSlateCache(tmp,XCstreamApp(),build,failure=failed.append,
                                        pending=lambda p,c:pending.append(p))
                try:
                    cache.request(profile()); self.wait(lambda:len(failed)==1)
                    self.wait(lambda:cache._worker is None)
                    cache.request(profile()); self.wait(lambda:cache._worker is None)
                    self.assertEqual(len(failed),1); self.assertEqual(len(pending),1)
                    self.assertEqual((failed[0].stage,failed[0].cause),(stage,cause))
                    self.assertIsNone(cache.select(profile()))
                    cache._bytes=256*1024**2
                    cache.request(profile(width=1280)); cache.request(profile(width=1280))
                    self.wait(lambda:len(failed)==2)
                    self.assertEqual(failed[-1].outcome,'FAILED')
                    self.assertEqual(failed[-1].cause,cause)
                finally: cache.shutdown()

    def test_unsupported_disabled_custom_and_disk_only_diagnostics(self):
        state=runtime.M['EmulatorState'](Path('/tmp'),5)
        import queue
        disk=queue.Queue()
        with tempfile.TemporaryDirectory() as tmp,patch.dict(runtime.G,_state=state,LOG_QUEUE=disk):
            cache=MatchedSlateCache(tmp,XCstreamApp(),lambda p,path,stop:path.write_bytes(b'ok'),
                created=runtime.M['_report_slate_created'],
                failure=runtime.M['_report_slate_failure'])
            try:
                bad=ContinuityProfile(video_codec='vp9')
                for _ in range(5): cache.unsupported(bad,context='T1')
                self.assertEqual(disk.qsize(),1)
                self.assertIn('unsupported or missing video codec',disk.queue[0][1])
                cache.request(profile()); self.wait(lambda:cache.lookup(profile()) is not None)
                self.wait(lambda:disk.qsize()==2)
                self.assertFalse(any('PENDING' in r[1] for r in disk.queue))
                self.assertRegex(disk.queue[1][1], r'Default Match Slate CREATED → .* — \d+\.\ds$')
                self.assertFalse(any('Custom Match' in r[1] for r in disk.queue))
                self.assertEqual(state.log_history,[])
                self.assertEqual(runtime.M['_build_status_dict']()['recent_events'],[])
            finally: cache.shutdown()

    @unittest.skipUnless(os.environ.get('XCSTREAM_REAL_SLATE') == '1', 'Opt-in offline media encoding')
    def test_real_h264_and_4k_hevc_default_and_custom_validation(self):
        root=Path(__file__).resolve().parents[1]
        from xcstream.media_tools import discover_pair
        ffmpeg,ffprobe=discover_pair(root)
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'source.mp4'
            standard=profile(width=640,height=360,audio_codec='aac',channels=2,channel_layout='stereo')
            SyntheticSlateBuilder(ffmpeg,ffprobe,['null'])(standard,source,threading.Event())
            made=[]; failures=[]
            cache=CustomSlateCache(tmp,XCstreamApp(),CustomVideoBuilder(ffmpeg,ffprobe,['null']),
                custom_video=str(source),created=lambda p,c,elapsed:made.append(p),failure=failures.append)
            started=time.monotonic()
            try:
                large=profile(video_codec='hevc',width=3840,height=2160,frame_rate=Fraction(30),
                              pixel_format='yuv420p10le',bit_depth=10,audio_codec='aac',channels=2,channel_layout='stereo')
                cache.request(standard); cache.request(large)
                deadline=time.monotonic()+180
                while len(made)<4 and not failures and time.monotonic()<deadline: time.sleep(.1)
                self.assertEqual(failures,[])
                self.assertEqual(len(made),4)
                for p in (standard,large): self.assertEqual(cache.select(p).kind,'CUSTOM_MATCHED')
                print(f'Offline real H.264/4K HEVC default+custom: {time.monotonic()-started:.3f}s; 4 validated assets')
            finally: cache.shutdown(timeout=5)


if __name__=='__main__':unittest.main()
