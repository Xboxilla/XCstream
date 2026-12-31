"""Isolated v0.9.13 behavior checks; no providers, media encodes or live services."""
import ast
import contextlib
from dataclasses import replace
import html
import io
from pathlib import Path
import queue
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_acquisition_recent_events as runtime
import test_epg_resilience_denials as epg
import test_slate_recent_events as slate
import test_custom_slate_v2 as slate_operators

M, G, TREE = runtime.M, runtime.G, runtime.TREE
DETAILS = dict(video=dict(codec_name='hevc', width=3840, height=2160,
                         pix_fmt='yuv420p10le', avg_frame_rate='30000/1001'),
               audio=dict(codec_name='ac3', sample_rate='48000', channels=6,
                          channel_layout='5.1(side)'))


class StartupProfile(unittest.TestCase):
    def setUp(self):
        runtime.AcquisitionEvents.setUp(self)
        self.t = self.state.tuners['T1']
        self.t.profile_probe_clean = False
        self.t.upstream_profile_sample = bytearray(b'upstream-only')

    def probe(self, **extra):
        app = SimpleNamespace(wait=lambda _: False, start_worker=lambda name, fn: fn())
        settings = M['Config'](codec_max_strikes=1, validator_probe_timeout=1)
        with patch.dict(G, APP=app, **extra):
            M['_start_codec_probe']('T1', self.t, self.t.session_gen, self.t.writer_gen, settings)

    def test_upstream_sample_not_retained_slate_and_temporary_file_cleanup(self):
        seen = []
        def inspect(path, **kwargs):
            self.assertEqual(path.read_bytes(), b'upstream-only')
            seen.append(path)
            return DETAILS
        with patch.dict(G, probe_stream_details=inspect):
            self.assertEqual(M['_probe_acquisition_details'](self.t, 1, 7, Path('/slate'), 1), DETAILS)
        self.assertFalse(seen[0].exists())
        self.assertFalse(seen[0].parent.exists())
        with patch.dict(G, probe_stream_details=Mock(side_effect=OSError('disk unavailable'))):
            self.assertEqual(M['_probe_acquisition_details'](self.t, 1, 7, Path('/slate'), 1), {})

    def test_clean_first_generation_reuses_existing_ring_probe(self):
        self.t.profile_probe_clean = True
        with patch.dict(G, _buffer_reader=lambda p: contextlib.nullcontext(True),
                        probe_stream_details=Mock(return_value=DETAILS)):
            self.assertEqual(M['_probe_acquisition_details'](self.t, 1, 7, Path('/clean'), 1), DETAILS)
            G['probe_stream_details'].assert_called_once_with(Path('/clean'), timeout=1)

    def test_stale_or_slate_generation_never_probed(self):
        probe = Mock(side_effect=AssertionError('must not probe'))
        with patch.dict(G, probe_stream_details=probe):
            for field, value in (('session_gen', 2), ('writer_gen', 8), ('backend_mode', 'SLATE'),
                                 ('secured', False), ('cleanup_scheduled', True), ('status', 'IDLE')):
                previous = getattr(self.t, field); setattr(self.t, field, value)
                self.assertEqual(M['_probe_acquisition_details'](self.t, 1, 7, Path('/slate'), 1), {})
                setattr(self.t, field, previous)
        probe.assert_not_called()

    def test_ready_precedes_matched_request_with_actual_recovered_profile(self):
        slate.SlateEvents.start(self)
        slate.SlateEvents.slate(self)
        self.t.writer_gen += 1; self.t.backend_mode = 'UPSTREAM'; self.t.status = 'STREAMING'
        self.t.secured = True
        runtime.AcquisitionEvents.event(self, 'BUFFERED', writer=self.t.writer_gen)
        requested = []
        def request(profile, **kw):
            self.assertTrue(self.state.log_history[0]['display_msg'].endswith(' · Recovered'))
            self.assertIsNone(self.t.upstream_profile_sample)
            requested.append(profile)
        self.probe(_probe_acquisition_details=lambda *a: DETAILS,
                   MATCHED_SLATE_CACHE=SimpleNamespace(request=request))
        self.assertEqual(len(requested), 1)
        self.assertEqual((requested[0].video_codec, requested[0].width, requested[0].audio_codec),
                         ('hevc', 3840, 'ac3'))
        self.assertEqual(self.t.matched_slate_profile, requested[0])

    def test_replacement_during_probe_discards_profile_and_preparation(self):
        cache = Mock()
        def replace(*args):
            self.t.session_gen += 1
            return DETAILS
        self.probe(_probe_acquisition_details=replace, MATCHED_SLATE_CACHE=cache)
        self.assertIsNone(self.t.matched_slate_profile)
        cache.request.assert_not_called()
        self.assertFalse(any('Codec identified' in r[1] for r in self.disk.queue))

    def test_cancelled_probe_cannot_add_codec_strikes_to_replacement(self):
        def replace(*args):
            self.t.session_gen += 1
            return {}
        self.probe(_probe_acquisition_details=replace, MATCHED_SLATE_CACHE=Mock())
        self.assertEqual(self.t.codec_strikes, 0)
        self.assertEqual(self.t.status, 'STREAMING')

    def test_startup_recovery_without_slate_has_one_annotated_ready(self):
        slate.SlateEvents.start(self)
        self.t.writer_gen += 1
        # Production BUFFERED precedes recovery accounting and codec READY.
        self.t.recovery_pending = True
        slate.SlateEvents.upstream(self, recovered=True)
        self.assertEqual(len(self.state.log_history), 1)
        self.assertTrue(self.state.log_history[0]['display_msg'].endswith(' · Recovered'))
        self.assertEqual(self.t.session_recoveries, 1)

    production_log = slate.SlateEvents.production_log

    def test_diagnostic_sample_bounded_and_delivery_queue_bytes_unchanged(self):
        node = next(n for n in ast.walk(TREE) if isinstance(n, ast.FunctionDef) and n.name == 'upstream_drain')
        payload = b'\x47' * (2 * 1024 * 1024)
        self.t.upstream_profile_sample = bytearray()
        self.t.ts_public_queue = queue.Queue()
        done = threading.Event()
        ns = dict(G, t=self.t, _proc_snap=SimpleNamespace(stdout=io.BytesIO(payload)),
                  writer_done_event=done, writer_session_gen=1, my_gen=7,
                  reentry_observer=None, tuner_id='T1')
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<upstream observer>', 'exec'), ns)
        ns['upstream_drain']()
        self.assertTrue(done.is_set())
        self.assertEqual(len(self.t.upstream_profile_sample), 1024 * 1024)
        self.assertEqual(b''.join(item[-1] for item in self.t.ts_public_queue.queue), payload)
        self.assertEqual(self.t.ts_upstream_bytes_total, len(payload))


