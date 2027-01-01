"""Offline acquisition presentation checks against the current entrypoint."""
import ast
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from dataclasses import replace
import html
import inspect
import io
from pathlib import Path
import queue
import runpy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'xcstream_main.py'
M = runpy.run_path(str(SOURCE))
G = M['log'].__globals__
TREE = ast.parse(SOURCE.read_text())


class AcquisitionEvents(unittest.TestCase):
    def setUp(self):
        self.state = M['EmulatorState'](Path('/tmp'), 5)
        self.disk = queue.Queue()
        self.stamp = '21:34:01'
        self.day = '2026-11-29'
        p = patch.dict(G, _state=self.state, LOG_QUEUE=self.disk,
                       get_current_program=lambda *a, **k: {'title': 'Doctor Who'})
        p.start(); self.addCleanup(p.stop)
        p = patch.object(M['time'], 'time', side_effect=lambda:
                         datetime.fromisoformat(f'{self.day}T{self.stamp}').timestamp())
        p.start(); self.addCleanup(p.stop)
        for t in self.state.tuners.values():
            t.session_gen = 1
            t.writer_gen = t.profile_first_writer_gen = 7
            t.lifecycle = M['StreamState'].RUNNING
            t.status = 'STREAMING'
            t.secured = True
            t.channel_name = 'BBC One'

    def event(self, stage, tid='T1', session=1, writer=7, detail=None):
        detail = detail if detail is not None else {
            'STARTING': 'MPEG-TS', 'BUFFERED': 6221, 'READY': 'HEVC/AAC'}[stage]
        M['log']('disk ' + stage, 'INFO',
                 display_msg=f'{tid}: BBC One — Doctor Who  STARTING — MPEG-TS',
                 acquisition=(tid, session, writer, stage,
                              f'{tid}: BBC One — Doctor Who', detail))

    def test_single_timestamp_reorders_details_finalization_and_disk(self):
        self.event('STARTING')
        M['log']('Independent warning', 'WARN')
        self.stamp = '21:34:02'; self.event('BUFFERED')
        self.assertEqual(self.state.log_history[-1]['display_msg'],
                         'T1: BBC One — Doctor Who  BUFFERED — 6221 KB')
        self.stamp = '21:34:03'; self.event('READY')
        final = self.state.log_history[-1].copy()
        self.assertEqual(final['ts'], '21:34:03')
        self.assertEqual(final['level'], 'INFO')
        self.assertEqual(final['display_msg'],
                         'T1: BBC One — Doctor Who  READY — MPEG-TS · HEVC/AAC · 6221 KB buffered')
        self.assertEqual(self.state.log_history[0]['msg'], 'Independent warning')
        self.event('BUFFERED', detail=99); self.event('READY', detail='H264/MP3')
        self.assertEqual(self.state.log_history[-1], final)
        self.assertEqual([r[:2] for r in self.disk.queue], [
            ('INFO', 'disk STARTING'), ('WARN', 'Independent warning'),
            ('INFO', 'disk BUFFERED'), ('INFO', 'disk READY'),
            ('INFO', 'disk BUFFERED'), ('INFO', 'disk READY')])
        self.assertTrue(all(len(r[2]) == 19 for r in self.disk.queue))

    def test_concurrent_same_channel_independent_tuners(self):
        def acquire(tid):
            for stage in ('STARTING', 'BUFFERED', 'READY'): self.event(stage, tid)
        with ThreadPoolExecutor(max_workers=5) as pool:
            list(pool.map(acquire, self.state.tuners))
        self.assertEqual(len(self.state.log_history), 5)
        self.assertEqual({r['_acquisition'] for r in self.state.log_history},
                         {(tid, 1) for tid in self.state.tuners})
        self.assertTrue(all(r['_stage'] == 'READY' for r in self.state.log_history))
        self.assertEqual(self.disk.qsize(), 15)
        keys = [(r['_event_time'], r['_event_order']) for r in self.state.log_history]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(len({key[1] for key in keys}), 5)

    def test_tuner_reuse_and_delayed_old_codec_result(self):
        self.event('STARTING'); self.event('BUFFERED')
        t = self.state.tuners['T1']; t.session_gen = 2; t.writer_gen = t.profile_first_writer_gen = 8
        self.event('STARTING', session=2, writer=8)
        self.event('READY')
        self.assertNotIn('READY', self.state.log_history[0]['display_msg'])
        self.assertEqual(self.state.log_history[1]['_stage'], 'STARTING')
        self.event('BUFFERED', session=2, writer=8); self.event('READY', session=2, writer=8)
        self.assertEqual(self.state.log_history[1]['_stage'], 'READY')

    def test_failed_interrupted_cancelled_acquisitions_never_ready(self):
        for field, value in (('status', 'IDLE'), ('status', 'DEAD'), ('status', 'OUTAGE'),
                             ('lifecycle', M['StreamState'].TERMINATING),
                             ('cleanup_scheduled', True), ('backend_mode', 'SLATE'),
                             ('secured', False),
                             ('recovery_pending', True), ('session_absorbed', 1),
                             ('session_recoveries', 1), ('writer_gen', 8),
                             ('continuity_bridge_attempted_writer_gen', 7)):
            with self.subTest(field=field, value=value):
                self.state.log_history.clear()
                self.event('STARTING'); self.event('BUFFERED')
                t = self.state.tuners['T1']; old = getattr(t, field)
                setattr(t, field, value)
                self.event('READY')
                setattr(t, field, old)
                self.event('READY')
                self.assertEqual(len(self.state.log_history), 1)
                self.assertNotIn('READY', self.state.log_history[0]['display_msg'])

    def test_delayed_codec_and_out_of_order_updates(self):
        self.event('STARTING'); self.event('READY')
        self.assertEqual(self.state.log_history[0]['_stage'], 'STARTING')
        self.event('BUFFERED')
        for i in range(12): M['log'](f'Unrelated {i}')
        self.stamp = '21:36:30'; self.event('READY')
        self.assertEqual(self.state.log_history[-1]['_stage'], 'READY')
        self.assertEqual(self.state.log_history[-1]['ts'], '21:36:30')
        self.assertEqual(len(self.state.log_history), 13)

    def test_other_events_remain_independent_with_original_severity(self):
        self.event('STARTING'); self.event('BUFFERED')
        messages = [('STALLED', 'WARN'), ('ABSORBED', 'INFO'), ('RECOVERED', 'INFO'),
                    ('Slate activated', 'WARN'), ('Stream terminated', 'INFO'),
                    ('Admission denied', 'WARN')]
        for msg, level in messages: M['log'](msg, level)
        self.event('READY')
        self.assertEqual([(r['msg'], r['level']) for r in self.state.log_history[:-1]], messages)

    def test_midnight_uses_full_date_for_updates_and_ordinary_events(self):
        self.stamp = '23:59:58'; self.event('STARTING')
        self.stamp = '23:59:59'; M['log']('Before midnight')
        self.day = '2026-11-30'; self.stamp = '00:00:00'; self.event('BUFFERED')
        self.stamp = '00:00:01'; M['log']('After midnight')
        self.stamp = '00:00:02'; self.event('READY')
        self.assertEqual([r['ts'] for r in self.state.log_history],
                         ['23:59:59', '00:00:01', '00:00:02'])
        self.assertEqual([datetime.fromtimestamp(r['_event_time']).day
                          for r in self.state.log_history], [29, 30, 30])

    def test_exact_ties_use_latest_update_order_deterministically(self):
        self.event('STARTING'); M['log']('First ordinary')
        self.event('BUFFERED'); M['log']('Second ordinary'); self.event('READY')
        expected = ['First ordinary', 'Second ordinary', 'disk READY']
        for _ in range(3):
            self.assertEqual([r['msg'] for r in self.state.log_history], expected)
            self.assertEqual([r['msg'] for r in reversed(M['_build_status_dict']()['recent_events'])],
                             [r['display_msg'] for r in self.state.log_history])

    def test_all_event_types_sorted_before_eviction_not_only_acquisitions(self):
        with patch.dict(G, _RECENT_EVENTS_PRESENTATION_CAPACITY=3):
            for stamp, message in [('21:34:04', 'Latest'), ('21:34:02', 'Earlier'),
                                   ('21:34:03', 'Middle'), ('21:34:01', 'Old arrival')]:
                self.stamp = stamp; M['log'](message)
        self.assertEqual([r['msg'] for r in self.state.log_history], ['Earlier', 'Middle', 'Latest'])
        # Presentation sorting must not reorder or suppress individual disk calls.
        self.assertEqual([r[1] for r in self.disk.queue],
                         ['Latest', 'Earlier', 'Middle', 'Old arrival'])

    def test_updated_acquisition_retained_by_new_timestamp_then_evicted_normally(self):
        with patch.dict(G, _RECENT_EVENTS_PRESENTATION_CAPACITY=3):
            self.event('STARTING'); M['log']('Old warning'); M['log']('Another warning')
            self.stamp = '21:34:02'; self.event('BUFFERED')
            self.stamp = '21:34:03'; M['log']('New warning')
            self.assertEqual([r['msg'] for r in self.state.log_history],
                             ['Another warning', 'disk BUFFERED', 'New warning'])
            for i in range(3): M['log'](f'New {i}')
            before = list(self.state.log_history)
            self.stamp = '21:34:04'; self.event('READY')
            self.assertEqual(self.state.log_history, before)

    def test_sort_before_visible_limits_in_both_renderers(self):
        self.stamp = '22:42:40'; M['log']('T3 READY')
        self.stamp = '22:42:41'; self.event('STARTING', tid='T4')
        self.stamp = '22:42:42'; self.event('BUFFERED', tid='T4')
        self.stamp = '22:43:06'; M['log']('T3 STREAM STOPPED')
        self.stamp = '22:43:16'; self.event('READY', tid='T4')
        cfg = replace(G['CFG'], hud_recent_events_rows=2, web_recent_events_rows=2)
        with patch.dict(G, CFG=cfg, get_public_host=lambda: '127.0.0.1'):
            status = M['_build_status_dict']()
            web = html.unescape(M['_render_dashboard']())
            terminal = self.terminal_capture()
        self.assertEqual([r['ts'] for r in reversed(status['recent_events'])],
                         ['22:43:06', '22:43:16'])
        for rendered in (web, terminal):
            self.assertNotIn('T3 READY', rendered)
            self.assertLess(rendered.index('T3 STREAM STOPPED'),
                            rendered.index('T4: BBC One — Doctor Who  READY'))
        self.assertNotIn('_event_time', str(status))
        self.assertNotIn('_event_order', str(status))

    def test_eviction_does_not_recreate_and_quiet_retry_unchanged(self):
        self.event('STARTING')
        for i in range(M['_RECENT_EVENTS_PRESENTATION_CAPACITY']): M['log'](f'Other {i}')
        before = list(self.state.log_history)
        self.event('BUFFERED'); self.event('READY')
        self.assertEqual(self.state.log_history, before)
        with patch.object(M['time'], 'monotonic', side_effect=[0, 60, 121]):
            for _ in range(3): M['log']('Sport refused: all 5 tuners are in use (player 192.0.2.1)', 'WARN', recent_key=('c', 'p'))
        rows = [r for r in self.state.log_history if '_retry_key' in r]
        self.assertEqual([r['_attempts'] for r in rows], [2, 1])

    def test_actual_production_log_calls_keep_original_disk_messages(self):
        ns = dict(G, tuner_id='T1', tid='T1', t=self.state.tuners['T1'],
                  selected_format='ts', session_generation=1, admission_writer_gen=6,
                  observed_session_gen=1, observed_writer_gen=7, sz=6221 * 1024,
                  session=1, generation=7,
                  vc='HEVC', ac='AAC')
        for marker in ('Resolved output →', 'Upstream secured', 'Codec identified:'):
            calls = [n for n in ast.walk(TREE) if isinstance(n, ast.Call)
                     and isinstance(n.func, ast.Name) and n.func.id == 'log'
                     and n.args and marker in ast.unparse(n.args[0])]
            self.assertEqual(len(calls), 1)
            exec(compile(ast.Expression(calls[0]), str(SOURCE), 'eval'), ns)
        self.assertEqual([r[1] for r in self.disk.queue], [
            'T1: BBC One — Doctor Who  Resolved output → MPEG-TS',
            'T1: BBC One — Doctor Who  Upstream secured (6221 KB buffered) — serving payload',
            'T1: BBC One — Doctor Who  Codec identified: V=HEVC, A=AAC'])
        self.assertEqual(len(self.state.log_history), 1)
        self.assertEqual(self.state.log_history[0]['_stage'], 'READY')

    def test_async_codec_probe_captures_session_not_reused_loop_variable(self):
        self.event('STARTING'); self.event('BUFFERED')
        app = Mock()
        app.wait.return_value = False
        t = self.state.tuners['T1']
        with patch.dict(G, APP=app, _probe_acquisition_details=Mock()) as g:
            M['_start_codec_probe']('T1', t, 1, 7, M['Config']())
            t.session_gen = 2
            self.event('STARTING', session=2)
            app.start_worker.call_args.args[1]()
            g['_probe_acquisition_details'].assert_not_called()
        self.assertEqual(self.state.log_history[-1]['_stage'], 'STARTING')
        self.assertNotIn('READY', self.state.log_history[0]['display_msg'])

    def test_actual_terminal_and_web_render_same_entry_and_limits(self):
        self.event('STARTING'); self.event('BUFFERED'); self.event('READY')
        M['log']('Other warning', 'WARN')
        status = M['_build_status_dict']()
        self.assertEqual(status['recent_events'][1]['msg'], self.state.log_history[0]['display_msg'])
        self.assertNotIn('_acquisition', str(status))
        with patch.dict(G, get_public_host=lambda: '127.0.0.1'):
            web = html.unescape(M['_render_dashboard']())
        self.assertIn(status['recent_events'][1]['msg'], web)
        self.assertLess(web.index('READY —'), web.index('Other warning'))
        self.assertIn("color:#8b949e;font-weight:500'>INFO</td>", web)
        text = self.terminal_capture()
        self.assertIn(status['recent_events'][1]['msg'], text)
        self.assertLess(text.index('READY —'), text.index('Other warning'))
        self.assertNotIn('HUD error', text)
        self.assertIn('[-CFG.hud_recent_events_rows:]', inspect.getsource(M['terminal_hud_loop']))
        self.assertIn('[-CFG.web_recent_events_rows:]', inspect.getsource(M['_build_status_dict']))

    def terminal_capture(self):
        output = io.StringIO(); output.isatty = lambda: True
        app = SimpleNamespace(shutdown_event=Mock(), wait=Mock(return_value=True))
        app.shutdown_event.is_set.side_effect = [False, True]
        with patch.dict(G, APP=app), patch.object(M['sys'], 'stdout', output), \
                patch.object(M['shutil'], 'get_terminal_size', return_value=(180, 40)):
            M['terminal_hud_loop']()
        return M['strip_ansi'](output.getvalue())


if __name__ == '__main__': unittest.main()
