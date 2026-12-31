"""Disk-only selection evidence and missing-lineup admission boundaries."""
from dataclasses import asdict
from pathlib import Path
import queue
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_custom_slate_v2 as operators
import test_kms_direct as direct
from test_matched_slate import profile
from xcstream.custom_slate import CustomProfile, CustomSlateCache, source_signature
from xcstream.matched_slate import MatchedSlateCache, SlateBuildError, SlateSelection
from xcstream.runtime import XCstreamApp


class DiskDiagnosticsTests(unittest.TestCase):
    setUpClass = classmethod(operators.OperatorTests.setUpClass.__func__)
    setUp = operators.OperatorTests.setUp

    def test_pipeline_uses_selected_type_and_actual_codecs_without_reuse_chatter(self):
        engine=self.m['Engine']
        asset=self.root/'validated.mp4'; asset.write_bytes(b'fixture')
        proc=SimpleNamespace(stdout=None,stderr=None,poll=lambda:None)
        self.t.settings=self.m['SessionSettings'].from_config(self.cfg,'ts')
        with patch.object(engine,'_mux_output_args',return_value=['-f','mpegts','pipe:1']), \
             patch.object(engine,'_segment_alignment_args',return_value=[]), \
             patch('threading.Thread'), \
             patch.dict(self.g,SLATE_ASSET_PATH=asset,SLATE_HEVC_ASSET_PATH=asset,
                        _spawn_ffmpeg_process=Mock(return_value=proc)):
            for video in ('h264','hevc'):
                for audio in ('aac','ac3','eac3'):
                    for kind,label in (('CUSTOM_MATCHED','Custom Match Slate'),
                                       ('ORIGINAL_MATCHED','Default Match Slate'),('FIXED_DEFAULT','Default Slate')):
                        self.t.matched_slate_profile=profile(video_codec=video,audio_codec=audio)
                        self.t.ts_timeline=self.m['PublicationTimeline']()
                        self.t.ts_timeline.source_codec=video
                        selected=None if kind=='FIXED_DEFAULT' else SlateSelection(asset,kind)
                        with patch.dict(self.g,MATCHED_SLATE_CACHE=SimpleNamespace(select=lambda _:selected)):
                            self.assertTrue(engine._spawn_backend_owned('T1',mode='SLATE',
                                expected_session_gen=self.t.session_gen,expected_writer_gen=self.t.writer_gen))
                        actual_audio='aac' if kind=='FIXED_DEFAULT' else audio
                        lines=[entry[1] for entry in list(self.disk.queue)]
                        pipeline=[line for line in lines if 'Pipeline →' in line]
                        self.assertEqual(pipeline,[f'T1: Owned  Pipeline → LOCAL input | cached {video.upper()}/{actual_audio.upper()} {label} | audio {actual_audio.upper()} (silent) | bounded MPEG-TS ring'])
                        self.assertFalse(any('CREATED' in line or 'REUSED' in line for line in lines))
                        self.assertFalse(any('Matched Slate →' in line for line in lines))
                        self.assertEqual(self.state.log_history,[])
                        while not self.disk.empty(): self.disk.get_nowait()
                        self.t.ffmpeg_proc=None

    def test_creation_type_exact_profile_disk_only_and_no_probe(self):
        source = self.root/'custom.mov'; source.write_bytes(b'fixture')
        path, signature = source_signature(source)
        custom = CustomProfile(**asdict(profile()), source_path=path, source_version=signature)
        with patch.object(MatchedSlateCache, '_signature', side_effect=AssertionError('extra stat')):
            for p, label in ((profile(), 'Default Match Slate'), (custom, 'Custom Match Slate')):
                self.m['_report_slate_created'](p, 'T1: Owned', 1.04)
                self.assertEqual(self.disk.get_nowait()[1], f'T1: Owned  {label} CREATED → {p.description} — 1.0s')
        self.assertEqual(self.state.log_history, [])
        self.assertEqual(self.m['_build_status_dict']()['recent_events'], [])

    def test_selection_enabled_disabled_hit_miss_and_source_version_change(self):
        source = self.root/'custom.mov'; source.write_bytes(b'fixture')
        for enabled in (False, True):
            with tempfile.TemporaryDirectory() as root:
                cache = CustomSlateCache(root, self.app, Mock(), custom_video=str(source) if enabled else '')
                try:
                    p = profile()
                    self.assertIsNone(cache.select(p))  # Missing cache is not a failed encode.
                    asset = Path(root)/'default.mp4'; asset.write_bytes(b'validated')
                    cache._assets[p.key] = (asset, cache._signature(asset))
                    selected = cache.select(p)
                    reason = ('Custom Match Slate unavailable: no valid Custom Match Slate asset for this profile'
                              if enabled else '')
                    self.assertEqual(selected, SlateSelection(asset, 'ORIGINAL_MATCHED', reason))
                    if enabled:
                        cp = cache.custom_profile(p)
                        custom_asset = Path(root)/'custom.mp4'; custom_asset.write_bytes(b'validated')
                        cache._assets[cp.key] = (custom_asset, cache._signature(custom_asset))
                        self.assertEqual(cache.select(p), SlateSelection(custom_asset, 'CUSTOM_MATCHED'))
                        source.write_bytes(b'new source version')
                        self.assertEqual(cache.select(p), selected)
                        source.unlink()
                        self.assertEqual(cache.select(p), selected)
                    self.assertTrue(self.disk.empty())
                finally:
                    cache.shutdown()

    def test_missing_source_unavailable_once_disabled_silent_generation_failure_distinct(self):
        for enabled in (False, True):
            with tempfile.TemporaryDirectory() as root:
                cache = CustomSlateCache(root, self.app, Mock(), custom_video=str(self.root/'missing') if enabled else '',
                                         failure=self.m['_report_slate_failure'])
                try:
                    # Suppress work only; retain the real missing-source observation/dispatch.
                    with patch.object(MatchedSlateCache, 'request'):
                        for _ in range(3): cache.request(profile(), context='T1: Owned')
                    self.assertEqual(self.disk.qsize(), int(enabled))
                    if enabled:
                        line = self.disk.get()[1]
                        self.assertIn('Custom Match Slate UNAVAILABLE →', line)
                        self.assertIn('source validation: source unavailable', line)
                        self.assertNotIn('FAILED', line)
                    cache._report_failure(profile(), 'T1: Owned', 'media generation',
                                          SlateBuildError('media tool exited with code 1'))
                    line = self.disk.get()[1]
                    self.assertIn('Default Match Slate FAILED →', line)
                    self.assertNotIn('ready', line)
                finally:
                    cache.shutdown()
        self.assertEqual(self.state.log_history, [])

    def test_cache_hit_never_repeats_created(self):
        def build(p, out, stop): out.write_bytes(b'validated')
        cache = MatchedSlateCache(self.root, self.app, build, created=self.m['_report_slate_created'])
        try:
            cache.request(profile(), context='T1: Owned')
            deadline = time.monotonic()+3
            while self.disk.empty() and time.monotonic()<deadline: time.sleep(.005)
            self.assertEqual(self.disk.qsize(), 1)
            for _ in range(10): cache.request(profile(), context='T2: Another')
            self.assertEqual(self.disk.qsize(), 1)
            self.assertIn('Default Match Slate CREATED →', self.disk.get()[1])
        finally:
            cache.shutdown()

    def test_each_created_duration_counts_only_its_own_build(self):
        source = self.root/'custom.mov'
        source.write_bytes(b'fixture')
        clock = Mock()
        clock.monotonic.side_effect = [100.0, 101.01, 200.0, 202.99]
        p = profile(audio_codec='aac', sample_rate=44100, channels=2, channel_layout='stereo')
        with patch('xcstream.matched_slate.time', clock):
            cache = CustomSlateCache(self.root, self.app, lambda p, out, stop: out.write_bytes(b'ok'),
                custom_video=str(source), created=self.m['_report_slate_created'])
            try:
                cache.request(p, context='T1: Owned')
                lines = [self.disk.get(timeout=2)[1] for _ in range(2)]
                self.assertEqual(lines, [
                    f'T1: Owned  Default Match Slate CREATED → {p.description} — 1.0s',
                    f'T1: Owned  Custom Match Slate CREATED → {p.description} — 3.0s'])
                cache.request(p, context='T2: Reused')
                self.assertTrue(self.disk.empty())
                self.assertEqual(clock.monotonic.call_count, 4)
                self.assertFalse(self.state.log_history)
            finally:
                cache.shutdown()

    def test_activation_reason_frozen_to_tuner_session_generation_not_current_config(self):
        other = self.m['TunerSession']('T2', self.root/'T2.ts')
        other.status='OUTAGE'; other.backend_mode='SLATE'; other.secured=True
        other.session_gen=5; other.writer_gen=10; other.channel_name='Other'
        reason='Custom Match Slate unavailable: no valid Custom Match Slate asset for this profile'
        self.t.slate_provenance=(4,9,'ORIGINAL_MATCHED',reason)
        other.slate_provenance=(5,10,'ORIGINAL_MATCHED','')
        barrier=threading.Barrier(2)
        def activate(tid,t,s,w):
            barrier.wait(timeout=2)
            self.m['_log_slate_activation'](tid,t,s,w)
        with patch.dict(self.g, MATCHED_SLATE_CACHE=Mock(select=Mock(side_effect=AssertionError('late selection')))):
            workers=[threading.Thread(target=activate,args=args) for args in
                     (('T2',other,5,10),('T1',self.t,4,9))]
            for worker in workers: worker.start()
            for worker in workers:
                worker.join(3); self.assertFalse(worker.is_alive())
        self.assertEqual({self.disk.get_nowait()[1] for _ in range(2)}, {
            'T2: Other  SLATE ACTIVE → Default Match Slate',
            f'T1: Owned  SLATE ACTIVE → Default Match Slate — {reason}'})
        self.t.writer_gen=11
        self.m['_log_slate_activation']('T1',self.t,4,11)
        self.assertTrue(self.disk.empty())
        self.assertEqual(self.state.log_history, [])