class StartupFallback(unittest.TestCase):
    setUpClass = classmethod(slate_operators.OperatorTests.setUpClass.__func__)
    setUp = slate_operators.OperatorTests.setUp

    def test_unqualified_startup_uses_default_without_matching_or_preparation(self):
        self.t.matched_slate_profile = None
        self.t.settings = self.m['SessionSettings'].from_config(self.cfg, 'ts')
        asset = self.root/'default.mp4'; asset.write_bytes(b'fixture')
        cache = Mock()
        process = SimpleNamespace(stdout=None, stderr=None, poll=lambda:None)
        with patch('threading.Thread'), patch.dict(self.g, MATCHED_SLATE_CACHE=cache,
                    SLATE_ASSET_PATH=asset, _spawn_ffmpeg_process=Mock(return_value=process)):
            self.assertTrue(self.m['Engine']._spawn_backend_owned('T1', mode='SLATE',
                expected_session_gen=self.t.session_gen, expected_writer_gen=self.t.writer_gen))
            command = self.g['_spawn_ffmpeg_process'].call_args.args[0]
            self.assertEqual(command[command.index('-i')+1], str(asset))
            cache.select.assert_not_called()
            cache.request.assert_not_called()
            self.assertIsNone(self.t.upstream_profile_sample)


class CorrectionCounts(unittest.TestCase):
    setUp = epg.ChannelResilience.setUp
    write = epg.ChannelResilience.write
    programme = epg.ChannelResilience.programme
    publish = epg.ChannelResilience.publish

    def test_content_and_metadata_changes_with_same_counts_suppress_all_corrections(self):
        for i in range(3):
            self.write(f'<channel id="c"><display-name>A{i}</display-name></channel>'
                       '<channel id="c"><display-name>B</display-name></channel>',
                       self.programme(title=f'Changed programme {i}') + self.programme('unknown'))
            self.publish()
            self.assertIn(f'Changed programme {i}', self.dest.read_text())
            if i == 0:
                self.assertTrue(any(c.args[0].startswith('EPG SKIP:') for c in self.logger.call_args_list))
                self.assertTrue(any(c.kwargs.get('disk_silent') for c in self.logger.call_args_list))
            else:
                self.logger.assert_not_called()
            self.logger.reset_mock()

    def test_each_count_change_reports_zero_resets_failed_publication_does_not_advance(self):
        cases = [('<channel id="c"/><channel id="c"/>', '', (1,0,0,0)),
                 ('<channel id="c"/><channel id="c"/><channel id="c"/>', '', (2,0,0,0)),
                 ('<channel id="c"/><channel id="c"><display-name>New</display-name></channel>'
                  '<channel id="c"/>', '', (2,1,0,0)),
                 ('<channel id="c"/><channel id="c"><display-name>New</display-name></channel>'
                  '<channel id="c"/><channel/>', '', (2,1,1,0))]
        for channels, _, expected in cases:
            self.write(channels)
            self.logger.reset_mock(); self.publish()
            self.assertEqual(epg.G['_XMLTV_CHANNEL_CORRECTION_SIGNATURE'], expected)
            self.assertTrue(any(c.kwargs.get('disk_silent') for c in self.logger.call_args_list))
        self.write(cases[-1][0], self.programme()+self.programme('missing'))
        self.logger.reset_mock()
        with patch.object(epg.M['os'], 'replace', side_effect=OSError('fixture')):
            with self.assertRaises(OSError): self.publish()
        self.logger.assert_not_called()
        self.assertEqual(epg.G['_XMLTV_CHANNEL_CORRECTION_SIGNATURE'], (2,1,1,0))
        self.publish()
        self.assertEqual(epg.G['_XMLTV_CHANNEL_CORRECTION_SIGNATURE'], (2,1,1,1))
        self.write('<channel id="c"/>'); self.logger.reset_mock(); self.publish()
        self.assertIsNone(epg.G['_XMLTV_CHANNEL_CORRECTION_SIGNATURE'])
        self.logger.assert_not_called()
        self.write('<channel id="c"/>', self.programme()+self.programme('missing'))
        self.publish()
        self.assertEqual(epg.G['_XMLTV_CHANNEL_CORRECTION_SIGNATURE'], (0,0,0,1))
        self.assertTrue(any(c.args[0].startswith('EPG SKIP:') for c in self.logger.call_args_list))


