"""Startup endpoint discovery is conditional and disk-only, never HUD output."""
import ast
from contextlib import redirect_stderr, redirect_stdout
import io
import importlib.util
from pathlib import Path
import queue
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / 'xcstream_main.py'


class StartupEndpointLoggingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = runpy.run_path(str(ENTRY), run_name='endpoint_logging_tests')
        tree = ast.parse(ENTRY.read_text())
        entry = tree.body[-1]
        start = next(i for i, node in enumerate(entry.body)
                     if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'm3u_host'
                                                              for t in node.targets))
        stop = next(i for i in range(start, len(entry.body)) if isinstance(entry.body[i], ast.While))
        cls.code = compile(ast.Module(body=entry.body[start:stop], type_ignores=[]), str(ENTRY), 'exec')

    def render(self, direct, m3u, xmltv, *, real_log=False):
        cfg = self.m['Config'](direct_enabled=direct, m3u_path='lineup.m3u' if m3u else '',
            xmltv_path='guide.xml' if xmltv else '', proxy_port=5004, dashboard_port=5005)
        output = io.StringIO(); sink = queue.Queue(); logger = Mock()
        g = self.m['log'].__globals__
        with patch.dict(g, CFG=cfg, LOG_QUEUE=sink, _state=None), redirect_stdout(output), redirect_stderr(output):
            exec(self.code, dict(_links_lead_here=True, has_lineup=g["has_lineup"], has_guide=g["has_guide"], CFG=cfg, log=self.m['log'] if real_log else logger,
                                 get_public_host=lambda:'127.0.0.1'))
        return logger, sink, output.getvalue()

    def test_exact_conditional_endpoint_matrix_and_disk_only_flags(self):
        for direct in (False, True):
            for m3u in (False, True):
                for xmltv in (False, True):
                    with self.subTest(direct=direct, m3u=m3u, xmltv=xmltv):
                        logger, _, output = self.render(direct, m3u, xmltv)
                        expected = ['Proxy     → http://127.0.0.1:5004',
                                    'Dashboard → http://127.0.0.1:5005/dashboard']
                        self.assertFalse(any('/kms' in call.args[0] for call in logger.call_args_list))
                        if m3u: expected.append('M3U       → http://127.0.0.1:5005/playlist.m3u')
                        if xmltv: expected.append('EPG XML   → http://127.0.0.1:5005/epg.xml')
                        self.assertEqual([call.args for call in logger.call_args_list], [(msg, 'NOTE') for msg in expected])
                        self.assertTrue(all(call.kwargs == dict(hud_silent=True, xcstream_owned_endpoint=True)
                                            for call in logger.call_args_list))
                        self.assertEqual(output, '')

    def test_real_logging_queues_only_disk_entries_without_recent_events_or_printing(self):
        _, sink, output = self.render(True, True, True, real_log=True)
        self.assertEqual(output, '')
        self.assertEqual(sink.qsize(), 4)
        self.assertEqual([sink.get_nowait()[1].split('→')[0].strip() for _ in range(4)],
                         ['Proxy', 'Dashboard', 'M3U', 'EPG XML'])

    def test_setup_qualification_resolves_relative_binary_before_changing_working_directory(self):
        spec = importlib.util.spec_from_file_location('setup_path_fixture', ROOT / 'validation/qualify_terminal_setup.py')
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        binary = Path('artifacts/linux-amd64/XCstream-0.9.8-beta-linux-amd64')
        child = Mock(); child.poll.return_value = 0
        with tempfile.TemporaryDirectory() as directory, patch.object(module, 'port', side_effect=[5004, 5005]), \
                patch.object(module.subprocess, 'Popen', return_value=child) as launch:
            session = module.Session(Path(directory), binary)
            try:
                self.assertEqual(launch.call_args.args[0][0], str(binary.resolve()))
                self.assertEqual(launch.call_args.kwargs['cwd'], Path(directory))
            finally: session.close()


if __name__ == '__main__': unittest.main()
