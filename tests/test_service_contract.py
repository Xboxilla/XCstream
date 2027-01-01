"""Service configuration, terminal setup, dashboard and shutdown boundaries."""
import ast
from contextlib import ExitStack, redirect_stdout
from dataclasses import asdict
import io
import json
import os
from pathlib import Path
import runpy
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from xcstream.setup import terminal_setup

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / 'xcstream_main.py'


class ServiceConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = runpy.run_path(str(ENTRY), run_name='service_config_tests')
        cls.g = cls.m['Config'].load.__globals__

    def setUp(self):
        import tempfile
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.path = self.root / 'XCstream.json'
        self.stack.enter_context(patch.dict(os.environ, {}, clear=True))
        self.stack.enter_context(patch.dict(self.g, _PROCESS_MEDIA_TOOLS=None,
            _ACTIVE_CONFIG_PATH=self.path, _resolve_process_media_tools=Mock(return_value=('a', 'b')),
            discover_compatible_pair=Mock(return_value=('a','b'))))
        self.args = SimpleNamespace(config=str(self.path), headless=True, setup=False)

    def save(self, **values):
        values.setdefault('standard_m3u_enabled', False)
        values.setdefault('buffer_dir', str(self.root / 'buffer'))  # the default one is in /private/tmp, which Linux has not
        cfg = self.m['Config'](direct_enabled=True, **values)
        cfg.write_to(self.path)
        return cfg

    def test_headless_explicit_config_starts_without_setup(self):
        self.save()
        with patch.dict(self.g, terminal_setup=Mock(side_effect=AssertionError('setup'))):
            cfg, edited = self.m['_load_launch_config'](self.args, interactive=True)
        self.assertTrue(cfg.direct_enabled); self.assertFalse(edited)

    def test_headless_missing_explicit_config_fails(self):
        with self.assertRaisesRegex(ValueError, 'Missing or invalid'):
            self.m['_load_launch_config'](self.args, interactive=True)
        self.assertFalse(self.path.exists())

    def test_headless_invalid_json_fails_without_setup(self):
        for document in ('not json', '[]', '{"available_tuners": "invalid"}'):
            self.path.write_text(document)
            with self.subTest(document=document), self.assertRaises(ValueError):
                self.m['_load_launch_config'](self.args, interactive=True)

    def test_noninteractive_missing_config_never_prompts(self):
        self.args.headless = False
        with self.assertRaises(ValueError): self.m['_load_launch_config'](self.args, interactive=False)

    def test_missing_config_interactive_setup_saves_then_starts(self):
        self.args.headless = False
        def setup(current, path, validate, **kwargs):
            self.assertFalse(current.direct_enabled)
            current.direct_enabled = True; current.standard_m3u_enabled = False; validate(current); current.write_to(path)
            return current
        with patch.dict(self.g, terminal_setup=Mock(side_effect=setup)):
            cfg, edited = self.m['_load_launch_config'](self.args, interactive=True, input_fn=lambda prompt: '')
        self.assertTrue(cfg.direct_enabled); self.assertFalse(edited)
        self.assertTrue(self.path.is_file())

    def test_existing_valid_normal_launch_does_not_prompt(self):
        self.save(); self.args.headless = False
        with patch.dict(self.g, terminal_setup=Mock(side_effect=AssertionError('setup'))):
            self.m['_load_launch_config'](self.args, interactive=True)

    def test_semantically_invalid_interactive_config_enters_setup(self):
        self.m['Config']().write_to(self.path); self.args.headless = False
        def edit(cfg, path, validate, **kwargs):
            cfg.direct_enabled = True; cfg.standard_m3u_enabled = False; validate(cfg); cfg.write_to(path); return cfg
        with patch.dict(self.g, terminal_setup=Mock(side_effect=edit)):
            cfg, edited = self.m['_load_launch_config'](self.args, interactive=True, input_fn=lambda prompt: '')
        self.assertTrue(cfg.direct_enabled); self.assertFalse(edited)

    def test_explicit_setup_uses_saved_defaults_not_environment_and_exits(self):
        saved = self.save(available_tuners=7)
        self.args.headless = False; self.args.setup = True
        edit = Mock(return_value=saved)
        with patch.dict(os.environ, XC_AVAILABLE_TUNERS='9'), patch.dict(self.g, terminal_setup=edit):
            cfg, edited = self.m['_load_launch_config'](self.args, interactive=True)
        self.assertTrue(edited); self.assertEqual(edit.call_args.args[0].available_tuners, 7)

    def test_setup_requires_terminal_and_rejects_headless(self):
        self.args.setup = True
        for headless, interactive in ((True, True), (False, False)):
            self.args.headless = headless
            with self.assertRaisesRegex(ValueError, 'interactive'):
                self.m['_load_launch_config'](self.args, interactive=interactive)

    def test_environment_bootstrap_is_explicit_and_does_not_save(self):
        self.args.config = None
        with patch.dict(self.g, _DEFAULT_CONFIG_PATH=self.path), patch.dict(os.environ, XC_DIRECT_ENABLED='true', XC_STANDARD_M3U_ENABLED='false'):
            cfg, edited = self.m['_load_launch_config'](self.args, interactive=False)
        self.assertTrue(cfg.direct_enabled); self.assertFalse(self.path.exists())

    def test_environment_does_not_bypass_missing_explicit_config(self):
        with patch.dict(os.environ, XC_DIRECT_ENABLED='true'), self.assertRaises(ValueError):
            self.m['_load_launch_config'](self.args, interactive=False)

    def test_json_environment_cli_tool_precedence(self):
        self.save(ffmpeg_path='/json/ffmpeg', ffprobe_path='/json/ffprobe')
        cfg = self.m['Config'].load(str(self.path), strict=True)
        self.assertEqual(cfg.runtime_media_tools, ('/json/ffmpeg', '/json/ffprobe'))
        with patch.dict(os.environ, XC_FFMPEG_PATH='/env/ffmpeg', XC_FFPROBE_PATH='/env/ffprobe'):
            cfg = self.m['Config'].load(str(self.path), strict=True)
        self.assertEqual(cfg.runtime_media_tools, ('/env/ffmpeg', '/env/ffprobe'))
        with patch.dict(self.g, _PROCESS_MEDIA_TOOLS=('/cli/ffmpeg', '/cli/ffprobe')):
            self.assertEqual(cfg.runtime_media_tools, ('/cli/ffmpeg', '/cli/ffprobe'))
        self.assertEqual(json.loads(self.path.read_text())['ffmpeg_path'], '/json/ffmpeg')

    def test_half_media_tool_override_is_rejected_per_mechanism(self):
        self.path.write_text('{"ffmpeg_path": "/json/a"}')
        with self.assertRaisesRegex(ValueError, 'together'): self.m['Config'].load(str(self.path), strict=True)
        self.save(ffmpeg_path='/json/a', ffprobe_path='/json/b')
        with patch.dict(os.environ, XC_FFMPEG_PATH='/env/a'), self.assertRaisesRegex(ValueError, 'together'):
            self.m['Config'].load(str(self.path), strict=True)

    def test_invalid_environment_boolean_fails_clearly(self):
        self.save()
        with patch.dict(os.environ, XC_DIRECT_ENABLED='maybe'), self.assertRaisesRegex(ValueError, 'XC_DIRECT_ENABLED'):
            self.m['Config'].load(str(self.path), strict=True)

    def test_kernel_environment_overrides_json(self):
        self.m['Config']().write_to(self.path)
        with patch.dict(os.environ, XC_DIRECT_ENABLED='true'):
            self.assertTrue(self.m['Config'].load(str(self.path), strict=True).direct_enabled)

    def test_terminal_setup_keeps_defaults_unknown_fields_and_restart_copy(self):
        from xcstream.setup import SetupSession
        from xcstream.setup_tui import SetupApplication
        from prompt_toolkit.input import DummyInput
        from prompt_toolkit.output import DummyOutput
        cfg = self.save(available_tuners=7, standard_m3u_enabled=False)
        data = json.loads(self.path.read_text()); data['future'] = {'preserve': True}
        self.path.write_text(json.dumps(data))
        session = SetupSession(cfg, self.path, self.m['_validate_service_config'])
        session.validate_save(session.candidate)
        result = session.commit(session.candidate)
        self.assertEqual(result.available_tuners, 7); self.assertEqual(cfg.available_tuners, 7)
        self.assertEqual(json.loads(self.path.read_text())['future'], {'preserve': True})
        ui = SetupApplication(session, restart_notice=True, terminal_input=DummyInput(), terminal_output=DummyOutput())
        self.assertIn('Integration', ''.join(t for _, t in ui.body()))
        ui.screen.name = 'Setup Complete'
        self.assertIn('No running instance was restarted', ''.join(t for _, t in ui.body()))

    def test_terminal_setup_validates_before_atomic_save(self):
        from xcstream.setup import SetupSession
        cfg = self.save(standard_m3u_enabled=False); before = self.path.read_bytes()
        def invalid(candidate): raise ValueError('invalid candidate')
        session = SetupSession(cfg, self.path, invalid)
        with self.assertRaisesRegex(ValueError, 'invalid candidate'):
            session.validate_save(session.candidate)
        self.assertEqual(self.path.read_bytes(), before)

    def test_standard_m3u_requires_input_direct_does_not(self):
        cfg = self.m['Config']()
        with self.assertRaisesRegex(ValueError, 'Select a source for M3U or HDHomeRun integration'): self.m['_validate_service_config'](cfg)
        cfg.standard_m3u_enabled = False; cfg.direct_enabled = True; self.m['_validate_service_config'](cfg)
        cfg.standard_m3u_enabled = True; cfg.m3u_path = str(self.root / 'lineup.m3u'); Path(cfg.m3u_path).write_text('#EXTM3U\n')
        self.m['_validate_service_config'](cfg)

    def test_setup_urls_follow_integration_mode_without_irrelevant_m3u_endpoints(self):
        cfg = self.save()
        output = io.StringIO()
        with redirect_stdout(output): self.m['_print_media_server_urls'](cfg)
        self.assertIn('/dashboard', output.getvalue())
        self.assertIn('/direct', output.getvalue())
        self.assertNotIn('/playlist.m3u', output.getvalue())
        self.assertNotIn('/epg.xml', output.getvalue())
        cfg.standard_m3u_enabled = True; cfg.m3u_path = 'lineup.m3u'; cfg.m3u_host = 'xcstream.local'
        with redirect_stdout(output): self.m['_print_media_server_urls'](cfg)
        self.assertIn('http://xcstream.local:5005/playlist.m3u', output.getvalue())
        self.assertNotIn('/epg.xml', output.getvalue())
        cfg.xmltv_path = 'guide.xml'
        with redirect_stdout(output): self.m['_print_media_server_urls'](cfg)
        self.assertIn('/epg.xml', output.getvalue())