class MultilingualPresentation(unittest.TestCase):
    TEXTS = ('Café e\u0301', 'Новости сегодня', 'כאן חדשות + 12', 'العربية أخبار 12',
             '中文新闻', '日本のニュース', '한국 뉴스', 'हिन्दी समाचार', 'ข่าวภาษาไทย',
             '👩\u200d💻 🇨🇦 ❤️ 👍🏽', 'ABC \u202e123\u202c עברית')

    def test_width_cluster_truncation_and_isolation(self):
        for text in self.TEXTS:
            clean = M['_display_text'](text)
            for width in range(1, 35):
                fitted = M['_terminal_isolate'](M['_terminal_fit'](clean, width))
                self.assertEqual(M['_terminal_width'](fitted), width, (text, width))
                clipped = M['_terminal_fit'](fitted, min(width, 4))
                self.assertEqual(clipped.count('\u2068'), clipped.count('\u2069'))
            self.assertNotIn('\u202e', clean)
        for text in ('👩\u200d💻', '🇨🇦', '❤️', '👍🏽'):
            self.assertEqual(M['_terminal_width'](text), 2)
            self.assertEqual(M['strip_ansi'](M['_terminal_fit'](text, 1)), '…')
        self.assertEqual(M['_terminal_tokens']('e\u0301'), ['e\u0301'])

    def test_table_fields_do_not_escape_isolates_or_change_metrics(self):
        for text in self.TEXTS:
            snap = dict(tid='T1', status='STREAMING', secured=True, sess=10, stall_s=0,
                        slate_s=0, recoveries=1, absorbed=2, channel=text, title=text,
                        prog_s=100, prog_e=200, vcodec='HEVC', acodec='AAC', bps=770000)
            for columns in (80, 120, 160, 220):
                with patch.object(M['time'], 'time', return_value=150):
                    lines = M['_terminal_table_lines']([snap], columns)
                self.assertEqual(M['_terminal_width'](lines[3]), columns-2)
                self.assertEqual(lines[3].count('\u2068'), lines[3].count('\u2069'))
                self.assertNotIn('\u202e', lines[3])
                self.assertTrue(M['strip_ansi'](lines[3]).endswith('  6.2'))

    def test_web_initial_and_poll_rendering_share_direction_and_control_protection(self):
        state = M['EmulatorState'](Path('/tmp'), G['CFG'].available_tuners)
        with patch.dict(G, _state=state, get_public_host=lambda:'127.0.0.1'):
            page = M['_render_dashboard']()
        self.assertIn('table{direction:ltr}', page)
        self.assertIn('.prog-col{direction:ltr;unicode-bidi:isolate}', page)
        self.assertIn('.channel-col,.airing-col,.event-message{unicode-bidi:plaintext;text-align:left}', page)
        self.assertIn("esc(t.channel)", page)
        self.assertIn("esc(t.title)", page)
        self.assertIn('function esc(s)', page)
        self.assertIn('\u202a-\u202e', page)


