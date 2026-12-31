"""A live lineup slot is not an active session's XMLTV identity."""
from contextlib import ExitStack
import ast
from datetime import datetime, timezone
import hashlib
import io
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]


class SessionEPGIdentityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = runpy.run_path(str(ROOT / 'xcstream_main.py'), run_name='epg_identity_tests')
        cls.g = cls.m['Engine'].start_stream.__globals__

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.state = self.m['EmulatorState'](self.root, 2)
        self.engine = self.m['Engine']
        self.clock = self.stack.enter_context(patch.object(self.m['time'], 'time', return_value=150))
        self.stack.enter_context(patch.dict(self.g, CFG=self.m['Config'](available_tuners=2),
            APP=self.m['XCstreamApp'](), _state=self.state, BUFFER_DIR=self.root,
            CURRENT_EPG={}, _XMLTV_EPG={}, _current_program_cache={}, UPSTREAM_LINEUP={},
            log=Mock()))
        for name in ('_prepare_session_storage', '_start_ts_public_writer', '_spawn_backend'):
            self.stack.enter_context(patch.object(self.engine, name, return_value=True))
        self.stack.enter_context(patch.dict(self.g, resolve_session_audio_output=Mock()))
        self.lineup([('143', 'SportsnetEast.ca', 'Sportsnet 4K UHD')])
        self.guide()

    def lineup(self, entries):
        path = self.root / 'input.m3u'
        path.write_text('#EXTM3U\n' + ''.join(
            f'#EXTINF:-1 tvg-chno="{number}" tvg-id="{identity}",{name}\n'
            f'https://fixture.invalid/{name.replace(" ", "_")}\n'
            for number, identity, name in entries))
        self.g['UPSTREAM_LINEUP'] = self.m['load_m3u'](str(path))

    def guide(self, *, identity='SportsnetEast.ca', game='Sportsnet game', omit=False):
        def ts(value):
            return datetime.fromtimestamp(value, timezone.utc).strftime('%Y%m%d%H%M%S +0000')
        entries = [(identity, 100, 200, 'The FAN Pregame'), (identity, 200, 300, game),
                   (identity, 300, 400, 'Sportsnet postgame'),
                   ('NFL.one', 100, 400, 'Titans @ Ravens'),
                   ('NFL.two', 100, 400, 'Other NFL')]
        if omit:
            entries = [e for e in entries if e[0] != identity]
        self.source = self.root / 'input.xml'
        self.source.write_text('<tv>' + ''.join(f'<channel id="{c}"/>' for c in sorted({e[0] for e in entries}))
            + ''.join(f'<programme channel="{c}" start="{ts(a)}" stop="{ts(b)}"><title>{title}</title></programme>'
                      for c, a, b, title in entries) + '</tv>')
        self.m['EPGEngine']._publish_canonical_snapshot(self.source, self.root / 'published.xml')

    def admit(self, tid='T1', channel='143'):
        t = self.engine.start_stream(tid, channel, '127.0.0.1')
        t.status = 'STREAMING'
        t.secured = True
        return t

    def reload(self):
        self.lineup([('143', 'NFL.one', 'NFL one'), ('144', 'NFL.two', 'NFL two'),
                     ('145', 'SportsnetEast.ca', 'Sportsnet 4K UHD')])
        self.m['EPGEngine']._refresh_display_index(self.root / 'published.xml')

    def title(self):
        return self.m['_build_status_dict']()['tuners'][0]['title']

    def test_reused_numeric_slot_never_relabels_active_session(self):
        t = self.admit()
        ownership = (t.upstream_url, t.channel_id, t.session_gen, t.writer_gen, t.settings)
        self.reload()
        self.assertEqual(self.title(), 'The FAN Pregame')
        self.assertIn('The FAN Pregame', self.m['_lp']('T1', t))
        self.assertEqual(ownership, (t.upstream_url, t.channel_id, t.session_gen, t.writer_gen, t.settings))
        self.assertEqual(t.epg_channel_id, 'SportsnetEast.ca')

    def test_padding_and_new_guide_remain_dynamic_on_owned_identity(self):
        t = self.admit()
        self.reload()
        for when, expected in ((199, 'The FAN Pregame'), (200, 'Sportsnet game'), (300, 'Sportsnet postgame')):
            self.clock.return_value = when
            self.assertEqual(self.title(), expected)
        self.clock.return_value = 250
        self.guide(game='Updated Sportsnet game')
        self.assertEqual(self.title(), 'Updated Sportsnet game')
        self.assertIn('Updated Sportsnet game', self.m['_lp']('T1', t))
        self.assertEqual(t.lifecycle_start_title, 'The FAN Pregame')
        self.assertEqual(t.lifecycle_start_title_until, 200)

    def test_removal_from_lineup_does_not_remove_owned_guide_timeline(self):
        self.admit()
        self.lineup([('143', 'NFL.one', 'NFL one')])
        self.m['EPGEngine']._refresh_display_index(self.root / 'published.xml')
        self.clock.return_value = 250
        self.assertEqual(self.title(), 'Sportsnet game')
        self.guide(game='Updated without lineup entry')
        self.assertEqual(self.title(), 'Updated without lineup entry')

    def test_disappearing_guide_identity_never_falls_back_to_reassigned_slot(self):
        t = self.admit()
        self.reload()
        self.guide(omit=True)
        self.assertEqual(self.title(), '')
        self.assertEqual(self.m['_lp']('T1', t), 'T1: Sportsnet 4K UHD')

    def test_future_admission_uses_new_lineup(self):
        old = self.admit()
        self.reload()
        new = self.admit('T2')
        self.assertEqual(new.epg_channel_id, 'NFL.one')
        self.assertEqual(self.m['_build_status_dict']()['tuners'][1]['title'], 'Titans @ Ravens')
        self.assertNotEqual(old.upstream_url, new.upstream_url)
        self.assertEqual(self.title(), 'The FAN Pregame')

    def test_new_admission_at_moved_sportsnet_slot_uses_same_xmltv_identity(self):
        self.admit()
        self.reload()
        new = self.admit('T2', '145')
        self.assertEqual((new.channel_id, new.epg_channel_id), ('145', 'SportsnetEast.ca'))
        self.assertEqual(self.m['_build_status_dict']()['tuners'][1]['title'], 'The FAN Pregame')

    def test_identity_survives_missing_guide_until_later_refresh(self):
        self.guide(omit=True)
        t = self.admit()
        self.reload()
        self.assertEqual(t.epg_channel_id, 'SportsnetEast.ca')
        self.assertEqual(self.title(), '')
        self.guide()
        self.assertEqual(self.title(), 'The FAN Pregame')

    def test_missing_tvg_id_captures_original_exact_fallback(self):
        self.lineup([('143', '', 'Sportsnet 4K UHD')])
        self.guide(identity='143')
        t = self.admit()
        self.reload()
        self.assertEqual(t.epg_channel_id, '143')
        self.assertEqual(self.m['get_current_program']('143')['title'], 'Titans @ Ravens')
        self.assertEqual(self.title(), 'The FAN Pregame')

    def test_reload_between_admission_snapshot_and_title_lookup(self):
        lookup = self.g['get_lifecycle_program']
        def reload_then_lookup(*args, **kwargs):
            self.reload()
            return lookup(*args, **kwargs)
        with patch.dict(self.g, get_lifecycle_program=reload_then_lookup):
            t = self.admit()
        self.assertEqual(t.epg_channel_id, 'SportsnetEast.ca')
        self.assertEqual(t.lifecycle_start_title, 'The FAN Pregame')
        self.assertEqual(t.lifecycle_start_title_until, 200)
        self.assertEqual(self.title(), 'The FAN Pregame')

    def test_start_title_latch_is_not_reinterpreted_by_live_updates(self):
        t = self.admit()
        self.reload()
        self.g['_XMLTV_EPG']['SportsnetEast.ca'][0]['title'] = 'Updated pregame'
        self.g['_current_program_cache'].clear()
        self.assertEqual(self.title(), 'Updated pregame')
        self.assertIn('The FAN Pregame', self.m['_lp']('T1', t, 'start'))
        self.clock.return_value = 200
        self.assertIn('Sportsnet game', self.m['_lp']('T1', t, 'start'))

    def test_real_terminal_frame_consumes_same_owned_timeline_as_web(self):
        self.admit()
        self.reload()
        self.clock.return_value = 250
        output = io.StringIO()
        output.isatty = lambda: True
        rows = Mock(return_value=[])
        with patch.dict(self.g, sys=SimpleNamespace(stdout=output), _terminal_table_lines=rows), \
             patch.object(self.g['APP'], 'wait', return_value=True), \
             patch.object(self.m['shutil'], 'get_terminal_size', return_value=os.terminal_size((160, 50))):
            self.m['terminal_hud_loop']()
        snap = rows.call_args.args[0][0]
        self.assertEqual(snap['title'], self.title())
        self.assertEqual((snap['title'], snap['prog_s'], snap['prog_e']), ('Sportsnet game', 200, 300))

    def test_actual_stop_uses_owned_identity_and_existing_grace(self):
        t = self.admit()
        self.reload()
        self.clock.return_value = 304
        t.session_start = 800
        with patch.object(self.m['time'], 'monotonic', return_value=1000), \
             patch.object(self.engine, 'kill_backend', return_value=True), \
             patch.object(self.engine, '_complete_stream_stop', return_value=True) as complete:
            self.engine.stop_stream('T1')
        self.assertEqual(complete.call_args.args[3], 'T1: Sportsnet 4K UHD — Sportsnet game')

    def test_malformed_refresh_keeps_last_good_owned_index(self):
        self.admit()
        self.reload()
        self.source.write_text('<tv><broken>')
        for refresh in (lambda: self.m['EPGEngine']._refresh_display_index(self.source),
                        lambda: self.m['EPGEngine']._publish_canonical_snapshot(self.source, self.root / 'published.xml')):
            with self.assertRaises(Exception):
                refresh()
            self.assertEqual(self.title(), 'The FAN Pregame')