class WatchAdmissionTests(unittest.TestCase):
    setUpClass = classmethod(direct.DirectAdmissionTests.setUpClass.__func__)
    setUp = direct.DirectAdmissionTests.setUp
    request = direct.DirectAdmissionTests.request
    release_all = direct.DirectAdmissionTests.release_all

    def test_missing_get_and_head_reject_without_admission_storage_or_slate(self):
        for method in ('GET', 'HEAD'):
            with patch.object(self.engine, 'start_stream') as start, \
                 patch.dict(self.g, PROXY_SEMAPHORE=Mock()) as _:
                h = self.request(path='/watch/missing', method=method)
                self.assertIn(b' 404 ', h.capture)
                start.assert_not_called()
                self.g['PROXY_SEMAPHORE'].acquire.assert_not_called()
            warnings = [c for c in self.log.call_args_list if len(c.args)>1 and c.args[1]=='WARN']
            self.assertEqual(len(warnings), 1)
            self.assertIn('CHANNEL NOT FOUND', warnings[0].args[0])
            self.assertNotIn('Spawning', warnings[0].args[0])
            self.log.reset_mock()
            self.assertTrue(all(t.status=='IDLE' and t.session_gen==0 for t in self.state.tuners.values()))
            self.assertEqual(self.state.sessions_total,0)
        self.spawn.assert_not_called(); self.stop.assert_not_called()
        self.engine._prepare_session_storage.assert_not_called()

    def test_head_valid_no_allocation_and_readded_get_admits_normally(self):
        h=self.request(path='/watch/watch',method='HEAD')
        self.assertIn(b' 200 ',h.capture); self.spawn.assert_not_called()
        saved=self.lineup.pop('watch')
        self.assertIn(b' 404 ',self.request(path='/watch/watch').capture)
        self.lineup['watch']=saved
        self.assertIn(b' 200 ',self.request(path='/watch/watch').capture)
        self.assertEqual(self.state.sessions_total,1)
        self.assertEqual(self.state.tuners['T1'].upstream_url,saved['url'])
        self.assertEqual(self.spawn.call_args.kwargs['mode'],'UPSTREAM')

    def test_reload_between_reservation_and_start_uses_admitted_source_snapshot(self):
        original=dict(self.lineup['watch']); real_start=self.engine.start_stream
        def reloaded(*args,**kwargs):
            self.lineup.clear()
            return real_start(*args,**kwargs)
        with patch.object(self.engine,'start_stream',side_effect=reloaded):
            self.assertIn(b' 200 ',self.request(path='/watch/watch').capture)
        t=self.state.tuners['T1']
        self.assertEqual((t.upstream_url,t.channel_name,t.epg_channel_id),
                         (original['url'],original['name'],original['tvg_id']))
        self.assertIsNone(t.direct_source)

    def test_active_removed_source_untouched_missing_new_request_does_not_take_other_slot(self):
        self.request(path='/watch/watch')
        t=self.state.tuners['T1']
        original=(t.session_gen,t.writer_gen,t.status,t.upstream_url,t.channel_name,t.epg_channel_id)
        self.lineup.clear(); self.spawn.reset_mock(); self.stop.reset_mock()
        self.assertIn(b' 404 ',self.request(path='/watch/watch').capture)
        self.assertEqual(original,(t.session_gen,t.writer_gen,t.status,t.upstream_url,t.channel_name,t.epg_channel_id))
        self.assertTrue(all(t.status=='IDLE' for key,t in self.state.tuners.items() if key!='T1'))
        self.spawn.assert_not_called(); self.stop.assert_not_called()

    def test_direct_without_lineup_unchanged(self):
        self.lineup.clear()
        self.assertIn(b' 200 ',self.request().capture)
        self.assertIsNotNone(self.state.tuners['T1'].direct_source)
        self.assertEqual(self.state.sessions_total,1)

    def test_engine_missing_id_guard_precedes_session_and_storage(self):
        with self.assertRaisesRegex(LookupError,'CHANNEL NOT FOUND'):
            self.engine.start_stream('T1','missing','127.0.0.1')
        self.assertEqual(self.state.tuners['T1'].session_gen,0)
        self.engine._prepare_session_storage.assert_not_called()
        self.spawn.assert_not_called()

    def test_missing_warning_visibility_once_in_real_recent_events(self):
        # Keep the existing exceptional WARN visibility; add no second UI event.
        with patch.dict(self.g,log=self.m['log'], LOG_QUEUE=queue.Queue()):
            self.request(path='/watch/missing')
            self.assertEqual(len(self.state.log_history),1)
            events=self.m['_build_status_dict']()['recent_events']
            self.assertEqual(len(events),1)
            self.assertIn('CHANNEL NOT FOUND',str(events))
            self.assertNotIn('Spawning',str(events))