class BufferPresentation(unittest.TestCase):
    def test_hud_and_web_keep_threshold_colors_without_triangle(self):
        cfg = replace(G['CFG'], available_tuners=1, max_buffer_bytes=100 * 1024**2)
        state = M['EmulatorState'](Path('/tmp'), 1)
        for mb, color, web_color in ((79, M['cG'], '#3fb950'), (80, M['cY'], '#d29922'),
                                     (95, M['cR'], '#f85149'), (110, M['cR'], '#f85149')):
            output = io.StringIO(); output.isatty = lambda:True
            app = SimpleNamespace(shutdown_event=Mock(), wait=Mock(return_value=True))
            app.shutdown_event.is_set.side_effect = [False, True]
            with patch.dict(G, CFG=cfg, _state=state, APP=app, get_buffer_dir_mb=lambda:mb,
                            get_public_host=lambda:'127.0.0.1'), \
                 patch.object(M['sys'], 'stdout', output), \
                 patch.object(M['shutil'], 'get_terminal_size', return_value=(180,40)):
                M['terminal_hud_loop']()
                status = M['_build_status_dict']()
                web = M['_render_web_status_line'](status)
            self.assertEqual((status['disk_warn_mb'], status['disk_crit_mb']), (80,95))
            self.assertIn(color + f'{mb:4.0f} MB' + M['RST'], output.getvalue())
            self.assertNotIn('▲', output.getvalue())
            self.assertIn(f'id="sb-buf" style="color:{web_color}">{mb} MB', web)
            self.assertNotIn('▲', web)
        script = M['_web_status_script']()
        self.assertNotIn('▲', script)
        self.assertIn("d.buffer_mb>=d.disk_crit_mb?'#f85149':d.buffer_mb>=d.disk_warn_mb?'#d29922':'#3fb950'", script)


if __name__ == '__main__':
    unittest.main()
