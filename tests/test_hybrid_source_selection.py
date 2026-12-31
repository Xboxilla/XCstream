"""Priority-zero hybrid input regression tests; no external provider or service."""
import runpy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from xcstream import input_sources as sources

ROOT = Path(__file__).resolve().parents[1]


class HybridSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = runpy.run_path(str(ROOT/'xcstream_main.py'), run_name='hybrid_source_tests')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.playlist = self.root/'live.m3u'
        self.playlist.write_text('#EXTM3U\n#EXTINF:-1 tvg-id="boss",Curated\nhttp://example.invalid/live\n')
        self.cfg = self.m['Config'](xtream_server='https://example.invalid',
            xtream_username='private-user', xtream_password='private-secret')

    def test_curated_local_input_never_requests_provider_live(self):
        self.cfg.m3u_path = str(self.playlist)
        sources.validate_xtream(self.cfg)
        with patch.object(sources,'live_playlist',side_effect=AssertionError('provider live fetched')):
            self.assertEqual(sources.resolve_input(self.cfg,'m3u',self.root,Mock()),self.playlist)

    def test_curated_remote_uses_only_selected_m3u_url(self):
        self.cfg.m3u_path = 'https://boss.example/curated.m3u'
        with patch.object(sources,'download',return_value=self.playlist.read_bytes()) as download, patch.object(sources,'live_playlist',side_effect=AssertionError):
            result=sources.resolve_input(self.cfg,'m3u',self.root,Mock())
        download.assert_called_once_with(self.cfg.m3u_path, limit=None)
        self.assertEqual(result.read_bytes(),self.playlist.read_bytes())

    def test_direct_only_and_explicit_none_never_fetch_catalog(self):
        for cfg in (self.m['Config'](direct_enabled=True), self.cfg):
            cfg.live_source='none'
            with patch.object(sources,'live_playlist',side_effect=AssertionError):
                self.assertFalse(sources.has_lineup(cfg))
                self.assertIsNone(sources.resolve_input(cfg,'m3u',self.root,Mock()))

    def test_curated_guide_wins_over_enabled_provider_guide(self):
        guide=self.root/'guide.xml';guide.write_text('<tv/>')
        self.cfg.xmltv_path=str(guide);self.cfg.xtream_epg_enabled=True
        with patch.object(sources,'download',side_effect=AssertionError):
            self.assertEqual(sources.resolve_input(self.cfg,'xml',self.root,Mock()),guide)

    @patch.object(sources, 'authenticate_xtream')
    def test_legacy_xtream_keeps_live_source_and_lkg(self, _auth):
        self.assertEqual(sources.live_source(self.cfg),'xtream')
        with patch.object(sources,'live_playlist',return_value=self.playlist.read_bytes()):
            good=sources.resolve_input(self.cfg,'m3u',self.root,Mock())
        with patch.object(sources,'live_playlist',side_effect=ValueError('provider unavailable')):
            self.assertEqual(sources.resolve_input(self.cfg,'m3u',self.root,Mock()).read_bytes(),good.read_bytes())

    def test_first_load_404_stays_online_without_secret(self):
        load=self.m['_load_initial_lineup'];g=load.__globals__;logger=Mock()
        with patch.dict(g,CFG=self.cfg,APP_DATA_DIR=self.root,log=logger), patch.object(sources,'download',side_effect=ValueError('HTTP 404 private-secret')):
            self.assertEqual(load(),{})
        self.assertIn('retrying',str(logger.call_args))
        self.assertNotIn('private-secret',str(logger.call_args))

    def test_legacy_configs_and_explicit_source_save_reload(self):
        for m3u,direct,expected in ((str(self.playlist),False,'m3u'),('',True,'none'),(str(self.playlist),True,'m3u')):
            path=self.root/'config.json'
            import json
            path.write_text(json.dumps(dict(m3u_path=m3u,direct_enabled=direct)))
            cfg=self.m['Config'].load(path,strict=True,environment=False)
            self.assertEqual(sources.live_source(cfg),expected)
            cfg.live_source='none';cfg.write_to(path)
            self.assertEqual(self.m['Config'].load(path,strict=True,environment=False).live_source,'none')

    def test_invalid_selection_and_missing_selected_inputs_fail_clearly(self):
        for selected,server in (('m3u',self.cfg.xtream_server),('xtream',''),('bad',self.cfg.xtream_server)):
            self.cfg.live_source=selected;self.cfg.xtream_server=server
            with self.assertRaises(ValueError):sources.resolve_input(self.cfg,'m3u',self.root,Mock())

    def test_initial_curated_loader_accepts_valid_and_retries_empty_or_missing(self):
        load=self.m['_load_initial_lineup'];g=load.__globals__
        self.cfg.live_source='m3u';self.cfg.m3u_path=str(self.playlist)
        self.cfg.vod_enabled=self.cfg.series_enabled=True
        with patch.dict(g,CFG=self.cfg,APP_DATA_DIR=self.root,log=Mock()), patch.object(sources,'live_playlist',side_effect=AssertionError):
            self.assertEqual(next(iter(load().values()))['name'],'Curated')
            self.playlist.write_text('#EXTM3U\n')
            for missing in (False,True):
                if missing:self.playlist.unlink()
                self.assertEqual(load(),{})


if __name__=='__main__':unittest.main()
