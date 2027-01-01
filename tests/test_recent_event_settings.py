"""Recent Events controls and display-only wording; disposable configuration."""
from dataclasses import replace
import html
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_absorbed_recent_events as absorbed_tests
import test_slate_recent_events as slate_tests
import test_setup_fullscreen as setup_tests
from xcstream.setup import SECTIONS

M, G = absorbed_tests.M, absorbed_tests.G


class EventSettings(unittest.TestCase):
    absorb = absorbed_tests.AbsorbedEvents.absorb
    rows = absorbed_tests.AbsorbedEvents.rows
    terminal_capture = absorbed_tests.AbsorbedEvents.terminal_capture

    def setUp(self):
        absorbed_tests.AbsorbedEvents.setUp(self)
        p = patch.dict(G, CFG=replace(G['CFG']))
        p.start(); self.addCleanup(p.stop)

    def deny(self):
        M['log']('Movie refused: all 5 tuners are in use (player 192.0.2.1)', 'WARN',
                 recent_key=('movie', 'programme', '192.0.2.1'))

    def test_old_config_defaults_persistence_and_runtime_range_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'; path.write_text('{}')
            cfg = M['Config'].load(str(path), environment=False)
            self.assertTrue(cfg.recent_events_consolidation)
            self.assertEqual(cfg.event_consolidation_minutes, 1)
            cfg.recent_events_consolidation = False; cfg.event_consolidation_minutes = 60
            cfg.write_to(path)
            loaded = M['Config'].load(str(path), environment=False)
            self.assertFalse(loaded.recent_events_consolidation)
            self.assertEqual(loaded.event_consolidation_minutes, 60)
            for value in (0, 61, 1.5):
                path.write_text(json.dumps({'event_consolidation_minutes': value}))
                self.assertEqual(M['Config'].load(str(path), environment=False).event_consolidation_minutes, 1)

    def test_numeric_bounds_whole_minutes_and_display(self):
        field = next(f for f in SECTIONS['Logging'][1] if f.key == 'event_consolidation_minutes')
        cfg = G['CFG']
        for value in (1, 2, 60):
            cfg.event_consolidation_minutes = field.parse(str(value), cfg)
            self.assertEqual(field.display(cfg), f'{value} minute' + ('' if value == 1 else 's'))
            self.assertEqual(field.parse('', cfg), value)
        for value in ('0', '61', '1.5', 'nan', 'inf', 'word'):
            with self.subTest(value=value), self.assertRaises(ValueError): field.parse(value, cfg)

    def test_on_both_kinds_use_sliding_period_not_fixed_window(self):
        G['CFG'].event_consolidation_minutes = 2
        for step in (0, 100, 100):
            self.now += step; self.deny(); self.absorb(1)
        self.assertEqual(len(self.state.log_history), 2)
        self.assertEqual(self.rows()[0]['_absorbed_count'], 3)
        denied = next(r for r in self.state.log_history if '_retry_key' in r)
        self.assertEqual(denied['_attempts'], 3)
        self.now += 120; self.deny(); self.absorb(1)
        self.assertEqual(len(self.state.log_history), 2)
        self.now += 120.001; self.deny(); self.absorb(1)
        self.assertEqual(len(self.state.log_history), 4)
        self.assertEqual([r['_absorbed_count'] for r in self.rows()], [4, 1])
        self.assertEqual(self.disk.qsize(), 10)

    def test_off_individual_events_then_new_burst_when_enabled(self):
        G['CFG'].recent_events_consolidation = False
        for _ in range(3): self.deny(); self.absorb(2)
        self.assertEqual(len(self.state.log_history), 6)
        self.assertTrue(all('attempts' not in r['display_msg'] and '×' not in r['display_msg']
                            for r in self.state.log_history))
        G['CFG'].recent_events_consolidation = True
        self.deny(); self.absorb(2); self.deny(); self.absorb(2)
        self.assertEqual(len(self.state.log_history), 8)
        self.assertEqual(self.rows()[-1]['_absorbed_count'], 2)
        self.assertEqual(self.disk.qsize(), 10)
        status = M['_build_status_dict']()
        with patch.dict(G, get_public_host=lambda: '127.0.0.1'):
            web = html.unescape(M['_render_dashboard']()); terminal = self.terminal_capture()
        for event in status['recent_events']:
            self.assertIn(event['msg'], web); self.assertIn(event['msg'], terminal)

    def test_minute_60_boundary_and_off_retention(self):
        G['CFG'].event_consolidation_minutes = 60
        self.deny(); self.absorb(1); self.now += 3600; self.deny(); self.absorb(1)
        self.assertEqual(len(self.state.log_history), 2)
        G['CFG'].recent_events_consolidation = False
        for _ in range(M['_RECENT_EVENTS_PRESENTATION_CAPACITY']): self.deny()
        self.assertEqual(len(self.state.log_history), M['_RECENT_EVENTS_PRESENTATION_CAPACITY'])

    def test_stop_recovered_wording_and_zero_hidden(self):
        for count, label in ((0, None), (1, 'Recovered 1'), (2, 'Recovered 2'), (12, 'Recovered 12')):
            with self.subTest(count=count):
                t = M['TunerSession'](tuner_id='T1', buffer_file=Path('/tmp/unused.ts'))
                self.state.tuners['T1'] = t
                t.session_gen = 1; t.writer_gen = 7; t.active_recovery_token = 2
                t.lifecycle = M['StreamState'].IDLE; t.status = 'DEAD'; t.cleanup_scheduled = True
                t.session_absorbed = 4; t.session_recoveries = count
                settings = M['SessionSettings'].from_config(G['CFG'], 'ts')
                ticket = M['RecoveryTicket']('T1', 1, 7, 2, settings)
                with patch.dict(G, _retire_buffer_path=lambda *a, **k: None):
                    self.assertTrue(M['Engine']._complete_stream_stop(t, ticket, t.buffer_file, 'T1: Marathon Man'))
                display = self.state.log_history[-1]['display_msg']; disk = list(self.disk.queue)[-1][1]
                self.assertIn('Absorbed 4', display)
                if label:
                    self.assertIn(label, display); self.assertIn(f'Recovered {count}', disk)
                else:
                    self.assertNotIn('Recover', display); self.assertNotIn('Recover', disk)
                with patch.dict(G, get_public_host=lambda: '127.0.0.1'):
                    self.assertIn(display, html.unescape(M['_render_dashboard']()))
                self.assertIn(display, self.terminal_capture())
        self.assertIn('↻ Recovered:', M['_render_web_status_line'](M['_build_status_dict']()))

    def test_recovered_metric_shared_label_preserves_counter_keys_and_styles(self):
        for count in (0, 1, 2, 123):
            with self.subTest(count=count):
                self.state.total_recoveries = count
                self.state.total_recovery_seconds = 97
                status = M['_build_status_dict']()
                self.assertEqual(status['total_recoveries'], count)
                self.assertEqual(status['recovery_time_seconds'], 97)
                self.assertNotIn('total_recovered', status)
                with patch.dict(G, get_public_host=lambda: '127.0.0.1'):
                    web = M['_render_dashboard']()
                    terminal = self.terminal_capture()
                self.assertIn('↻ Recovered:', terminal)
                self.assertNotIn('↻ Recoveries:', terminal)
                self.assertIn('<span class="dim">↻ Recovered:</span>', web)
                self.assertIn('id="sb-recoveries" style="color:#c9d1d9"', web)
                self.assertNotIn('↻ Recoveries:', web)
                self.assertIn('◉ Absorbed:', web)
        startup = M['_render_web_status_line'](None)
        self.assertIn('↻ Recovered:</span>', startup)
        self.assertIn('id="sb-recoveries">0</span>', startup)