class ServicePreservationTests(unittest.TestCase):
    def test_server_close_cannot_join_long_lived_requests_before_media_stop(self):
        m = runpy.run_path(str(ENTRY), run_name='service_server_tests')
        server = m['_QuietServer']
        self.assertTrue(server.daemon_threads)
        self.assertFalse(server.block_on_close)

    def test_server_close_returns_before_owned_request_release(self):
        from http.server import BaseHTTPRequestHandler
        import socket
        m = runpy.run_path(str(ENTRY), run_name='service_close_order')
        entered, release, closed = threading.Event(), threading.Event(), threading.Event()
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                entered.set(); release.wait(5)
        server = m['_QuietServer'](('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=server.handle_request, daemon=True); worker.start()
        client = socket.create_connection(server.server_address, timeout=2)
        client.sendall(b'GET / HTTP/1.0\r\n\r\n')
        try:
            self.assertTrue(entered.wait(2))
            closer = threading.Thread(target=lambda: (server.server_close(), closed.set()), daemon=True)
            closer.start()
            self.assertTrue(closed.wait(.5), 'server_close joined a request before media retirement could release it')
            self.assertFalse(release.is_set())
        finally:
            release.set(); client.close(); worker.join(2); server.server_close()

    def test_web_configuration_runtime_is_completely_absent(self):
        source = ENTRY.read_text(); tree = ast.parse(source)
        names = {node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
        for name in ('_render_options_page', '_start_local_options_server', '_apply_option_updates', '_wait_in_setup_only_mode'):
            self.assertNotIn(name, names)
        for name in ('_OPTIONS_ACCESS_TOKEN', '_OPTIONS_SERVER', 'csrf_token', 'options_contract'):
            self.assertNotIn(name, source)
        self.assertFalse((ROOT / 'xcstream/options_contract.py').exists())


class ServiceDashboardTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.m = runpy.run_path(str(ENTRY), run_name='service_dashboard_tests')
        self.g = self.m['_render_dashboard'].__globals__
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.cfg = self.m['Config'](direct_enabled=True)
        self.stack.enter_context(patch.dict(self.g, CFG=self.cfg, _state=self.m['EmulatorState'](self.root, 5), BUFFER_DIR=self.root,
            UPSTREAM_LINEUP={}, CURRENT_EPG={}, _XMLTV_EPG={}, _current_program_cache={}))

    def test_standalone_header_without_retired_kernel_heading(self):
        standard = self.m['_render_dashboard']()
        self.assertIn('id="header-uptime"', standard)
        self.assertIn('XCstream v'+self.m['VERSION'], standard)
        self.assertIn('>TUNERS<', standard); self.assertNotIn('TUNERS (Kernel Media Server)', standard)
    def test_removed_chrome_and_nonoverlapping_one_second_polling(self):
        html = self.m['_render_dashboard']()
        for obsolete in ('class="footer"', 'refresh-time', 'refresh-dot', 'Updated', 'page-nav', '/admin/options', 'copy-control', '@keyframes'):
            self.assertNotIn(obsolete, html)
        self.assertIn('setInterval(poll,1000)', html)
        self.assertIn('if(pollPending)return;', html)
        self.assertIn('finally{clearTimeout(timer);pollPending=false;}', html)
        self.assertIn('Status is stale', html)

    def test_removed_options_routes_return_404_without_setup(self):
        handler = object.__new__(self.m['DashboardHandler']); handler.client_address = ('127.0.0.1', 1)
        handler._send_bytes = Mock(); handler._send_json = Mock()
        for path in ('/options', '/admin/options', '/api/options.json'):
            handler.path = path; handler.do_GET()
            self.assertEqual(handler._send_bytes.call_args.args[0], 404)
        handler.path = '/admin/options'; handler.do_POST()
        self.assertEqual(handler._send_bytes.call_args.args[0], 404)

    def test_uptime_is_muted_and_top_right(self):
        html = self.m['_render_dashboard']()
        self.assertIn('.titlebar{display:flex;', html)
        self.assertIn('justify-content:space-between', html)
        self.assertIn('.uptime{color:#c9d1d9;', html)


if __name__ == '__main__': unittest.main()
