"""Codec discovery cannot decide media health or hold the Watchdog."""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_acquisition_recent_events as runtime
from test_v0913_refinements import DETAILS
from native_terminal_columns import fixture

M, G = runtime.M, runtime.G
Engine = M['Engine']


class CodecSupervision(unittest.TestCase):
    def setUp(self):
        runtime.AcquisitionEvents.setUp(self)
        for tuner in self.state.tuners.values():
            tuner.status = 'IDLE'
        t = self.t = self.state.tuners['T1']
        t.status = 'STREAMING'
        t.ever_secured_upstream = True
        t.ffmpeg_proc = SimpleNamespace(poll=lambda: None)
        t.settings = M['SessionSettings'].from_config(
            M['Config'](codec_max_strikes=2, cornered_reprobe=17), 'ts')
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t.buffer_file = Path(tmp.name)/'ring.ts'
        t.buffer_file.write_bytes(b'old Slate')
        t.upstream_profile_sample = bytearray(b'first upstream')
        self.now = 100
        self.work = []
        self.app = Mock()
        self.app.shutdown_event.is_set.return_value = False
        self.app.wait.side_effect = lambda delay: not self.in_worker
        self.app.start_worker.side_effect = lambda name, fn: self.work.append(fn)
        self.in_worker = False
        self.probe = Mock(return_value={})
        self.cache = Mock()
        clock = Mock(wraps=time)
        clock.monotonic.side_effect = lambda: self.now
        p = patch.dict(G, APP=self.app, time=clock, MATCHED_SLATE_CACHE=self.cache,
                       probe_stream_details=self.probe)
        p.start()
        self.addCleanup(p.stop)

    def run_probe(self):
        self.assertEqual(len(self.work), 1)
        self.in_worker = True
        try:
            self.work.pop()()
        finally:
            self.in_worker = False

    def tick(self, *, growth=True):
        if growth:
            self.t.writer_bytes_total += 262144
        Engine.watchdog_loop()
        self.assertFalse(any('Watchdog error' in row[1] for row in self.disk.queue))

    def unidentified(self):
        self.t.secured = self.t.ever_secured_upstream = False
        self.t.status = 'TUNING'
        self.tick()
        self.assertTrue(self.t.secured)
        self.probe.assert_not_called()
        self.run_probe()
        self.assertEqual(self.probe.call_count, 2)
        self.assertEqual(self.t.codec_retry_at, 117)
        self.assertEqual(self.t.status, 'STREAMING')
        self.assertEqual(M['system_health'](), 'GREEN')
        self.cache.request.assert_not_called()

    def test_late_identification_fresh_sample_single_worker_and_single_warning(self):
        self.unidentified()
        self.assertEqual(self.t.upstream_profile_sample, b'')
        self.now = 116
        self.tick()
        self.assertFalse(self.work)
        self.t.upstream_profile_sample.extend(b'second upstream')
        self.now = 117
        self.tick()
        self.tick()
        self.assertEqual(self.probe.call_count, 2)
        self.run_probe()
        self.assertEqual(self.probe.call_count, 3)
        self.assertEqual(self.t.codec_retry_at, 134)
        self.assertEqual(sum('CODEC UNKNOWN' in r[1] for r in self.disk.queue), 1)
        self.t.upstream_profile_sample.extend(b'fresh upstream')
        def identify(path, **kwargs):
            self.assertEqual(path.read_bytes(), b'fresh upstream')
            return DETAILS
        self.probe.side_effect = identify
        self.now = 134
        self.tick()
        self.run_probe()
        self.assertEqual((self.t.last_vcodec, self.t.last_acodec), ('HEVC', 'AC3'))
        self.assertIsNone(self.t.upstream_profile_sample)
        self.assertEqual(self.t.codec_retry_at, 0)
        self.cache.request.assert_called_once()
        self.assertEqual(self.cache.request.call_args.args[0].width, 3840)
        self.now += 120
        self.tick()
        self.assertFalse(self.work)
        self.assertEqual(self.t.session_recoveries, 0)

    def test_dead_air_reaches_existing_restart(self):
        self.unidentified()
        self.t.validator_dead_air = True
        self.t.validator_fault_at = 100
        with patch.object(Engine, '_dispatch_recovery') as restart:
            self.tick(growth=False)
            self.assertEqual(self.t.status, 'STALLED')
            self.now = 144
            self.tick(growth=False)
            restart.assert_not_called()
            self.now = 145
            self.tick(growth=False)
            restart.assert_called_once()
            self.assertEqual(restart.call_args.args[1], 'stall')
            self.assertFalse(self.work)

    def test_missing_commits_without_validator_and_absorbed_retry(self):
        self.unidentified()
        self.t.stall_count = self.t.settings.stall_detect_ticks - 1
        self.tick(growth=False)
        self.assertEqual(self.t.status, 'STALLED')
        self.now = 119
        self.tick()
        self.assertEqual((self.t.status, self.t.session_absorbed), ('STREAMING', 1))
        self.assertEqual(self.state.active_stalls, 0)
        self.tick()
        self.t.upstream_profile_sample.extend(b'resumed')
        self.probe.return_value = {'audio': {'codec_name': 'ac3'}}
        self.run_probe()
        self.assertEqual((self.t.last_vcodec, self.t.last_acodec), ('---', 'AC3'))
        self.assertEqual(self.t.codec_retry_at, 0)
        self.cache.request.assert_not_called()

    def test_replaced_writer_cannot_publish_late_result_or_rearm(self):
        self.unidentified()
        self.now = 117
        self.tick()
        self.t.upstream_profile_sample.extend(b'old upstream')
        def switch(*args, **kwargs):
            self.t.writer_gen += 1
            self.t.upstream_profile_sample = bytearray(b'new upstream')
            return DETAILS
        self.probe.side_effect = switch
        self.run_probe()
        self.assertEqual(self.t.upstream_profile_sample, b'new upstream')
        self.assertEqual(self.t.codec_retry_at, 0)
        self.cache.request.assert_not_called()

    def test_inflight_retry_does_not_block_another_stall_or_session_teardown(self):
        self.unidentified()
        t = self.t
        t.profile_probe_clean = True
        t.buffer_file = t.buffer_file.with_name('T1-g0001.ts')
        t.buffer_file.write_bytes(b'fixture')
        other = self.state.tuners['T2']
        other.status = 'STREAMING'
        other.ever_secured_upstream = other.validator_dead_air = True
        other.validator_fault_at = 117
        other.settings = t.settings
        started, release = threading.Event(), threading.Event()
        def blocked(*args, **kwargs):
            started.set()
            release.wait(3)
            return DETAILS
        self.probe.side_effect = blocked
        app = M['XCstreamApp']()
        self.app.start_worker.side_effect = app.start_worker
        self.now = 117
        with patch.dict(G, BUFFER_DIR=t.buffer_file.parent, _RETIRED_BUFFER_PATHS={}):
            try:
                self.tick()
                self.assertTrue(started.wait(1))
                self.assertEqual(other.status, 'STALLED')
                self.now = 162
                with patch.object(Engine, '_schedule_stall_recycle') as restart:
                    self.tick()
                    restart.assert_called_once_with('T2', 45, 1, 7)
                self.assertEqual(self.app.start_worker.call_count, 2)  # initial + one retry
                t.ffmpeg_proc = None  # isolate reader retirement from process shutdown
                before = time.perf_counter()
                Engine.stop_stream('T1', expected_session_gen=1)
                elapsed = time.perf_counter() - before
                self.assertEqual(t.status, 'IDLE')
                self.assertLess(elapsed, .25)
                self.assertTrue(t.buffer_file.exists() or G['_RETIRED_BUFFER_PATHS'])
            finally:
                release.set()
                self.assertTrue(app.join_workers(2))
        self.assertEqual(t.codec_retry_at, 0)
        self.cache.request.assert_not_called()

    def test_stall_during_first_probe_pauses_without_losing_identification(self):
        def interrupted(*args, **kwargs):
            Engine._publish_ts_stall('T1', self.t)
            return DETAILS
        self.probe.side_effect = interrupted
        M['_start_codec_probe']('T1', self.t, 1, 7, self.t.settings)
        self.run_probe()
        self.assertEqual((self.t.status, self.t.codec_strikes), ('STALLED', 0))
        self.cache.request.assert_not_called()
        self.probe.side_effect = None
        self.probe.return_value = DETAILS
        self.tick()
        self.tick()
        self.run_probe()
        self.assertEqual((self.t.status, self.t.session_absorbed), ('STREAMING', 1))
        self.cache.request.assert_called_once()

    def test_unknown_and_partial_codecs_in_both_displays(self):
        for video, audio in [('---', '---'), ('HEVC', '---'), ('---', 'AC3')]:
            self.t.last_vcodec, self.t.last_acodec = video, audio
            snap = dict(fixture()[0], vcodec=video, acodec=audio)
            self.assertIn(f'{video}/{audio}', M['_terminal_table_lines']([snap], 160)[3])
            with patch.dict(G, get_buffer_dir_mb=lambda: 0, get_public_host=lambda: '127.0.0.1'):
                self.assertIn(f'{video}/{audio}', M['_render_dashboard']())
