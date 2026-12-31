"""Offline ABSORBED bursts: real logging boundaries, shared presentation."""
from concurrent.futures import ThreadPoolExecutor
import html
from pathlib import Path
from unittest.mock import patch
import unittest

import test_acquisition_recent_events as acquisition_tests

M, G = acquisition_tests.M, acquisition_tests.G


class AbsorbedEvents(unittest.TestCase):
    terminal_capture = acquisition_tests.AcquisitionEvents.terminal_capture

    def setUp(self):
        acquisition_tests.AcquisitionEvents.setUp(self)
        self.now = 100.0
        self.programme = {'title': 'Marathon Man', 'start': 1, 'stop': 10000}
        p = patch.dict(G, get_current_program=lambda *a, **k: self.programme)
        p.start(); self.addCleanup(p.stop)
        p = patch.object(M['time'], 'monotonic', side_effect=lambda: self.now)
        p.start(); self.addCleanup(p.stop)
        for t in self.state.tuners.values():
            t.channel_name = 'MGM+ Marquee'
            t.channel_id = t.epg_channel_id = 'movie'

    def absorb(self, duration, tid='T5'):
        t = self.state.tuners[tid]
        t.status = 'STALLED'
        t.stall_since = self.now - duration
        t.stall_writer_gen = t.writer_gen
        with self.state.lock: self.state.active_stalls += 1
        self.assertTrue(M['_record_absorbed_stall'](t, 'test commit', now=self.now))

    def rows(self):
        return [r for r in self.state.log_history if '_absorbed_key' in r]

    def test_first_immediate_then_exact_total_timestamp_and_original_disk(self):
        self.stamp = '23:29:13'; self.absorb(12.3)
        self.assertEqual(self.rows()[0]['display_msg'],
                         'T5: MGM+ Marquee — Marathon Man  ABSORBED — 12.3s; no restart')
        self.now += 23; self.stamp = '23:29:20'; M['log']('Independent warning', 'WARN')
        self.stamp = '23:29:36'; self.absorb(9.2)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]['ts'], '23:29:36')
        self.assertEqual(self.rows()[0]['display_msg'],
                         'T5: MGM+ Marquee — Marathon Man  ABSORBED ×2 — 21.5s total; no restart')
        self.assertEqual(self.state.log_history[-1], self.rows()[0])
        disk = [row for row in self.disk.queue if row[0] == 'INFO']
        self.assertEqual([row[1] for row in disk], [
            f'T5: MGM+ Marquee — Marathon Man  ABSORBED — committed live output resumed '
            f'after {seconds}s (test commit; downstream pipe remained open; FFmpeg continued)'
            for seconds in ('12.3', '9.2')])
        self.assertTrue(all(len(row[2]) == 19 for row in disk))
        self.assertEqual(self.state.total_absorbed, 2)
        self.assertEqual(self.state.tuners['T5'].session_absorbed, 2)
        self.assertEqual(self.state.active_stalls, 0)

    def test_quiet_window_and_current_burst_timestamp(self):
        self.absorb(1); self.now += 60; self.absorb(2)
        self.now += 60.001; self.absorb(3)
        self.now += 1; self.absorb(4)
        self.assertEqual([r['_absorbed_count'] for r in self.rows()], [2, 2])
        self.assertEqual([r['_absorbed_seconds'] for r in self.rows()], [3, 7])

    def test_programme_channel_generation_and_writer_boundaries(self):
        self.absorb(1)
        self.programme = dict(self.programme, title='Next programme'); self.absorb(2)
        self.programme = dict(self.programme, title='Marathon Man'); self.absorb(3)
        self.programme = dict(self.programme, start=2); self.absorb(4)
        t = self.state.tuners['T5']; t.channel_id = 'another'; self.absorb(5)
        t.session_gen += 1; self.absorb(6)
        t.writer_gen += 1; self.absorb(7)
        self.assertEqual(len(self.rows()), 7)
        self.assertTrue(all(r['_absorbed_count'] == 1 for r in self.rows()))

    def test_concurrent_tuners_keep_independent_counts(self):
        def burst(tid):
            for duration in (1, 2, 3): self.absorb(duration, tid)
        with ThreadPoolExecutor(max_workers=5) as pool:
            list(pool.map(burst, self.state.tuners))
        self.assertEqual(len(self.rows()), 5)
        self.assertTrue(all(r['_absorbed_count'] == 3 and r['_absorbed_seconds'] == 6
                            for r in self.rows()))
        self.assertEqual(self.disk.qsize(), 15)
        self.assertEqual(self.state.total_absorbed, 15)

    def test_missing_guide_and_rejected_duplicate_keep_existing_behavior(self):
        self.programme = {}
        self.absorb(1); self.absorb(2)
        self.assertEqual(self.rows()[0]['display_msg'],
                         'T5: MGM+ Marquee  ABSORBED ×2 — 3.0s total; no restart')
        before = list(self.state.log_history)
        self.assertFalse(M['_record_absorbed_stall'](self.state.tuners['T5'], 'duplicate', now=self.now))
        self.assertEqual(self.state.log_history, before)
        self.assertEqual(self.disk.qsize(), 2)
        self.assertEqual(self.state.total_absorbed, 2)

    def test_recovery_closes_only_affected_session(self):
        self.absorb(1); self.absorb(1, 'T4')
        t = self.state.tuners['T5']; t.recovery_pending = True; t.recovery_fault_at = self.now - 3
        self.assertTrue(M['_record_recovery'](t, 'test restart'))
        self.absorb(2); self.absorb(2, 'T4')
        self.assertEqual([r['_absorbed_count'] for r in self.rows()], [1, 1, 2])
        self.assertEqual(sum('RECOVERED —' in r['display_msg'] for r in self.state.log_history), 1)

    def test_confirmed_slate_activation_closes_burst_with_independent_event(self):
        self.absorb(1)
        t = self.state.tuners['T5']; t.backend_mode = 'SLATE'; t.status = 'OUTAGE'
        t.ever_secured_upstream = True
        t.slate_provenance = (t.session_gen, t.writer_gen, next(iter(M['SLATE_KINDS'])), None)
        M['_log_slate_activation']('T5', t, t.session_gen, t.writer_gen)
        self.assertEqual(len(self.state.log_history), 2)
        self.assertIn('OUTAGE — SLATE ACTIVATED', self.state.log_history[-1]['display_msg'])
        self.assertTrue(self.rows()[0]['_absorbed_closed'])
        self.assertIn('SLATE ACTIVE', list(self.disk.queue)[-1][1])
        t.backend_mode = 'UPSTREAM'; self.absorb(2)
        self.assertEqual([r['_absorbed_count'] for r in self.rows()], [1, 1])

    def test_actual_stop_closes_burst_and_remains_independent(self):
        self.absorb(1)
        t = self.state.tuners['T5']; t.lifecycle = M['StreamState'].IDLE
        t.status = 'DEAD'; t.cleanup_scheduled = True; t.active_recovery_token = 2
        settings = M['SessionSettings'].from_config(G['CFG'], 'ts')
        ticket = M['RecoveryTicket']('T5', t.session_gen, t.writer_gen, 2, settings)
        with patch.dict(G, _retire_buffer_path=lambda *a, **k: None):
            self.assertTrue(M['Engine']._complete_stream_stop(t, ticket, Path('/tmp/unused.ts'), 'T5: Movie'))
        self.assertTrue(self.rows()[0]['_absorbed_closed'])
        self.assertIn('STREAM STOPPED', self.state.log_history[-1]['display_msg'])
        self.assertIn('Stream stopped', list(self.disk.queue)[-1][1])

    def test_stale_boundary_cannot_close_replacement_session_burst(self):
        self.absorb(1)
        self.state.tuners['T5'].session_gen = 2; self.absorb(2)
        M['log']('Old session stopped', absorbed_end=('T5', 1))
        self.absorb(3)
        self.assertEqual([r['_absorbed_count'] for r in self.rows()], [1, 2])

    def test_eviction_starts_fresh_without_resurrecting_old_totals(self):
        self.absorb(1); self.absorb(2)
        for i in range(M['_RECENT_EVENTS_PRESENTATION_CAPACITY']): M['log'](f'Other {i}')
        self.assertEqual(self.rows(), [])
        self.absorb(3)
        self.assertEqual(self.rows()[0]['_absorbed_count'], 1)
        self.assertEqual(self.rows()[0]['_absorbed_seconds'], 3)
        self.assertEqual(len(self.state.log_history), M['_RECENT_EVENTS_PRESENTATION_CAPACITY'])

    def test_midnight_shared_terminal_and_web_output(self):
        self.stamp = '23:59:59'; self.absorb(1)
        self.day = '2026-11-30'; self.stamp = '00:00:00'; M['log']('Other event')
        self.now += 2; self.stamp = '00:00:01'; self.absorb(2)
        with patch.dict(G, get_public_host=lambda: '127.0.0.1'):
            web = html.unescape(M['_render_dashboard']())
            terminal = self.terminal_capture()
        message = self.rows()[0]['display_msg']
        for output in (terminal, web):
            self.assertIn(message, output)
            self.assertLess(output.index('Other event'), output.index(message))
        status = M['_build_status_dict']()
        self.assertEqual(status['recent_events'][0]['ts'], '00:00:01')
        self.assertNotIn('_absorbed', str(status['recent_events']))
        self.assertEqual(status['recent_events'][0]['level'], 'INFO')


if __name__ == '__main__': unittest.main()
