"""Stop-event-only boundary labels; admission capture and active guide stay exact."""
import ast
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


class StopTitleGraceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = runpy.run_path(str(ROOT/'xcstream_main.py'), run_name='stop_title_tests')
        cls.g = cls.m['_stop_event_title'].__globals__

    def setUp(self):
        self.cfg = self.m['Config']()
        self.programmes = [dict(start=100, stop=200, title='Previous'),
                           dict(start=200, stop=300, title='Current'),
                           dict(start=300, stop=400, title='Next')]
        p = patch.dict(self.g, CFG=self.cfg, CURRENT_EPG={'7': self.programmes},
                       _XMLTV_EPG={'7': self.programmes},
                       _current_program_cache={})
        p.start(); self.addCleanup(p.stop)

    def title(self, when, elapsed=100):
        current = self.m['get_lifecycle_program']('7', 'stop', when=when)['title']
        return self.m['_stop_event_title']('7', when, elapsed, current)

    def test_grace_includes_observed_soak_offsets_and_expires(self):
        for seconds in (0, 3, 4, 6, 15):
            self.assertEqual(self.title(200+seconds), 'Previous')
        self.assertEqual(self.title(215.01), 'Current')
        self.assertEqual(self.title(199), 'Previous')

    def test_session_must_have_started_before_boundary(self):
        for elapsed in (0, 2, 4):
            self.assertEqual(self.title(204, elapsed), 'Current')
        self.assertEqual(self.title(204, 4.01), 'Previous')

    def test_long_session_uses_just_ended_programme_not_admission_title(self):
        self.assertEqual(self.title(304, 200), 'Current')

    def test_disabled_and_custom_grace(self):
        self.cfg.epg_stop_title_grace_secs = 0
        self.assertEqual(self.title(200), 'Current')
        self.cfg.epg_stop_title_grace_secs = 5
        self.assertEqual(self.title(204), 'Previous')
        self.assertEqual(self.title(206), 'Current')

    def test_start_and_now_airing_are_exact_and_start_snapshot_is_unchanged(self):
        self.assertEqual(self.m['get_lifecycle_program']('7','start',when=204)['title'], 'Current')
        with patch.object(self.m['time'],'time',return_value=204):
            self.assertEqual(self.m['get_current_program']('7')['title'], 'Current')
    def test_setting_is_json_only_and_defaults_to_fifteen(self):
        self.assertEqual(self.m['Config']().epg_stop_title_grace_secs, 15.0)
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'XCstream.json'
            for value in (0, 3.5, 15):
                path.write_text(json.dumps({'epg_stop_title_grace_secs':value}))
                cfg=self.m['Config'].load(str(path))
                self.assertEqual(cfg.epg_stop_title_grace_secs,value)
                cfg.write_to(path)
                self.assertEqual(json.loads(path.read_text())['epg_stop_title_grace_secs'],value)

    def test_display_refresh_retains_recent_end_without_extending_active_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'guide.xml'
            path.write_text('<tv><channel id="7"/><programme channel="7" start="19700101000140 +0000" stop="19700101000320 +0000"><title>Previous</title></programme><programme channel="7" start="19700101000320 +0000" stop="19700101000500 +0000"><title>Current</title></programme></tv>')
            with patch.dict(self.g, UPSTREAM_LINEUP={'7':{'tvg_id':'7'}}), patch.object(self.m['time'],'time',return_value=204):
                self.m['EPGEngine']._refresh_display_index(path)
                self.assertEqual(self.title(204),'Previous')
                self.assertEqual(self.m['get_current_program']('7')['title'],'Current')

    def test_missing_guide_does_not_invent_a_previous_title(self):
        self.g['CURRENT_EPG']={}
        self.assertEqual(self.m['_stop_event_title']('7',204,100,'Known current'),'Known current')

    def test_actual_stop_uses_frozen_disconnect_time_and_only_final_event_prefix(self):
        with tempfile.TemporaryDirectory() as directory:
            state=self.m['EmulatorState'](Path(directory),1);t=state.tuners['T1']
            t.status='STREAMING';t.lifecycle=self.m['StreamState'].RUNNING
            t.session_start=900;t.channel_id='7';t.channel_name='Channel'
            t.epg_channel_id='7'
            completed=Mock(return_value=True);logger=Mock()
            def kill(*args, **kwargs):
                # Simulate a failure after the boundary window; warning still
                # uses exact current title, and final retry keeps stop snapshot.
                raise RuntimeError('fixture teardown error')
            with patch.dict(self.g,_state=state,log=logger), \
                 patch.object(self.m['time'],'time',return_value=204), \
                 patch.object(self.m['time'],'monotonic',return_value=1000), \
                 patch.object(self.m['Engine'],'kill_backend',side_effect=kill), \
                 patch.object(self.m['Engine'],'_dispatch_recovery') as deferred:
                self.m['Engine'].stop_stream('T1')
            self.assertTrue(all('Previous' not in str(call) for call in logger.call_args_list))
            callback=deferred.call_args.args[2]
            with patch.object(self.m['Engine'],'_complete_stream_stop',completed), patch.object(self.m['time'],'time',return_value=250):
                callback(t,Mock())
            self.assertEqual(completed.call_args.args[3],'T1: Channel — Previous')
