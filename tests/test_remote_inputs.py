"""Offline HTTP provider/client contracts; never starts the production service."""
import ast
import hashlib
import http.client
import io
import queue
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import socket
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch

from xcstream import input_sources as inputs
from xcstream.setup import terminal_setup, validate_input_file

ROOT = Path(__file__).resolve().parents[1]
MEDIA = bytes(range(256)) * 4096
GUIDE = b'<tv><channel id="c"/><programme channel="c" start="20261104010000 +0000" stop="20261104020000 +0000"><title>Show</title></programme></tv>'


class RemoteInputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = runpy.run_path(str(ROOT/'xcstream_main.py'), run_name='remote_input_tests')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.requests = []
        self.broken = False
        owner = self
        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_HEAD(self): self.do_GET()
            def do_GET(self):
                p = urlsplit(self.path); q = parse_qs(p.query)
                owner.requests.append((p.path, q, dict(self.headers)))
                if owner.broken:
                    self.send_response(500); self.end_headers(); return
                if p.path == '/live/account/password/42.ts':
                    self.send_response(200);self.send_header('Content-Type','video/mp2t');self.end_headers()
                    try:self.wfile.write(owner.media)
                    except (BrokenPipeError,ConnectionResetError):pass
                    return
                if p.path == '/redirect':
                    self.send_response(302); self.send_header('Location', '/lineup'); self.end_headers(); return
                if p.path == '/private-redirect':
                    self.send_response(302); self.send_header('Location', 'http://localhost:'+str(owner.provider.server_port)+'/lineup'); self.end_headers(); return
                if p.path == '/oversize':
                    self.send_response(200); self.send_header('Content-Length', str(inputs.MAX_INPUT+1)); self.end_headers(); return
                if p.path == '/lineup': data=b'#EXTM3U\n#EXTINF:-1 tvg-id="c",Channel\nhttp://example.invalid/live.ts\n'
                elif p.path == '/bad': data=b'not a playlist'
                elif p.path in ('/guide','/xmltv.php'): data=GUIDE
                elif p.path == '/player_api.php':
                    action=q.get('action',[''])[0]
                    data = {
                        '': {'user_info': {'auth':int(q.get('password')==['password']),'status':'Active'}, 'server_info': {'url':'private.provider'}},
                        'get_live_streams': [{'stream_id':42,'name':'Channel','epg_channel_id':'c','category_id':'1','direct_source':'secret'}],
                        'get_live_categories':[{'category_id':'1','category_name':'Live','parent_id':0}],
                        'get_vod_categories':[{'category_id':'2','category_name':'Films','parent_id':0}],
                        'get_series_categories':[{'category_id':'3','category_name':'Series','parent_id':0}],
                        'get_vod_streams':[{'stream_id':7,'container_extension':'mkv','name':'Film','direct_source':'secret'}],
                        'get_series':[{'series_id':8,'name':'Series'}],
                        'get_vod_info':{'info':{},'movie_data':{'stream_id':7,'container_extension':'mkv','direct_source':'secret'}},
                        'get_series_info':{'info':{'name':'Series'},'seasons':[], 'episodes':{'1':[{'id':'9','container_extension':'mp4','title':'Episode','direct_source':'secret'}]}},
                        'get_short_epg':{'epg_listings':[]},
                        'get_simple_data_table':{'epg_listings':[]},
                    }.get(action, {})
                    data=json.dumps(data).encode()
                else:self.send_response(404);self.end_headers();return
                self.send_response(200);self.send_header('Content-Length',str(len(data)));self.end_headers()
                if self.command!='HEAD':self.wfile.write(data)
        self.provider = self.server(Provider)
        self.blocked=threading.Event();self.unblock=threading.Event()
        self.addCleanup(self.unblock.set)
        self.url='http://127.0.0.1:'+str(self.provider.server_port)
        self.cfg=self.m['Config'](xtream_server=self.url,xtream_username='account',xtream_password='password',buffer_dir=str(self.root))

    def server(self, handler):
        server=ThreadingHTTPServer(('127.0.0.1',0),handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(lambda:(server.shutdown(),server.server_close(),thread.join(2)))
        return server



    def test_remote_m3u_xml_and_local_inputs(self):
        self.cfg.xtream_server='';self.cfg.m3u_path=self.url+'/lineup';self.cfg.xmltv_path=self.url+'/guide'
        for kind,value in [('m3u',self.cfg.m3u_path),('xml',self.cfg.xmltv_path)]:
            key='m3u_path' if kind=='m3u' else 'xmltv_path'
            validate_input_file(value,key)
            path=inputs.resolve_input(self.cfg,kind,self.root,lambda p:validate_input_file(str(p),key))
            self.assertTrue(path.exists()); self.assertEqual(path.stat().st_mode&0o077,0)
            setattr(self.cfg,key,str(path));self.assertEqual(inputs.resolve_input(self.cfg,kind,self.root,Mock()),path)

    def test_last_good_survives_http_and_validation_errors_and_restart(self):
        self.cfg.xtream_server='';self.cfg.m3u_path=self.url+'/lineup'
        validate=lambda p:validate_input_file(str(p),'m3u_path')
        path=inputs.resolve_input(self.cfg,'m3u',self.root,validate);original=path.read_bytes()
        self.broken=True;warn=Mock()
        self.assertEqual(inputs.resolve_input(self.cfg,'m3u',self.root,validate,warn).read_bytes(),original)
        warn.assert_called_once();self.assertNotIn('password',str(warn.call_args))
        with patch.object(inputs,'download',return_value=b'bad'):
            self.assertEqual(inputs.resolve_input(self.cfg,'m3u',self.root,validate).read_bytes(),original)
        self.assertEqual(list(path.parent.glob('*.tmp')),[])

    def test_invalid_remote_without_cache_fails(self):
        self.cfg.xtream_server='';self.cfg.m3u_path=self.url+'/bad'
        with self.assertRaises(ValueError):inputs.resolve_input(self.cfg,'m3u',self.root,lambda p:validate_input_file(str(p),'m3u_path'))

    def test_redirect_limit_size_limit_and_url_safety(self):
        self.assertTrue(inputs.download(self.url+'/redirect').startswith(b'#EXTM3U'))
        with self.assertRaises(ValueError):inputs.download(self.url+'/oversize')
        with self.assertRaises(ValueError):inputs.download(self.url+'/lineup',limit=4)
        with self.assertRaisesRegex(ValueError,'Unsafe upstream redirect'):inputs.download(self.url+'/private-redirect')
        for value in ['file:///etc/passwd','ftp://host/x','http://u:p@host/x','https://host/x#secret','http://host/\nheader']:
            with self.subTest(value=value),self.assertRaises(ValueError):inputs.checked_url(value)

    def test_live_normalization_and_optional_provider_epg(self):
        path=inputs.resolve_input(self.cfg,'m3u',self.root,lambda p:self.assertTrue(self.m['load_m3u'](str(p))))
        lineup=self.m['load_m3u'](str(path));self.assertEqual(list(lineup),['xc-42'])
        self.assertEqual(lineup['xc-42']['url'],self.url+'/live/account/password/42.ts')
        self.assertIsNone(inputs.resolve_input(self.cfg,'xml',self.root,Mock()))
        self.cfg.xtream_epg_enabled=True
        self.assertEqual(inputs.resolve_input(self.cfg,'xml',self.root,lambda p:self.m['EPGEngine']._canonical_guide(p)).read_bytes(),GUIDE)






    def test_timeout_fetch_capacity_and_malformed_catalog_preserve_good_input(self):
        with patch.object(inputs,'open_http',side_effect=TimeoutError):
            with self.assertRaisesRegex(ValueError,'timed out'):inputs.download(self.url+'/lineup')
        for _ in range(4):self.assertTrue(inputs.FETCH_SLOTS.acquire(False))
        try:
            with self.assertRaisesRegex(ValueError,'capacity'):inputs.download(self.url+'/lineup')
        finally:
            for _ in range(4):inputs.FETCH_SLOTS.release()
        path=inputs.resolve_input(self.cfg,'m3u',self.root,lambda p:self.assertTrue(self.m['load_m3u'](str(p))))
        before=path.read_bytes()
        with patch.object(inputs,'xtream_api',side_effect=[{'user_info':{'auth':1}},[None]]):
            self.assertEqual(inputs.resolve_input(self.cfg,'m3u',self.root,Mock()).read_bytes(),before)


    def test_existing_refresh_loop_updates_remote_lineup_and_preserves_invalid_guide(self):
        cfg=self.m['Config'](m3u_path=self.url+'/lineup',xmltv_path=self.url+'/guide')
        engine=self.m['EPGEngine'];g=engine.refresh_cache_loop.__globals__
        app=Mock();app.shutdown_event.is_set.return_value=False;app.wait.side_effect=[False,True]
        def source(kind,refresh_failure=None,*,diagnostics=None):
            if kind=='xml' and self.broken:raise ValueError('Invalid provider input')
            path=self.root/('lineup.m3u' if kind=='m3u' else 'guide.xml')
            path.write_bytes(inputs.download(cfg.m3u_path if kind=='m3u' else cfg.xmltv_path))
            return path
        with patch.dict(g,CFG=cfg,APP=app,APP_DATA_DIR=self.root,UPSTREAM_LINEUP={},
                _resolve_provider_input=source,wait_for_file_settle=Mock(return_value=True),
                generate_and_write_xcstream_m3u=Mock(),log=Mock()):
            engine.refresh_cache_loop()
            self.assertEqual(len(g['UPSTREAM_LINEUP']),1)
            self.assertIn(b'<title>Show</title>',g['_PUBLISHED_XMLTV'])
            old=g['_PUBLISHED_XMLTV'];app.wait.side_effect=[True]
            with patch.dict(g,_resolve_provider_input=Mock(side_effect=ValueError('Invalid provider input'))):
                engine.refresh_cache_loop()
            self.assertEqual(g['_PUBLISHED_XMLTV'],old)


    def test_config_urls_credentials_env_and_existing_json_migration(self):
        path=self.root/'config.json';path.write_text('{"direct_enabled":true}')
        with patch.dict(os.environ,{},clear=True):old=self.m['Config'].load(path,strict=True)
        self.assertEqual(old.xtream_server,'');self.assertFalse(old.xtream_epg_enabled)
        self.cfg.write_to(path)
        with patch.dict(os.environ,{'XC_XTREAM_USERNAME':'overridden'},clear=True):loaded=self.m['Config'].load(path,strict=True)
        self.assertEqual(loaded.xtream_server,self.url);self.assertEqual(loaded.xtream_username,'overridden')
        self.cfg.xtream_server='';self.cfg.m3u_path=self.url+'/lineup?token=secret';self.cfg.write_to(path)
        with patch.dict(os.environ,{},clear=True):loaded=self.m['Config'].load(path,strict=True)
        self.assertEqual(loaded.m3u_path,self.cfg.m3u_path)




    def test_headless_xtream_env_bootstrap_does_not_prompt(self):
        load=self.m['_load_launch_config'];g=load.__globals__
        args=SimpleNamespace(config=None,headless=True,setup=False)
        env={'XC_XTREAM_SERVER':self.url,'XC_XTREAM_USERNAME':'account','XC_XTREAM_PASSWORD':'password'}
        with patch.dict(os.environ,env,clear=True),patch.dict(g,_select_config_path=Mock(return_value=self.root/'absent.json'),_qualify_setup_media_tools=Mock(),terminal_setup=Mock(side_effect=AssertionError('prompted'))):
            cfg,exit_=load(args,interactive=False)
        self.assertEqual(cfg.xtream_server,self.url);self.assertFalse(exit_)

    @patch('xcstream.input_sources.SOURCE_INTERVAL', 0)  # each cycle downloads
    def test_wrong_credentials_do_not_exit_or_replace_cached_lineup(self):
        load=self.m['_load_initial_lineup'];logger=Mock()
        with patch.dict(load.__globals__,CFG=self.cfg,APP_DATA_DIR=self.root,log=logger):
            self.cfg.xtream_password='wrong-password'
            path=self.root/'saved.json'
            self.cfg.write_to(path)
            args=SimpleNamespace(config=str(path),headless=True,setup=False)
            with patch.dict(load.__globals__,_qualify_setup_media_tools=Mock(),
                            terminal_setup=Mock(side_effect=AssertionError('unexpected setup'))):
                saved,exiting=self.m['_load_launch_config'](args,interactive=False)
            self.assertFalse(exiting)
            self.assertEqual(saved.xtream_password,self.cfg.xtream_password)
            self.assertFalse(self.requests)
            self.assertEqual(load(),{})
            self.assertIn('Authentication denied',logger.call_args.args[0])
            self.assertNotIn('wrong-password',str(logger.call_args))
            self.assertEqual(len(self.requests),1)
            self.cfg.xtream_password='password'
            good=load()
            self.assertIn('xc-42',good)
            with patch.object(inputs,'download',return_value=b'{"user_info":{"auth":0}}'):
                self.assertEqual(load(),good)
            self.assertIn('keeping previous lineup',logger.call_args.args[0])
            self.broken=True
            self.assertEqual(load(),good)
            self.assertIn('Provider unavailable',logger.call_args.args[0])

    @patch('xcstream.input_sources.SOURCE_INTERVAL', 0)  # each cycle downloads
    def test_offline_start_services_scheduled_reacquisition_and_real_watch(self):
        m=self.m;g=m['_load_initial_lineup'].__globals__
        from xcstream.media_tools import discover_pair
        self.cfg.ffmpeg_path, self.cfg.ffprobe_path = discover_pair(ROOT)
        self.media=subprocess.run([self.cfg.runtime_ffmpeg_path,'-nostdin','-v','error',
            '-f','lavfi','-i','testsrc2=size=320x180:rate=25','-f','lavfi','-i','sine=sample_rate=48000',
            '-t','8','-c:v','libx264','-preset','ultrafast','-bf','0','-g','25',
            '-c:a','aac','-f','mpegts','pipe:1'],capture_output=True,check=True,timeout=30).stdout
        proxy=self.server(m['XCstreamProxyHandler']);web=self.server(m['DashboardHandler'])
        cfg=self.cfg;cfg.live_source='xtream';cfg.epg_source='none';cfg.available_tuners=1
        cfg.m3u_host='127.0.0.1';cfg.proxy_port=proxy.server_port;cfg.dashboard_port=web.server_port
        cfg.use_ramdisk=False;cfg.min_serve_bytes=65536;cfg.file_settle_secs=0
        state=m['EmulatorState'](self.root,1);app=m['XCstreamApp']();logs=queue.Queue()
        def get(service,path,status=200,size=None):
            conn=http.client.HTTPConnection('127.0.0.1',service.server_port,timeout=12)
            try:
                conn.request('GET',path)
                with conn.getresponse() as response:
                    self.assertEqual(response.status,status)
                    return response.read(size)
            finally:conn.close()
        with patch.dict(g,CFG=cfg,APP=app,APP_DATA_DIR=self.root,BUFFER_DIR=self.root,
                        _state=state,LOG_QUEUE=logs,UPSTREAM_LINEUP={},CURRENT_EPG={},_XMLTV_EPG={},
                        _current_program_cache={},PROXY_SEMAPHORE=threading.BoundedSemaphore(3)):
            try:
                with patch.object(inputs.socket,'getaddrinfo',side_effect=socket.gaierror()):
                    g['UPSTREAM_LINEUP']=m['_load_initial_lineup']()
                self.assertEqual(g['UPSTREAM_LINEUP'],{})
                m['generate_and_write_xcstream_m3u']()
                hud=io.StringIO()
                with patch('sys.stdout',hud),patch.object(hud,'isatty',return_value=True),patch.object(app,'wait',return_value=True):
                    m['terminal_hud_loop']()
                self.assertIn('IDLE',hud.getvalue())
                self.assertIn(b'XCstream',get(web,'/dashboard'))
                self.assertIn(b'IDLE',get(web,'/api/status.json'))
                self.assertNotIn(b'/watch/',get(proxy,'/playlist.m3u'))
                get(proxy,'/watch/xc-42',404)
                self.assertEqual(state.sessions_total,0)
                polls=[]
                def scheduled_wait(delay):
                    if delay==cfg.epg_poll_interval:polls.append(len(self.requests))
                    return len(polls)>=2
                with patch.object(app,'wait',side_effect=scheduled_wait):
                    m['EPGEngine'].refresh_cache_loop()
                self.assertEqual(polls,[0,2])
                self.assertIn(b'/watch/xc-42',get(proxy,'/playlist.m3u'))
                self.assertIn(b'Channel',get(web,'/playlist.m3u'))
                self.assertEqual(len(self.requests),2)  # no stream probes
                capture=get(proxy,'/watch/xc-42',size=188*1000)
                self.assertEqual(len(capture),188*1000)
                self.assertEqual(capture[::188],b'G'*1000)
                self.assertEqual(state.sessions_total,1)
                self.assertNotIn('/account/password/',str(list(logs.queue))+str(list(state.log_history)))
            finally:
                m['Engine'].stop_stream('T1')
                app.request_shutdown();app.join_workers(5)

if __name__=='__main__':unittest.main()
