"""Bounded transport/startup regressions; synthetic local inputs only."""
import io
import socket
import ssl
import threading
import time
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock,patch

import test_setup_fullscreen as base
from xcstream import input_sources as inputs

A=b'#EXTM3U\n#EXTINF:-1 tvg-id="a",Fixture A\nhttp://fixture.invalid/a\n'
B=b'#EXTM3U\n#EXTINF:-1 tvg-id="b",Fixture B\nhttp://fixture.invalid/b\n'


class Transport(base.Fixture,unittest.TestCase):
    def setUp(self):
        super().setUp();self.requests=[];self.header_delay=0;self.body_delay=0;self.mode='normal'
        self.headers_received=threading.Event();self.closed=threading.Event();owner=self
        class Handler(BaseHTTPRequestHandler):
            protocol_version='HTTP/1.1'
            def log_message(*args):pass
            def do_GET(h):
                owner.requests.append(h.path);owner.headers_received.set()
                try:
                    time.sleep(owner.header_delay)
                    if owner.mode=='redirect':
                        h.send_response(302);h.send_header('Location','/fixture');h.send_header('Content-Length','0');h.end_headers();return
                    h.send_response(200);h.send_header('Connection','close')
                    if owner.mode=='chunked':h.send_header('Transfer-Encoding','chunked')
                    else:h.send_header('Content-Length',str(len(A)+(20 if owner.mode=='short' else 0)))
                    h.end_headers();h.wfile.flush();time.sleep(owner.body_delay)
                    h.wfile.write((f'{len(A):x}\r\n'.encode()+A+b'\r\n') if owner.mode=='chunked' else A)
                except (BrokenPipeError,ConnectionResetError):pass
                finally:h.close_connection=True;owner.closed.set()
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.thread=threading.Thread(target=self.server.serve_forever);self.thread.start()
        self.addCleanup(self.cleanup)
        self.url=f'http://127.0.0.1:{self.server.server_port}/input?username=synthetic&password=secret&output=ts'

    def cleanup(self):
        self.server.shutdown();self.server.server_close();self.thread.join(2)
        self.assertFalse(any(t.name=='input-header-wait' for t in threading.enumerate()))

    def test_header_delay_uses_total_budget_body_retains_idle_limit(self):
        self.header_delay=.25
        with patch.object(inputs,'TIMEOUT',.1),patch.object(inputs,'DEADLINE',1):
            self.assertEqual(inputs.download(self.url,limit=None),A)
            self.header_delay=0;self.body_delay=.3
            with self.assertRaises(inputs.InputDownloadError) as caught:inputs.download(self.url)
            self.assertEqual(caught.exception.kind,'timeout')
        self.assertEqual(len(self.requests),2);self.assertEqual(self.requests[0],self.requests[1])
        self.assertTrue(self.requests[0].endswith('&output=ts'))

    def test_absolute_header_and_redirect_deadline_no_retry(self):
        self.header_delay=.5
        started=time.monotonic()
        with patch.object(inputs,'DEADLINE',.15):
            with self.assertRaises(inputs.InputDownloadError) as caught:inputs.download(self.url)
        self.assertEqual(caught.exception.kind,'timeout');self.assertLess(time.monotonic()-started,.45)
        self.assertEqual(len(self.requests),1)
        self.header_delay=.1;self.mode='redirect'
        with patch.object(inputs,'DEADLINE',.25):
            started=time.monotonic()
            with self.assertRaises(inputs.InputDownloadError) as caught:inputs.download(self.url)
        self.assertEqual(caught.exception.kind,'timeout');self.assertLess(time.monotonic()-started,.5)

    def test_cancel_header_wait_releases_slots_and_retry_succeeds(self):
        self.header_delay=.6;cancel=threading.Event();out=[]
        def verify():
            try:
                with inputs.input_check_scope(cancel):inputs.download(self.url)
            except BaseException as exc:out.append(type(exc))
        worker=threading.Thread(target=verify);worker.start()
        self.assertTrue(self.headers_received.wait(1));started=time.monotonic();cancel.set();worker.join(1)
        self.assertFalse(worker.is_alive());self.assertLess(time.monotonic()-started,.5)
        self.assertEqual(out,[inputs.InputCheckCancelled])
        self.assertFalse(any(t.name=='input-header-wait' for t in threading.enumerate()))
        for _ in range(4):self.assertTrue(inputs.FETCH_SLOTS.acquire(False))
        for _ in range(4):inputs.FETCH_SLOTS.release()
        self.header_delay=0;self.assertEqual(inputs.download(self.url),A)

    def test_known_truncation_rejected_and_last_good_preserved(self):
        cfg=replace(self.cfg,live_source='m3u',m3u_path=self.url)
        validate=lambda p:base.MODULE['load_m3u'](str(p))
        path=inputs.resolve_input(cfg,'m3u',self.root,validate);original=path.read_bytes()
        for mode in ('short','chunked'):
            self.mode=mode
            with self.assertRaises(inputs.InputDownloadError) as caught:base.MODULE['_verify_setup_source'](cfg)
            self.assertEqual(caught.exception.kind,'incomplete')
            warning=Mock();self.assertEqual(inputs.resolve_input(cfg,'m3u',self.root,validate,warning),path)
            self.assertEqual(path.read_bytes(),original);warning.assert_called_once()
            self.assertFalse(list(path.parent.glob('*.tmp')))


