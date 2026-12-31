"""Direct admission into the existing tuner pool and MPEG-TS response path."""
import ast
from contextlib import ExitStack
from dataclasses import FrozenInstanceError
from email.message import Message
import io
import os
from pathlib import Path
import queue
import runpy
import tempfile
import threading
from dataclasses import replace
import unittest
from unittest.mock import Mock, patch

from xcstream.direct import StreamSource, source_from_headers

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / 'xcstream_main.py'
SECRET_SOURCE = 'https://user:password@provider.invalid/live/token.ts?token=secret'
SECRET_PROXY = 'socks5://proxyuser:proxypassword@proxy.invalid:8118'


def headers(**values):
    result = Message()
    for key, value in values.items():
        result['XCstream-' + key.replace('_', '-')] = value
    return result


class DirectValidationTests(unittest.TestCase):
    def test_source_descriptor_is_immutable_and_repr_is_private(self):
        source = source_from_headers(headers(Source=SECRET_SOURCE, Proxy=SECRET_PROXY))
        self.assertEqual(source.name, 'Direct Stream')
        self.assertRegex(source.source_id, r'^direct-[0-9a-f]{64}$')
        self.assertNotIn('password', repr(source))
        self.assertNotIn('provider.invalid', repr(source))
        with self.assertRaises(FrozenInstanceError):
            source.url = 'http://other.invalid/'

    def test_supported_uris(self):
        for source in ('http://192.0.2.2:5004/auto/v1', SECRET_SOURCE, 'https://[::1]/live.ts'):
            for proxy in ('', 'http://proxy.invalid:8118', 'https://proxy.invalid:8118', SECRET_PROXY):
                descriptor = source_from_headers(headers(Source=source, Proxy=proxy))
                self.assertEqual((descriptor.url, descriptor.proxy_url), (source, proxy))

    def test_unsafe_sources_and_proxies_fail_without_echo(self):
        for value in ('', 'file:///etc/passwd', 'pipe:0', 'concat:http://host/a|http://host/b',
                      '-i http://host/a', 'http://', 'http://host:invalid/a', 'http://host:70000/a',
                      'http://host:0/a', 'https://[bad/', 'http://host/a#fragment',
                      'http://host/a%0d%0aHeader:x', 'http://host/a b', 'http://host/a%xx'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'Invalid Direct') as error:
                source_from_headers(headers(Source=value))
            self.assertNotIn(value, str(error.exception)) if value else None
        for value in ('file:///secret', 'socks5://host:bad', 'http://host/path', 'http://host/?token=secret'):
            with self.assertRaises(ValueError):
                source_from_headers(headers(Source=SECRET_SOURCE, Proxy=value))

    def test_duplicate_control_and_oversized_headers_fail_closed(self):
        for field in ('Source', 'Name', 'Proxy', 'XMLTV-ID'):
            for value in ('bad\x1btext', 'bad\ntext', 'bad\x00text', 'x' * 4097):
                h = headers(Source=SECRET_SOURCE)
                h.replace_header('XCstream-Source', value) if field == 'Source' else h.add_header('XCstream-' + field, value)
                with self.assertRaises(ValueError):
                    source_from_headers(h)
        h = headers(Source=SECRET_SOURCE)
        h['XCstream-Source'] = 'https://other.invalid/'
        with self.assertRaises(ValueError):
            source_from_headers(h)

    def test_name_uses_existing_redaction_and_never_defaults_to_uri(self):
        source = source_from_headers(headers(Source=SECRET_SOURCE, Name=SECRET_SOURCE))
        self.assertNotIn('password', source.name)
        self.assertNotIn('secret', source.name)
        self.assertEqual(source_from_headers(headers(Source=SECRET_SOURCE)).name, 'Direct Stream')


class DirectAdmissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = runpy.run_path(str(ENTRY), run_name='kms_direct_tests')
        cls.g = cls.m['Engine'].start_stream.__globals__

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.cfg = self.m['Config'](direct_enabled=True, available_tuners=5, min_serve_bytes=188)
        self.state = self.m['EmulatorState'](self.root, 5)
        self.engine = self.m['Engine']
        self.app = self.m['XCstreamApp']()
        self.log = Mock()
        self.lineup = {'watch': {'name': 'Standalone', 'url': 'http://standalone.invalid/ts', 'tvg_id': 'guide'}}
        self.stack.enter_context(patch.dict(self.g, CFG=self.cfg, _state=self.state, APP=self.app,
            BUFFER_DIR=self.root, APP_DATA_DIR=self.root/"assets", UPSTREAM_LINEUP=self.lineup, _XMLTV_EPG={}, CURRENT_EPG={},
            _current_program_cache={}, _PUBLISHED_XMLTV=b'', PROXY_SEMAPHORE=threading.BoundedSemaphore(7),
            log=self.log, LOG_QUEUE=queue.Queue(), _buffer_reader_acquire=lambda _: True,
            _buffer_reader_release=lambda _: None, _apply_nocache=lambda _: None))
        def prepare(t, *args):
            t.buffer_file = self.root / (t.tuner_id + '.ts')
            t.buffer_file.write_bytes(b'\x47' + b'\x00' * 187)
        def spawn(tid, **kwargs):
            t = self.state.tuners[tid]
            t.status = 'STREAMING'; t.secured = True; t.lifecycle = self.m['StreamState'].RUNNING
            return True
        self.stack.enter_context(patch.object(self.engine, '_prepare_session_storage', side_effect=prepare))
        self.stack.enter_context(patch.object(self.engine, '_start_ts_public_writer'))
        self.spawn = self.stack.enter_context(patch.object(self.engine, '_spawn_backend', side_effect=spawn))
        self.stop = self.stack.enter_context(patch.object(self.engine, 'stop_stream'))
        self.threads = []; self.releases = []
        self.addCleanup(self.release_all)

    def release_all(self):
        for event in self.releases: event.set()
        for thread in self.threads:
            thread.join(3)
            self.assertFalse(thread.is_alive(), 'test request leaked')

    def request(self, *, path='/direct', supplied=None, method='GET', hold=False):
        h = object.__new__(self.m['XCstreamProxyHandler'])
        h.path = path; h.command = method; h.request_version = 'HTTP/1.1'
        h.requestline = method + ' ' + path + ' HTTP/1.1'; h.client_address = ('127.0.0.1', 1234)
        h.headers = supplied if supplied is not None else headers(Source=SECRET_SOURCE)
        entered, release = threading.Event(), threading.Event()
        data = bytearray()
        class Output:
            def write(_, value):
                data.extend(value)
                if not value.startswith(b'HTTP/') and b'Content-Type: video/mp2t' in data:
                    entered.set()
                    if hold and not release.wait(3): raise TimeoutError('test client timeout')
                    raise BrokenPipeError()
        h.wfile = Output()
        h.capture = data; h.entered = entered; h.release = release
        def run():
            try: getattr(h, 'do_' + method)()
            except BaseException as exc: h.error = exc
        if hold:
            self.releases.append(release)
            thread = threading.Thread(target=run); self.threads.append(thread); thread.start()
            self.assertTrue(entered.wait(3), str(data))
        else:
            run()
            if hasattr(h, 'error'): raise h.error
        return h

    def assert_response(self, h, code, reason=None, retry=None):
        text = bytes(h.capture).split(b'\r\n\r\n')[0].decode()
        self.assertIn(f' {code} ', text)
        self.assertIn('XCstream-Tuner-Capacity: 5', text)
        self.assertIn('XCstream-Reason: ' + reason, text) if reason else self.assertNotIn('XCstream-Reason:', text)
        self.assertIn('Retry-After: ' + retry, text) if retry else self.assertNotIn('Retry-After:', text)

    def test_duplicate_source_blocked_in_every_owned_phase_with_idle_slots(self):
        source = source_from_headers(headers(Source=SECRET_SOURCE))
        t = self.state.tuners['T2']
        for status, lifecycle in (
            ('TUNING', self.m['StreamState'].STARTING),
            ('STREAMING', self.m['StreamState'].RUNNING),
            ('STALLED', self.m['StreamState'].RUNNING),
            ('OUTAGE', self.m['StreamState'].RUNNING),
        ):
            with self.subTest(status=status):
                t.status = status; t.lifecycle = lifecycle; t.direct_source = source
                t.cleanup_scheduled = True; t.active_recovery_token = 12
                self.assert_response(self.request(), 409, 'source-active')
                self.assertEqual(self.state.tuners['T1'].status, 'IDLE')
                self.assertEqual(self.state.tuners['T3'].status, 'IDLE')
        self.spawn.assert_not_called()

    def test_duplicate_reservation_is_atomic_before_engine_start(self):
        entered = threading.Event(); release = threading.Event(); errors = []
        real_start = self.engine.start_stream
        def blocked_start(*args, **kwargs):
            entered.set()
            if not release.wait(3): raise TimeoutError('test admission wait')
            return real_start(*args, **kwargs)
        def first():
            try: self.request()
            except BaseException as exc: errors.append(exc)
        with patch.object(self.engine, 'start_stream', side_effect=blocked_start) as start:
            thread = threading.Thread(target=first); thread.start()
            try:
                self.assertTrue(entered.wait(3))
                self.assert_response(self.request(), 409, 'source-active')
                self.assertEqual(start.call_count, 1)
                self.assertEqual(sum(t.status != 'IDLE' for t in self.state.tuners.values()), 1)
            finally:
                release.set(); thread.join(3)
            self.assertFalse(thread.is_alive()); self.assertEqual(errors, [])

    def test_same_source_final_release_fences_even_when_another_tuner_is_idle(self):
        t = self.state.tuners['T2']
        source = source_from_headers(headers(Source=SECRET_SOURCE))
        for lifecycle in (self.m['StreamState'].TERMINATING, self.m['StreamState'].IDLE):
            t.status = 'DEAD'; t.lifecycle = lifecycle; t.direct_source = source
            t.cleanup_scheduled = True; t.active_recovery_token = 12
            self.assert_response(self.request(), 503, 'tuner-releasing', '2')
        self.spawn.assert_not_called()
        # Existing final-reset contract, not a new teardown implementation.
        t.status = 'IDLE'; t.lifecycle = self.m['StreamState'].IDLE; t.direct_source = None
        t.cleanup_scheduled = False; t.active_recovery_token = 0
        self.assert_response(self.request(), 200)

    def test_two_distinct_sources_still_admit_separately(self):
        first = self.request(hold=True)
        second = self.request(supplied=headers(Source='http://other.invalid/live'), hold=True)
        self.assert_response(first, 200); self.assert_response(second, 200)
        self.assertEqual(sum(t.status == 'STREAMING' for t in self.state.tuners.values()), 2)

    def test_disabled_and_head_never_read_source_headers_or_admit(self):
        self.cfg.direct_enabled = False
        for method, code in (('GET', 404), ('HEAD', 404)):
            h = self.request(method=method, supplied=Mock(get_all=Mock(side_effect=AssertionError('read disabled headers'))))
            self.assert_response(h, code)
        self.cfg.direct_enabled = True
        self.assert_response(self.request(method='HEAD', supplied=Mock()), 405)
        self.assertEqual(self.state.sessions_total, 0)
        self.spawn.assert_not_called()

    def test_missing_or_invalid_request_never_reserves(self):
        for h in (Message(), headers(Source='file:///secret'), headers(Source='not a URI')):
            self.assert_response(self.request(supplied=h), 400)
        self.assertTrue(all(t.status == 'IDLE' and t.session_gen == 0 for t in self.state.tuners.values()))
        self.spawn.assert_not_called()

    def test_success_streams_existing_ring_and_disconnect_calls_existing_stop(self):
        h = self.request(supplied=headers(Source=SECRET_SOURCE, Name='Sportsnet', Proxy=SECRET_PROXY, XMLTV_ID='guide'))
        self.assert_response(h, 200)
        head, body = bytes(h.capture).split(b'\r\n\r\n', 1)
        self.assertIn(b'Content-Type: video/mp2t', head)
        self.assertTrue(head.startswith(b'HTTP/1.1 200 OK'))
        self.assertEqual(body, b'\x47' + b'\x00' * 187)
        t = self.state.tuners['T1']
        self.stop.assert_called_once_with('T1', expected_tuner=t, expected_session_gen=1)
        self.assertEqual((t.upstream_url, t.direct_source.proxy_url, t.epg_channel_id, t.channel_name),
                         (SECRET_SOURCE, SECRET_PROXY, 'guide', 'Sportsnet'))
        self.assertEqual(self.lineup, {'watch': {'name':'Standalone','url':'http://standalone.invalid/ts','tvg_id':'guide'}})
        self.cfg.m3u_path = 'fixture.m3u'
        self.m['generate_and_write_xcstream_m3u']()
        self.assertNotIn(t.channel_id, (self.root / 'assets' / 'XCstream.m3u').read_text())
        self.assertNotIn(SECRET_SOURCE, str(self.log.call_args_list))
        self.assertNotIn(SECRET_PROXY, str(self.log.call_args_list))

    def test_five_simultaneous_mixed_sessions_share_the_only_pool(self):
        clients = [self.request(hold=True, path='/direct' if i < 3 else '/watch/watch',
                               supplied=headers(Source=f'http://source{i}.invalid/live')) for i in range(5)]
        self.assertEqual(self.state.sessions_total, 5)
        self.assertEqual(len(self.state.tuners), 5)
        self.assert_response(self.request(), 503, 'tuner-capacity')
        self.assertEqual(sum(t.direct_source is not None for t in self.state.tuners.values()), 3)
        self.assertTrue(all(t.direct_source is None for t in list(self.state.tuners.values())[3:]))
        for h in clients:
            self.assertNotIn('error', h.__dict__)

    def test_mixed_sessions_charge_only_native_producers_to_the_primary(self):
        from xcstream.failover import NativePool
        self.cfg.failover_method = 'native'
        self.cfg.m3u_path = str(self.root/'primary')
        self.cfg.native_backups = [dict(pool='Backup', limit=1, playlist=str(self.root/'backup'))]
        self.state.native_pool = pool = NativePool(self.cfg)
        self.test_five_simultaneous_mixed_sessions_share_the_only_pool()
        self.assertEqual(pool.used, {'primary': 2})
        for t in self.state.tuners.values():
            self.assertEqual(t.native_route is None, t.direct_source is not None)

    def occupy(self):
        for t in self.state.tuners.values():
            t.status = 'STREAMING'; t.lifecycle = self.m['StreamState'].RUNNING

    def test_capacity_vs_final_release_states(self):
        self.occupy()
        t = self.state.tuners['T1']
        for status, lifecycle, expected in (
            ('STALLED', 'TERMINATING', 'tuner-capacity'),
            ('OUTAGE', 'IDLE', 'tuner-capacity'),
            ('TUNING', 'STARTING', 'tuner-capacity'),
            ('DEAD', 'TERMINATING', 'tuner-releasing'),
            ('DEAD', 'IDLE', 'tuner-releasing')):
            t.status=status; t.lifecycle=getattr(self.m['StreamState'], lifecycle)
            t.cleanup_scheduled=True; t.active_recovery_token=17
            self.assert_response(self.request(), 503, expected, '2' if expected=='tuner-releasing' else None)

    def test_actual_stop_release_through_both_phases_then_retry_admits(self):
        self.request()
        self.occupy()
        t = self.state.tuners['T1']
        t.cleanup_scheduled=False
        kill_entered, kill_resume = threading.Event(), threading.Event()
        retire_entered, retire_resume = threading.Event(), threading.Event()
        self.releases.extend((kill_resume, retire_resume))
        def kill(session, **kwargs):
            kill_entered.set()
            if not kill_resume.wait(3): raise TimeoutError()
            with session.lock: session.lifecycle=self.m['StreamState'].IDLE
            return True
        def retire(*args, **kwargs):
            retire_entered.set()
            if not retire_resume.wait(3): raise TimeoutError()
        # Call the original stop method, not the request-disconnect test spy.
        with patch.object(self.engine, 'kill_backend', side_effect=kill), \
             patch.dict(self.g, _retire_buffer_path=retire):
            thread=threading.Thread(target=self.real_stop, args=('T1',)); self.threads.append(thread); thread.start()
            self.assertTrue(kill_entered.wait(3))
            self.assert_response(self.request(),503,'tuner-releasing','2')
            kill_resume.set(); self.assertTrue(retire_entered.wait(3))
            self.assertEqual((t.status,t.lifecycle),('DEAD',self.m['StreamState'].IDLE))
            self.assert_response(self.request(),503,'tuner-releasing','2')
            retire_resume.set(); thread.join(3)
        self.assertEqual((t.status,t.lifecycle),('IDLE',self.m['StreamState'].IDLE))
        self.assertIsNone(t.direct_source)
        self.assert_response(self.request(),200)

    def test_other_errors_have_capacity_but_not_tuner_reasons(self):
        self.app.request_shutdown()
        self.assert_response(self.request(),503)
        self.app.shutdown_event.clear()
        with patch.dict(self.g, PROXY_SEMAPHORE=Mock(acquire=Mock(return_value=False))):
            self.assert_response(self.request(),503)

    def test_start_failure_uses_original_rollback_and_hides_exception_credentials(self):
        with patch.object(self.engine, '_prepare_session_storage', side_effect=RuntimeError(SECRET_SOURCE+' '+SECRET_PROXY)):
            response=self.request()
        self.assert_response(response,503)
        t=self.state.tuners['T1']
        self.assertEqual((t.status,t.lifecycle),('IDLE',self.m['StreamState'].IDLE))
        self.assertEqual(t.upstream_url,''); self.assertIsNone(t.direct_source)
        self.assertNotIn(SECRET_SOURCE,str(self.log.call_args_list))
        self.assertNotIn(SECRET_PROXY,str(self.log.call_args_list))
        self.assertNotIn(SECRET_SOURCE,bytes(response.capture).decode())

    def test_guide_identity_without_lineup_stays_dynamic(self):
        self.g['_XMLTV_EPG']={'guide':[{'start':100,'stop':200,'title':'Pregame'},
            {'start':200,'stop':300,'title':'Game'},{'start':300,'stop':400,'title':'Postgame'}]}
        with patch.object(self.m['time'],'time',return_value=150):
            self.request(supplied=headers(Source=SECRET_SOURCE, XMLTV_ID='guide'))
        t=self.state.tuners['T1']
        self.g['UPSTREAM_LINEUP']={'watch':{'tvg_id':'other'}}
        for when,expected in ((150,'Pregame'),(250,'Game'),(310,'Postgame')):
            with patch.object(self.m['time'],'time',return_value=when):
                self.assertEqual(self.m['_build_status_dict']()['tuners'][0]['title'],expected)
        self.assertEqual((t.lifecycle_start_title,t.lifecycle_start_title_until),('Pregame',200))
        self.assertEqual(self.m['_stop_event_title'](t.channel_id,304,154,'Postgame',epg_channel_id=t.epg_channel_id),'Game')
        self.g['_XMLTV_EPG']={}; self.g['_current_program_cache'].clear()
        self.assertEqual(self.m['_build_status_dict']()['tuners'][0]['title'],'')

    def test_service_default_and_conditional_m3u_validation(self):
        self.assertFalse(self.m['Config']().direct_enabled)
        with patch.dict(self.g, _resolve_process_media_tools=Mock()):
            for enabled in (False, True):
                self.cfg.direct_enabled = enabled
                self.cfg.standard_m3u_enabled = not enabled
                if enabled:
                    self.m['_validate_service_config'](self.cfg)
                else:
                    with self.assertRaisesRegex(ValueError, 'Select a source for M3U or HDHomeRun integration'):
                        self.m['_validate_service_config'](self.cfg)

    def test_empty_m3u_refresh_does_not_stat_or_load_current_directory(self):
        with patch.object(self.app,'wait',return_value=True), \
             patch.dict(self.g, _source_file_signature=Mock(side_effect=AssertionError('empty-path stat')),
                        load_m3u=Mock(side_effect=AssertionError('empty-path load'))):
            self.m['EPGEngine'].refresh_cache_loop()
            self.m['generate_and_write_xcstream_m3u']()
        self.assertFalse((self.root/'XCstream.m3u').exists())

    def test_startup_does_not_load_empty_m3u(self):
        with patch.dict(self.g, load_m3u=Mock(side_effect=AssertionError('empty-path load'))):
            self.assertEqual(self.m['_load_initial_lineup'](), {})

    def test_version_and_baseline_epg_fix_present(self):
        from xcstream import __version__
        self.assertEqual(self.m['VERSION'], __version__)
        baseline=(ROOT/'xcstream_main.py').read_text()
        self.assertIn('epg_channel_id: str = ""',baseline)
        self.assertIn('_XMLTV_EPG = timeline',baseline)

    def test_config_round_trip_does_not_live_enable_direct(self):
        path = self.root / 'XCstream.json'
        self.cfg.direct_enabled = False
        replacement = self.m['Config'](direct_enabled=True)
        replacement.write_to(path)
        self.assertFalse(self.cfg.direct_enabled)
        self.assertTrue(self.m['Config'].load(str(path)).direct_enabled)

    # Preserve this before setUp installs the disconnect spy.
    @property
    def real_stop(self):
        return self._real_stop

    def run(self, result=None):
        self._real_stop = self.m['Engine'].stop_stream
        return super().run(result)


class DirectProxyGenerationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m=runpy.run_path(str(ENTRY),run_name='direct_proxy_tests')
        cls.g=cls.m['Engine']._spawn_backend_owned.__globals__

    def setUp(self):
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.root=Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.state=self.m['EmulatorState'](self.root,2)
        self.cfg=self.m['Config'](validator_enabled=False)
        self.engine=self.m['Engine']
        self.commands=[]
        def capture(cmd,**kwargs):
            self.commands.append(list(cmd))
            # Stop before launching any process; input/generation gates and
            # production command construction run unchanged.
            raise OSError('controlled test spawn failure')
        self.stack.enter_context(patch.dict(self.g, _state=self.state,CFG=self.cfg,
            APP=self.m['XCstreamApp'](),BUFFER_DIR=self.root,log=Mock(),
            _spawn_ffmpeg_process=capture))
        self.stack.enter_context(patch.object(self.engine,'_publish_setup_failure'))
        self.stack.enter_context(patch.object(self.engine,'_mux_output_args',return_value=['-f','mpegts','pipe:1']))
        self.stack.enter_context(patch.object(self.engine,'_segment_alignment_args',return_value=[]))
        # Keep Slate command construction real, using an inert cached path.
        self.stack.enter_context(patch.dict(self.g, SLATE_ASSET_PATH=self.root/'slate.ts'))
        for i,t in enumerate(self.state.tuners.values(),1):
            t.status='STREAMING';t.lifecycle=self.m['StreamState'].RUNNING
            t.session_gen=1;t.writer_gen=1;t.channel_name='Direct Stream'
            t.settings=self.m['SessionSettings'].from_config(self.cfg,'ts')
            t.direct_source=source_from_headers(headers(Source=f'https://source{i}.invalid/stream.ts',
                                                        Proxy=f'socks5://proxy{i}.invalid:8118'))
            t.upstream_url=t.direct_source.url

    def spawn(self,t,mode='UPSTREAM',token=None):
        self.engine._spawn_backend_owned(t.tuner_id, mode=mode,
            expected_session_gen=t.session_gen,expected_writer_gen=t.writer_gen,recovery_token=token)
        return self.commands[-1]

    def test_different_proxies_and_same_session_recovery_keep_input_identity(self):
        for t in self.state.tuners.values():
            for recovery in (False,True,True):
                if recovery:
                    t.cleanup_scheduled=True;t.active_recovery_token=12
                cmd=self.spawn(t,token=12 if recovery else None)
                self.assertEqual(cmd[cmd.index('-http_proxy')+1],t.direct_source.proxy_url)
                self.assertLess(cmd.index('-http_proxy'),cmd.index('-i'))
                self.assertEqual(cmd[cmd.index('-i')+1],t.direct_source.url)
                self.assertEqual(cmd[cmd.index('-c:v')+1],'copy')

    def test_slate_and_watch_never_inherit_proxy(self):
        t=self.state.tuners['T1']
        # Cached Slate selection does not depend on a reachable source/proxy.
        with patch.dict(self.g, _cached_slate_remux_command=Mock(return_value=['ffmpeg','-i','cached.ts'])) as _:
            cmd=self.spawn(t,'SLATE')
        self.assertNotIn('-http_proxy',cmd)
        t.direct_source=None
        cmd=self.spawn(t)
        self.assertNotIn('-http_proxy',cmd)

    def test_generation_snapshot_cannot_inherit_replaced_session_proxy(self):
        t=self.state.tuners['T1']
        def replace_owner(*args,**kwargs):
            with t.lock:
                t.session_gen+=1;t.writer_gen+=1
                t.direct_source=source_from_headers(headers(Source='http://new.invalid/ts',Proxy='http://newproxy.invalid:9'))
                t.upstream_url=t.direct_source.url
            return ['-f','mpegts','pipe:1']
        with patch.object(self.engine,'_mux_output_args',side_effect=replace_owner):
            result=self.engine._spawn_backend_owned('T1',expected_session_gen=1,expected_writer_gen=1)
        self.assertFalse(result)
        self.assertEqual(self.commands,[])

    def test_input_snapshot_used_after_unlocked_command_construction(self):
        t=self.state.tuners['T1'];source=t.direct_source
        # Simulate another field changing after snapshot; final generation
        # ownership remains the same, so only the snapshot may reach Popen.
        def mutate_field(*args,**kwargs):
            t.direct_source=self.state.tuners['T2'].direct_source
            return ['-f','mpegts','pipe:1']
        with patch.object(self.engine,'_mux_output_args',side_effect=mutate_field):
            cmd=self.spawn(t)
        self.assertEqual(cmd[cmd.index('-http_proxy')+1],source.proxy_url)


