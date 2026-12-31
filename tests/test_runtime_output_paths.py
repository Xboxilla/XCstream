"""Generated publications belong to persistent application data, never config."""
import ast
import io
import json
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / 'xcstream_main.py'
RETIRED = ('xcstream_m3u_path', 'xcstream_xml_path')


class RuntimeOutputPathsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = runpy.run_path(str(ENTRY), run_name='runtime_output_tests')
        cls.g = cls.m['_init_ramdisk'].__globals__

    def test_legacy_keys_load_and_are_stripped_only_on_save(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'XCstream.json'
            data = {key: '/obsolete/Desktop/output' for key in RETIRED}
            data.update(m3u_path='/provider/lineup.m3u', xmltv_path='/provider/guide.xml', future_key=42)
            path.write_text(json.dumps(data))
            with patch.dict(os.environ, {}, clear=True):
                cfg = self.m['Config'].load(str(path))
            self.assertEqual(json.loads(path.read_text()), data)
            for key in RETIRED:
                self.assertFalse(hasattr(cfg, key))
            cfg.write_to(path, preserve_unknown=True)
            saved = json.loads(path.read_text())
            for key in RETIRED:
                self.assertNotIn(key, saved)
            for key in ('m3u_path', 'xmltv_path', 'future_key'):
                self.assertEqual(saved[key], data[key])

    def test_fresh_config_and_retired_environment_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'XCstream.json'
            self.m['Config']().write_to(path)
            with patch.dict(os.environ, {'XC_M3U':'/obsolete.m3u', 'XC_XML':'/obsolete.xml',
                                         'XC_M3U_PATH':'/input.m3u', 'XC_XML_PATH':'/input.xml'}, clear=True):
                cfg = self.m['Config'].load(str(path))
            for key in RETIRED:
                self.assertNotIn(key, json.loads(path.read_text()))
                self.assertFalse(hasattr(cfg, key))
            self.assertEqual(cfg.m3u_path, '/input.m3u')
            self.assertEqual(cfg.xmltv_path, '/input.xml')

    def _publication_case(self, ram):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ram_root = root / 'ram'; ram_root.mkdir()
            source = root / 'provider.xml'
            source.write_text('<tv><channel id="7"/><programme channel="7" start="20990101000000 +0000" stop="20990101010000 +0000"><title>Programme</title></programme></tv>')
            original = source.read_bytes()
            cfg = self.m['Config'](buffer_dir=str(root/'disk'), use_ramdisk=ram,
                                   xmltv_path=str(source))
            for key in RETIRED:
                self.assertFalse(hasattr(cfg, key))  # Never exercise legacy Desktop destinations.
            app = Mock(); app.shutdown_event.is_set.return_value = False
            app.wait.return_value = True
            with patch.dict(self.g, CFG=cfg, APP=app, BUFFER_DIR=root/'uninitialized', APP_DATA_DIR=root/'assets',
                            UPSTREAM_LINEUP={'7':{'name':'Channel','tvg_id':'7'}}, CURRENT_EPG={},
                            _PUBLISHED_XMLTV=b'', _current_program_cache={}, log=Mock(),
                            _reclaim_orphan_ramdisk_storage=Mock(), _create_ramdisk_macos=Mock(return_value=str(ram_root)),
                            _macos_mount_device=Mock(return_value='/dev/test-only'),
                            _write_ramdisk_owner_marker=Mock(),
                            wait_for_file_settle=Mock(return_value=True), get_public_host=Mock(return_value='127.0.0.1'),
                            _refresh_hdhomerun_projection=Mock()), \
                 patch.object(self.m['Platform'], 'IS_MACOS', True), \
                 patch.object(self.m['os'], 'replace', wraps=os.replace) as replace:
                self.m['_init_ramdisk']()
                target = ram_root if ram else root/'disk'
                self.assertEqual(self.g['BUFFER_DIR'], target)
                buffer_target = target
                target = root/'assets'
                for iteration in range(2):
                    self.g['UPSTREAM_LINEUP']['7']['name'] = f'Channel {iteration}'
                    self.m['generate_and_write_xcstream_m3u']()
                    self.m['EPGEngine'].refresh_cache_loop()
                    self.assertIn(f'Channel {iteration}', (target/'XCstream.m3u').read_text())
                    self.assertEqual((target/'XCstream.xml').read_bytes(), self.g['_PUBLISHED_XMLTV'])
                self.assertEqual(replace.call_count, 4)
                self.assertFalse((buffer_target/'XCstream.m3u').exists())
                self.assertFalse((buffer_target/'XCstream.xml').exists())
                for call in replace.call_args_list:
                    temporary, destination = map(Path, call.args)
                    self.assertEqual(temporary.parent, target)
                    self.assertEqual(destination.parent, target)
                    self.assertNotEqual(temporary, destination)
                    self.assertFalse(temporary.exists())
                self.assertEqual(source.read_bytes(), original)
                for route, filename in (('/playlist.m3u','XCstream.m3u'),('/m3u','XCstream.m3u'),('/epg.xml','XCstream.xml')):
                    handler = object.__new__(self.m['DashboardHandler'])
                    handler.path = route; handler._send_bytes = Mock()
                    handler.do_GET()
                    self.assertEqual(handler._send_bytes.call_args.args[:2], (200, (target/filename).read_bytes()))
                proxy = object.__new__(self.m['XCstreamProxyHandler'])
                proxy.send_response = Mock(); proxy.send_header = Mock(); proxy.end_headers = Mock()
                proxy.command = 'GET'; proxy.wfile = io.BytesIO()
                proxy._serve_playlist()
                proxy.send_response.assert_called_once_with(200)
                self.assertEqual(proxy.wfile.getvalue(), (target/'XCstream.m3u').read_bytes())
                # Failed replacement must retain the prior publications and RAM snapshot.
                playlist = (target/'XCstream.m3u').read_bytes()
                guide = (target/'XCstream.xml').read_bytes()
                self.g['UPSTREAM_LINEUP']['7']['name'] = 'Not committed'
                source.write_text(source.read_text().replace('Programme', 'Not committed'))
                with patch.object(self.m['os'], 'replace', side_effect=OSError('injected replacement failure')):
                    self.m['generate_and_write_xcstream_m3u']()
                    self.m['EPGEngine'].refresh_cache_loop()
                self.assertEqual((target/'XCstream.m3u').read_bytes(), playlist)
                self.assertEqual((target/'XCstream.xml').read_bytes(), guide)
                self.assertEqual(self.g['_PUBLISHED_XMLTV'], guide)

    def test_ram_provisioning_publishes_refreshes_and_serves_from_persistent_assets(self):
        # Provisioning is stubbed: never mount/detach real host storage in tests.
        self._publication_case(True)

    def test_disk_provisioning_publishes_refreshes_and_serves_from_persistent_assets(self):
        self._publication_case(False)

    def test_same_refresh_worker_replaces_both_publications_after_input_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); output = root/'assets'; output.mkdir()
            lineup = root/'provider.m3u'; guide = root/'provider.xml'
            def update(title):
                lineup.write_text(f'#EXTM3U\n#EXTINF:-1 tvg-id="7" tvg-chno="7",{title}\nhttp://example.invalid/source\n')
                guide.write_text(f'<tv><channel id="7"/><programme channel="7" start="20990101000000 +0000" stop="20990101010000 +0000"><title>{title}</title></programme></tv>')
            update('First')
            cfg = self.m['Config'](m3u_path=str(lineup), xmltv_path=str(guide))
            app = Mock(); app.shutdown_event.is_set.return_value = False
            def next_poll(_interval):
                if app.wait.call_count == 1:
                    self.assertIn('First', (output/'XCstream.m3u').read_text())
                    self.assertIn('First', (output/'XCstream.xml').read_text())
                    update('Second updated')
                    return False
                return True
            app.wait.side_effect = next_poll
            with patch.dict(self.g, CFG=cfg, APP=app, BUFFER_DIR=root/"buffer", APP_DATA_DIR=output, UPSTREAM_LINEUP={},
                            CURRENT_EPG={}, _PUBLISHED_XMLTV=b'', _current_program_cache={},
                            log=Mock(), wait_for_file_settle=Mock(return_value=True),
                            get_public_host=Mock(return_value='127.0.0.1'), _refresh_hdhomerun_projection=Mock()):
                self.m['EPGEngine'].refresh_cache_loop()
                self.assertEqual(app.wait.call_count, 2)
                self.assertIn('Second updated', (output/'XCstream.m3u').read_text())
                self.assertIn('Second updated', (output/'XCstream.xml').read_text())

    def test_invalid_ring_storage_blocks_startup_even_if_ram_provisioning_fails(self):
        tree = ast.parse(ENTRY.read_text())
        main = tree.body[-1]
        gate = next(node for node in main.body if isinstance(node, ast.Try)
                    and any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                            and n.func.id == '_init_ramdisk' for n in ast.walk(node)))
        with tempfile.TemporaryDirectory() as directory:
            bad = Path(directory)/'file'; bad.write_text('untouched')
            for ram in (False, True):
                cfg = self.m['Config'](buffer_dir=str(bad), use_ramdisk=ram)
                stop = Mock(side_effect=SystemExit)
                with patch.dict(self.g, CFG=cfg, _reclaim_orphan_ramdisk_storage=Mock(),
                                _create_ramdisk_macos=Mock(return_value=None)), \
                     patch.object(self.m['Platform'], 'IS_MACOS', True):
                    scope = dict(self.g, _wait_in_setup_only_mode=stop, print=Mock())
                    # Execute the actual startup gate; it must never return to engine startup.
                    with self.assertRaises(SystemExit):
                        exec(compile(ast.Module(body=[gate], type_ignores=[]), str(ENTRY), 'exec'), scope)
                    stop.assert_not_called()
            self.assertEqual(bad.read_text(), 'untouched')