class AddressSelection(unittest.TestCase):
    def test_expired_connection_budget_never_restarts_for_next_address(self):
        addresses=[(socket.AF_INET,socket.SOCK_STREAM,6,'',(ip,80)) for ip in ('192.0.2.1','192.0.2.2')]
        clock=[0]
        def timeout(*args):clock[0]=6;raise TimeoutError()
        with patch.object(inputs.time,'monotonic',side_effect=lambda:clock[0]),patch.object(inputs.socket,'create_connection',side_effect=timeout) as connect:
            with self.assertRaises(TimeoutError):inputs._connect_addresses(addresses,80,5)
        connect.assert_called_once()

    def test_https_preserves_hostname_and_verified_context(self):
        address=(socket.AF_INET,socket.SOCK_STREAM,6,'',('192.0.2.1',443))
        conn=Mock();response=Mock(status=200)
        with patch.object(inputs.socket,'getaddrinfo',return_value=[address]),patch.object(inputs.http.client,'HTTPSConnection',return_value=conn) as factory,patch.object(inputs,'_response_headers',return_value=response):
            with inputs.open_http('https://fixture.invalid/get?output=ts') as received:self.assertIs(received,response)
        self.assertEqual(factory.call_args.args,('fixture.invalid',443))
        context=factory.call_args.kwargs['context']
        self.assertTrue(context.check_hostname);self.assertEqual(context.verify_mode,ssl.CERT_REQUIRED)
        self.assertEqual(conn.request.call_args.args,('GET','/get?output=ts'))
        response.close.assert_called_once();conn.close.assert_called_once()

    def test_refused_first_address_falls_back_within_single_budget(self):
        addresses=[(socket.AF_INET,socket.SOCK_STREAM,6,'',(ip,80)) for ip in ('192.0.2.1','192.0.2.2')]
        result=Mock()
        with patch.object(inputs.socket,'create_connection',side_effect=[ConnectionRefusedError(),result]) as connect:
            self.assertIs(inputs._connect_addresses(addresses,80,5),result)
        self.assertEqual([c.args[0] for c in connect.call_args_list],[('192.0.2.1',80),('192.0.2.2',80)])
        self.assertLessEqual(connect.call_args_list[1].args[1],connect.call_args_list[0].args[1])

    def test_redirect_rejects_private_secondary_address_before_connect(self):
        conn=Mock();conn.getresponse.return_value=Mock(status=302)
        conn.getresponse.return_value.getheader.return_value='http://second.invalid/input'
        addresses=lambda host,*a,**k:[(socket.AF_INET,socket.SOCK_STREAM,6,'',(ip,80)) for ip in
                                     (('192.0.2.1',) if host=='first.invalid' else ('8.8.8.8','127.0.0.1'))]
        with patch.object(inputs.socket,'getaddrinfo',side_effect=addresses),patch.object(inputs.http.client,'HTTPConnection',return_value=conn):
            with self.assertRaisesRegex(ValueError,'Unsafe upstream redirect'):inputs.open_http('http://first.invalid/input')
        self.assertEqual(conn.request.call_count,1);conn.close.assert_called()


class Startup(base.Fixture,unittest.TestCase):
    @patch('xcstream.input_sources.SOURCE_INTERVAL', 0)  # each cycle downloads
    def test_single_initial_fetch_then_changed_scheduled_lineup_is_published(self):
        m=base.MODULE;g=m['_load_initial_lineup'].__globals__
        cfg=replace(self.cfg,live_source='m3u',m3u_path='https://fixture.invalid/list',epg_source='none')
        fetch=Mock(side_effect=[A,B]);cycles=[];pub=Mock()
        def wait(seconds):cycles.append(fetch.call_count);return len(cycles)>=2
        app=SimpleNamespace(shutdown_event=threading.Event(),wait=wait)
        with patch.dict(g,CFG=cfg,APP=app,APP_DATA_DIR=self.root,UPSTREAM_LINEUP={},CURRENT_EPG={},_XMLTV_EPG={},
                        _INITIAL_M3U_SNAPSHOT=None,log=Mock(),generate_and_write_xcstream_m3u=pub,wait_for_file_settle=Mock(return_value=True)),patch.object(inputs,'download',fetch):
            g['UPSTREAM_LINEUP']=m['_load_initial_lineup']();m['EPGEngine'].refresh_cache_loop()
            self.assertEqual(cycles,[1,2]);self.assertEqual(fetch.call_count,2)
            self.assertEqual(next(iter(g['UPSTREAM_LINEUP'].values()))['name'],'Fixture B');pub.assert_called_once()
            self.assertIsNone(g['_INITIAL_M3U_SNAPSHOT'])

    def test_guide_loads_on_first_cycle_without_extra_playlist_request(self):
        m=base.MODULE;g=m['_load_initial_lineup'].__globals__
        cfg=replace(self.cfg,live_source='m3u',m3u_path='https://fixture.invalid/list',epg_source='xmltv',xmltv_path='https://fixture.invalid/guide')
        app=SimpleNamespace(shutdown_event=threading.Event(),wait=lambda seconds:True)
        requests=[]
        def fetch(url,**kwargs):requests.append(url.rsplit('/',1)[-1]);return A if url.endswith('/list') else self.xml.read_bytes()
        with patch.dict(g,CFG=cfg,APP=app,APP_DATA_DIR=self.root,UPSTREAM_LINEUP={},CURRENT_EPG={},_XMLTV_EPG={},
                        _INITIAL_M3U_SNAPSHOT=None,log=Mock(),generate_and_write_xcstream_m3u=Mock(),wait_for_file_settle=Mock(return_value=True)),patch.object(inputs,'download',side_effect=fetch),patch.object(m['EPGEngine'],'_publish_canonical_snapshot',return_value=1) as publish:
            g['UPSTREAM_LINEUP']=m['_load_initial_lineup']();m['EPGEngine'].refresh_cache_loop()
            self.assertEqual(requests,['list','guide']);publish.assert_called_once()


if __name__=='__main__':unittest.main()
