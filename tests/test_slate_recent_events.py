"""Confirmed Slate presentation, using real event boundaries without media I/O."""
import ast
from concurrent.futures import ThreadPoolExecutor
import html
from pathlib import Path
import unittest
from unittest.mock import patch

import test_acquisition_recent_events as acquisition_tests

M, G, TREE = acquisition_tests.M, acquisition_tests.G, acquisition_tests.TREE


class SlateEvents(unittest.TestCase):
    terminal_capture = acquisition_tests.AcquisitionEvents.terminal_capture

    def setUp(self):
        acquisition_tests.AcquisitionEvents.setUp(self)
        self.stamp = '07:24:32'

    def messages(self):
        return [r['display_msg'] for r in self.state.log_history]

    def start(self, tid='T1'):
        acquisition_tests.AcquisitionEvents.event(self, 'STARTING', tid,
                                                  self.state.tuners[tid].session_gen,
                                                  self.state.tuners[tid].writer_gen)

    def slate(self, tid='T1', *, secured=True):
        t = self.state.tuners[tid]
        t.writer_gen += 1
        t.backend_mode = 'SLATE'; t.status = 'OUTAGE'; t.secured = secured
        t.slate_provenance = (t.session_gen, t.writer_gen, next(iter(M['SLATE_KINDS'])), None)
        M['_log_slate_activation'](tid, t, t.session_gen, t.writer_gen)

    def production_log(self, marker, tid='T1', kb=6353):
        t = self.state.tuners[tid]
        ns = dict(G, tid=tid, t=t, observed_session_gen=t.session_gen,
                  observed_writer_gen=t.writer_gen, sz=kb * 1024,
                  session=t.session_gen, generation=t.writer_gen,
                  vc='HEVC', ac='AC3')
        node = next(n for n in ast.walk(TREE) if isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Name) and n.func.id == 'log'
                    and n.args and marker in ast.unparse(n.args[0]))
        eval(compile(ast.Expression(node), '<production log>', 'eval'), ns)

    def upstream(self, tid='T1', *, recovered=False):
        t = self.state.tuners[tid]
        if t.backend_mode == 'SLATE': t.writer_gen += 1
        t.backend_mode = 'UPSTREAM'; t.status = 'STREAMING'; t.secured = True
        t.ever_secured_upstream = True
        if recovered:
            t.recovery_pending = True; t.recovery_fault_at = 100
        self.production_log('Upstream secured', tid)
        with patch.object(M['time'], 'monotonic', return_value=1230):
            M['_record_recovery'](t, 'bounded MPEG-TS ring refilled',
                                  expected_session_gen=t.session_gen, expected_writer_gen=t.writer_gen)
        self.production_log('Codec identified:', tid)

    def test_normal_acquisition_unchanged(self):
        self.start(); self.upstream()
        self.assertEqual(len(self.messages()), 1)
        self.assertIn('READY — MPEG-TS · HEVC/AC3 · 6353 KB buffered', self.messages()[0])
        self.assertNotIn(' · Recovered', self.messages()[0])
        self.assertEqual(self.state._slate_events, {})

    def test_initial_slate_only_at_secured_timestamp_then_first_ready_not_recovered(self):
        self.stamp = '07:24:32'; self.start()
        self.slate(secured=False)
        self.assertIn('STARTING', self.messages()[0])
        self.assertEqual(self.disk.qsize(), 1)
        self.stamp = '07:24:57'; t = self.state.tuners['T1']; t.secured = True
        M['_log_slate_activation']('T1', t, t.session_gen, t.writer_gen)
        self.assertEqual(self.messages(), ['T1: BBC One — Doctor Who  OUTAGE — SLATE ACTIVATED'])
        unavailable = dict(self.state.log_history[0])
        self.assertEqual(unavailable['ts'], '07:24:57')
        self.stamp = '07:51:12'; self.upstream(recovered=True)
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(self.state.log_history[0]['_acquisition'], unavailable['_acquisition'])
        self.assertEqual(self.state.log_history[0]['ts'], '07:51:12')
        self.assertIn('READY — MPEG-TS · HEVC/AC3 · 6353 KB buffered', self.messages()[0])
        self.assertTrue(self.messages()[0].endswith(' · Recovered'))
        self.assertNotIn('RECOVERED', ' '.join(self.messages()))
        # Presentation must not change the operational recovery accounting or disk message.
        self.assertEqual(t.session_recoveries, 1)
        self.assertEqual(self.state.total_recoveries, 1)
        self.assertEqual(t.last_recovery_secs, 1130.0)
        self.assertTrue(any('RECOVERED — committed live output resumed after 1130.0s' in r[1]
                            for r in self.disk.queue))
        self.assertEqual(self.disk.qsize(), 5)
        ready = dict(self.state.log_history[0])
        self.production_log('Codec identified:')
        self.assertEqual(self.state.log_history[0], ready)
        self.assertEqual(len(self.messages()), 1)

    def test_initial_failover_keeps_one_ready_and_detailed_disk_recovery(self):
        self.start(); self.slate()
        t = self.state.tuners['T1']
        t.recovery_reason = 'upstream fault'
        with patch.object(t, 'native_route') as route:
            route.backup_name = 'Sanctum'
            self.upstream(recovered=True)
        self.assertEqual(len(self.messages()), 1)
        self.assertTrue(self.messages()[0].endswith(
            'READY — MPEG-TS · HEVC/AC3 · 6353 KB buffered · Recovered (Sanctum Failover)'))
        recovered = [msg for _, msg, _ in self.disk.queue if 'RECOVERED —' in msg]
        self.assertEqual(len(recovered), 1)
        self.assertTrue(recovered[0].endswith(
            'after 1130.0s (upstream fault; bounded MPEG-TS ring refilled — Sanctum Failover)'))

    def test_established_outage_preserves_ready_and_measured_recovery(self):
        self.start(); self.upstream(); ready = dict(self.state.log_history[0])
        self.stamp = '07:32:22'; self.slate()
        self.stamp = '07:51:12'; self.upstream(recovered=True)
        self.assertEqual(self.state.log_history[0], ready)
        self.assertEqual(len(self.messages()), 3)
        self.assertIn('OUTAGE — SLATE ACTIVATED', self.messages()[1])
        self.assertTrue(self.messages()[2].endswith('RECOVERED — 1130.0s; pipeline restored'))

    def test_failed_probes_respawns_and_distinct_outages(self):
        self.start(); self.upstream()
        for _ in range(4): self.slate()
        self.assertEqual(sum('OUTAGE — SLATE ACTIVATED' in s for s in self.messages()), 1)
        self.upstream(recovered=True)
        for _ in range(3): self.slate()
        self.assertEqual(sum('OUTAGE — SLATE ACTIVATED' in s for s in self.messages()), 2)
        self.assertEqual(sum('SLATE ACTIVE →' in r[1] for r in self.disk.queue), 7)

    def test_first_ready_without_pending_recovery_then_later_established_outage(self):
        self.start(); self.slate(); self.upstream()
        self.assertEqual(sum('READY —' in s for s in self.messages()), 1)
        self.assertEqual(sum('RECOVERED' in s for s in self.messages()), 0)
        self.slate(); self.upstream(recovered=True)
        self.assertEqual(sum('OUTAGE — SLATE ACTIVATED' in s for s in self.messages()), 1)
        self.assertEqual(sum('READY —' in s for s in self.messages()), 1)
        self.assertEqual(sum('RECOVERED' in s for s in self.messages()), 1)

    def test_stale_writer_or_unconfirmed_slate_provenance_is_not_published(self):
        self.start(); self.slate(secured=False)
        t = self.state.tuners['T1']; t.secured = True
        M['_log_slate_activation']('T1', t, t.session_gen, t.writer_gen - 1)
        t.slate_provenance = None
        M['_log_slate_activation']('T1', t, t.session_gen, t.writer_gen)
        self.assertEqual(len(self.messages()), 1)
        self.assertIn('STARTING', self.messages()[0])
        self.assertEqual(self.disk.qsize(), 1)

    def test_initial_persistent_failure_after_eviction_does_not_recreate(self):
        self.start(); self.slate()
        for i in range(M['_RECENT_EVENTS_PRESENTATION_CAPACITY']): M['log'](f'Other {i}')
        before = list(self.state.log_history)
        for _ in range(3): self.slate()
        self.assertEqual(self.state.log_history, before)
        self.upstream(recovered=True)
        self.assertEqual(self.state.log_history, before)
        self.assertEqual(len(self.state.log_history), M['_RECENT_EVENTS_PRESENTATION_CAPACITY'])

    def test_initial_acquisition_evicted_before_slate_not_recreated(self):
        self.start()
        for i in range(M['_RECENT_EVENTS_PRESENTATION_CAPACITY']): M['log'](f'Other {i}')
        self.slate()
        self.assertFalse(any('OUTAGE — SLATE ACTIVATED' in s for s in self.messages()))
        self.assertEqual(len(self.state._slate_events), 1)

    def test_failed_initial_return_stale_codec_cannot_finish_later_writer(self):
        self.start(); self.slate()
        t = self.state.tuners['T1']; t.writer_gen += 1
        t.backend_mode = 'UPSTREAM'; t.status = 'STREAMING'; t.secured = True
        self.production_log('Upstream secured')
        old_writer = t.writer_gen
        self.slate()
        M['log']('Old codec detail', hud_silent=True,
                 acquisition=('T1', t.session_gen, old_writer, 'READY', 'T1: Old', 'H264/AAC'))
        self.assertFalse(any('READY —' in s for s in self.messages()))
        self.upstream(recovered=True)
        self.assertEqual(sum('READY —' in s for s in self.messages()), 1)

    def test_concurrent_initial_and_established_tuners(self):
        for tid in self.state.tuners: self.start(tid)
        for tid in ('T2', 'T4'): self.upstream(tid)
        with ThreadPoolExecutor(max_workers=5) as pool:
            list(pool.map(self.slate, self.state.tuners))
        self.assertEqual(sum('OUTAGE — SLATE ACTIVATED' in s for s in self.messages()), 5)
        for tid in self.state.tuners: self.upstream(tid, recovered=True)
        self.assertEqual(sum('RECOVERED' in s for s in self.messages()), 2)
        self.assertEqual(sum('READY —' in s for s in self.messages()), 5)
        self.assertEqual(sum('SLATE ACTIVATED' in s for s in self.messages()), 2)
        self.assertEqual(len(self.state._slate_events), 5)

    def test_reuse_stale_activation_and_stale_recovery(self):
        self.start(); self.slate()
        t = self.state.tuners['T1']; old_writer = t.writer_gen
        t.session_gen = 2; t.writer_gen += 1; t.profile_first_writer_gen = t.writer_gen
        t.backend_mode = 'UPSTREAM'; t.status = 'STREAMING'; t.ever_secured_upstream = False
        self.start()
        M['_log_slate_activation']('T1', t, 1, old_writer)
        M['log']('Old recovery', acquisition=('T1', 1, old_writer, 'RECOVERED', '', None))
        self.upstream()
        self.assertEqual(sum('OUTAGE — SLATE ACTIVATED' in s for s in self.messages()), 1)
        self.assertEqual(sum('READY —' in s for s in self.messages()), 1)
        self.assertFalse(any('Old recovery' in s for s in self.messages()))

    def test_termination_retains_unavailable_without_ready(self):
        self.start(); self.slate()
        t = self.state.tuners['T1']; t.lifecycle = M['StreamState'].IDLE
        t.status = 'DEAD'; t.cleanup_scheduled = True; t.active_recovery_token = 2
        settings = M['SessionSettings'].from_config(G['CFG'], 'ts')
        ticket = M['RecoveryTicket']('T1', t.session_gen, t.writer_gen, 2, settings)
        with patch.dict(G, _retire_buffer_path=lambda *a, **k: None):
            self.assertTrue(M['Engine']._complete_stream_stop(t, ticket, Path('/tmp/unused.ts'), 'T1: BBC One'))
        self.production_log('Codec identified:')
        self.assertIn('OUTAGE — SLATE ACTIVATED', self.messages()[0])
        self.assertIn('STREAM STOPPED', self.messages()[1])
        self.assertEqual(len(self.messages()), 2)

    def test_shared_rendering_and_original_slate_disk_message(self):
        self.start(); self.slate()
        t = self.state.tuners['T1']; label = M['SLATE_KINDS'][t.slate_provenance[2]]
        self.assertEqual(list(self.disk.queue)[-1][0:2],
                         ('INFO', f'T1: BBC One — Doctor Who  SLATE ACTIVE → {label}'))
        self.upstream(recovered=True)
        with patch.dict(G, get_public_host=lambda: '127.0.0.1'):
            web = html.unescape(M['_render_dashboard']()); terminal = self.terminal_capture()
        for message in self.messages():
            self.assertIn(message, web); self.assertIn(message, terminal)
        for rendered in (web, terminal):
            self.assertNotIn('OUTAGE — SLATE ACTIVATED', rendered)
            self.assertIn('READY —', rendered)
        status = M['_build_status_dict']()
        self.assertTrue(all(r['level'] == 'INFO' for r in status['recent_events']))
        self.assertNotIn('_slate_events', str(status))


if __name__ == '__main__': unittest.main()