class SetupControls(setup_tests.Fixture, unittest.IsolatedAsyncioTestCase):
    running = setup_tests.KeyboardTests.running
    until = setup_tests.KeyboardTests.until
    key = setup_tests.KeyboardTests.key
    text = setup_tests.KeyboardTests.text

    async def test_direct_toggle_conditional_period_editor_retention_both_modes(self):
        for initial in (False, True):
            with self.subTest(initial=initial):
                self.session.candidate = replace(self.cfg)
                async with self.running(initial=initial):
                    if initial: self.ui.push('Advanced')
                    else: await self.key('5')
                    await self.key('4')
                    self.assertEqual(self.ui.screen.name, 'Logging')
                    self.assertEqual(len(self.ui.entries()), 9)
                    self.assertIn('1 minute', self.text())
                    await self.key('9')
                    self.assertEqual(self.ui.editor.help, 'Inactivity period for consolidating tuner denials and absorbed interruptions, from 1 to 60 minutes.')
                    await self.key('2\r')
                    self.assertIsNone(self.ui.editor)
                    self.assertIn('2 minutes', self.text())
                    await self.key('8')
                    self.assertIsNone(self.ui.editor)
                    self.assertEqual(self.ui.screen.name, 'Logging')
                    self.assertEqual(len(self.ui.entries()), 8)
                    self.assertNotIn('Event consolidation period', self.text())
                    self.assertEqual(self.ui.cfg.event_consolidation_minutes, 2)
                    await self.key('8'); await self.key('9'); await self.key('\r')
                    self.assertEqual(self.ui.cfg.event_consolidation_minutes, 2)
                    await self.key('9'); await self.key('0\r')
                    self.assertIsNotNone(self.ui.editor)
                    self.assertIn('Minimum: 1 minute', self.ui.message)
                    await self.key('\x1b')
                    self.assertEqual(self.ui.cfg.event_consolidation_minutes, 2)
                    await self.key('8')
                    self.session.commit(self.ui.cfg)
                    loaded = setup_tests.Config.load(str(self.path), environment=False)
                    self.assertFalse(loaded.recent_events_consolidation)
                    self.assertEqual(loaded.event_consolidation_minutes, 2)


class AcquisitionIndependence(unittest.TestCase):
    def test_off_still_updates_initial_acquisition_and_keeps_established_recoveries(self):
        fixture = slate_tests.SlateEvents()
        fixture.setUp(); self.addCleanup(fixture.doCleanups)
        with patch.dict(G, CFG=replace(G['CFG'], recent_events_consolidation=False)):
            fixture.start(); fixture.slate()
            self.assertIn('SLATE ACTIVATED', fixture.messages()[0])
            fixture.stamp = '07:25:00'; M['log']('Interleaved warning', 'WARN')
            fixture.stamp = '07:25:30'; fixture.upstream(recovered=True)
            self.assertEqual(len(fixture.messages()), 2)
            self.assertEqual(fixture.messages()[0], 'Interleaved warning')
            self.assertIn('READY —', fixture.messages()[1])
            self.assertEqual(fixture.state.log_history[-1]['ts'], '07:25:30')
            for _ in range(2): fixture.slate(); fixture.upstream(recovered=True)
            self.assertEqual(sum('RECOVERED —' in m for m in fixture.messages()), 2)
            self.assertEqual(sum('SLATE ACTIVATED' in m for m in fixture.messages()), 2)


if __name__ == '__main__': unittest.main()
