"""Local-only Direct HTTP -> real Engine -> HTTP MPEG-TS qualification.

Generated fixture media, ephemeral loopback listeners, private temporary ring;
never starts the production application or reads/writes production config.
"""
from contextlib import ExitStack
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import queue
import runpy
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT=Path(__file__).resolve().parents[1]


class DirectRealMediaTests(unittest.TestCase):
    def qualify(self, use_proxy, hls=False):
        with ExitStack() as stack:
            root=Path(stack.enter_context(tempfile.TemporaryDirectory()))
            m=runpy.run_path(str(ROOT/'xcstream_main.py'),run_name='direct_media_tests')
            source=root/'fixture.ts'
            from xcstream.media_tools import discover_pair
            ffmpeg, ffprobe = discover_pair(ROOT)
            made=subprocess.run([ffmpeg,'-nostdin','-v','error',
                '-f','lavfi','-i','testsrc2=size=320x180:rate=25','-f','lavfi','-i','sine=sample_rate=48000',
                '-t','30' if hls else '8','-c:v','libx264','-preset','ultrafast','-bf','0','-g','25',
                '-c:a','aac',*(['-f','hls','-hls_time','2','-hls_list_size','0',str(root/'fixture.m3u8')]
                               if hls else ['-f','mpegts',str(source)])],capture_output=True,timeout=30)
            self.assertEqual(made.returncode,0,made.stderr)
            payload=None if hls else source.read_bytes(); requests=[]
            if hls:
                segments={p.name:p.read_bytes() for p in root.glob('fixture*.ts')}
                self.assertEqual(len(segments),15)
            started=time.monotonic()
            class Provider(BaseHTTPRequestHandler):
                def log_message(self,*args): pass
                def do_GET(self):
                    requests.append(self.path)
                    if hls and len(requests)>24:
                        self.send_error(429)
                        return
                    if hls and urlsplit(self.path).path == '/live.M3U8':
                        # A server may ignore Range and return the full playlist.
                        first=min(10,int((time.monotonic()-started)/2))
                        body = (f'#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:{first}\n'
                                + ''.join(f'#EXTINF:2,\nfixture{i}.ts\n' for i in range(first,first+5))).encode()
                        self.send_response(200)
                        self.send_header('Content-Type','application/vnd.apple.mpegurl')
                        self.send_header('Content-Length',str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    data=segments.get(self.path[1:]) if hls else payload
                    if data is None:
                        self.send_error(404)
                        return
                    self.send_response(200);self.send_header('Content-Type','video/mp2t');self.end_headers()
                    try:
                        self.wfile.write(data)
                    except (BrokenPipeError,ConnectionResetError): pass
            provider=ThreadingHTTPServer(('127.0.0.1',0),Provider)
            proxy=ThreadingHTTPServer(('127.0.0.1',0),m['XCstreamProxyHandler'])
            for server in (provider,proxy):
                thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
                stack.callback(server.server_close)
                stack.callback(server.shutdown)
            cfg=m['Config'](ffmpeg_path=ffmpeg,ffprobe_path=ffprobe,direct_enabled=True,available_tuners=1,m3u_path='',xmltv_path='',
                buffer_dir=str(root/'buffer'),use_ramdisk=False,min_serve_bytes=65536)
            (root/'buffer').mkdir()
            state=m['EmulatorState'](root/'buffer',1);app=m['XCstreamApp']()
            logs=queue.Queue();g=m['Engine'].start_stream.__globals__;processes=[]
            original_spawn=g['_spawn_ffmpeg_process']
            def owned_spawn(*args,**kwargs):
                proc=original_spawn(*args,**kwargs);processes.append(proc);return proc
            stack.enter_context(patch.dict(g,CFG=cfg,BUFFER_DIR=root/'buffer',_state=state,APP=app,
                UPSTREAM_LINEUP={},CURRENT_EPG={},_XMLTV_EPG={},_current_program_cache={},
                PROXY_SEMAPHORE=threading.BoundedSemaphore(3),LOG_QUEUE=logs,
                _spawn_ffmpeg_process=owned_spawn))
            conn=HTTPConnection('127.0.0.1',proxy.server_port,timeout=15)
            upstream=(f'http://127.0.0.1:{provider.server_port}/fixture.ts?token=source-secret' if not use_proxy
                      else 'http://provider.invalid/fixture.ts?token=source-secret')
            if hls:
                upstream=upstream.replace('/fixture.ts?', '/live.M3U8?')
            headers={'XCstream-Source':upstream,'XCstream-Name':'Local Direct qualification'}
            if use_proxy: headers['XCstream-Proxy']=f'http://proxy-user:proxy-secret@127.0.0.1:{provider.server_port}'
            t=state.tuners['T1']
            try:
                conn.request('GET','/direct',headers=headers)
                response=conn.getresponse()
                self.assertEqual((response.status,response.version),(200,11))
                self.assertEqual(response.getheader('Content-Type'),'video/mp2t')
                self.assertEqual(response.getheader('XCstream-Tuner-Capacity'),'1')
                capture=response.read(188*1000)
                self.assertEqual(len(capture),188*1000)
                ring=t.buffer_file
                self.assertEqual(capture,ring.read_bytes()[:len(capture)])
                self.assertTrue(all(capture[i]==0x47 for i in range(0,len(capture),188)))
                self.assertTrue(requests)
                command=processes[0].args
                self.assertNotIn('-avioflags',command)
                self.assertNotIn('-analyzeduration',command)
                self.assertNotIn('-probesize',command)
                self.assertIn('+genpts+discardcorrupt',command)
                self.assertEqual('-reconnect_at_eof' in command, not hls)
                for option in ('-reconnect','-reconnect_streamed','-reconnect_delay_max'):
                    self.assertIn(option,command)
                if hls:
                    # No repeated fetch before the first segment. Later live
                    # playlist reloads are necessary and must remain bounded.
                    self.assertEqual(urlsplit(requests[0]).path,'/live.M3U8')
                    self.assertIn(requests[1][1:],segments)
                    self.assertLess(len(requests),24)
                if use_proxy: self.assertEqual(urlsplit(requests[0]).hostname,'provider.invalid',requests[0])
                recorded=root/'received.ts';recorded.write_bytes(capture)
                probe=subprocess.run([ffprobe,'-v','error','-show_entries',
                    'stream=codec_name','-of','csv=p=0',str(recorded)],capture_output=True,timeout=15)
                self.assertEqual(probe.returncode,0,probe.stderr)
                self.assertIn(b'h264',probe.stdout);self.assertIn(b'aac',probe.stdout)
                response.close();conn.close()
                deadline=time.monotonic()+12
                while t.status!='IDLE' and time.monotonic()<deadline: time.sleep(.05)
                self.assertEqual((t.status,t.lifecycle),('IDLE',m['StreamState'].IDLE))
                self.assertIsNone(t.direct_source)
                self.assertTrue(all(proc.poll() is not None for proc in processes))
                self.assertIsNone(t.ts_public_thread);self.assertIsNone(t.validator)
                self.assertEqual(g['UPSTREAM_LINEUP'],{})
                text=str(list(logs.queue))+str(list(state.log_history))
                for secret in ('source-secret','proxy-secret',upstream,headers.get('XCstream-Proxy','absent-secret')):
                    self.assertNotIn(secret,text)
            finally:
                conn.close()
                m['Engine'].stop_stream('T1')
                app.request_shutdown();app.join_workers(5)

    def test_hls_non_range_playlist_reaches_segment_without_eof_reconnect(self):
        self.qualify(False, hls=True)

    def test_direct_real_media_and_disconnect(self):
        self.qualify(False)

    def test_direct_http_proxy_reaches_only_own_session_input(self):
        self.qualify(True)
