"""Isolated failover contracts. No external provider or Dispatcharr required."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
import threading
import unittest

from xcstream import failover
from xcstream.dispatcharr import DispatchLink, DispatchAPI, DispatchRegistry
from xcstream.direct import StreamSource
from xcstream.source_setup import interface_label
import test_setup_fullscreen as ui
import test_acquisition_recent_events as runtime

M, G = runtime.M, runtime.G
Engine = M['Engine']


class Native(ui.Fixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.file = self.root/'alternate'
        self.cfg.available_tuners=1
        self.entry=dict(name='News West',url='http://fixture.invalid/a')
        self.lineup={'xc-14':self.entry}
        self.file.write_text('#EXTM3U\n#EXTINF:-1 tvg-chno="777",News West HD\nhttp://fixture.invalid/b\n')
        self.cfg.failover_method = 'native'
        self.cfg.native_backups = [dict(pool='second', limit=1, playlist=str(self.file))]
        self.pool = failover.NativePool(self.cfg)
        self.pool.refresh(self.lineup, M['load_m3u'], self.fail)

    def test_rotation_capacity_and_no_id_guessing(self):
        a = self.pool.admit('xc-14', self.entry)
        self.assertEqual(a.url, self.entry['url'])
        with self.assertRaises(ValueError):
            self.pool.admit('777', self.entry)
        b = self.pool.admit('xc-14', self.entry)
        self.assertEqual(b.url, 'http://fixture.invalid/b')
        with self.assertRaises(ValueError):
            self.pool.admit('xc-14', self.entry)
        a.release()
        c = self.pool.admit('xc-14', self.entry)
        a.release()
        self.assertFalse(a.take_next())
        b.release()
        self.assertTrue(a.take_next())
        self.assertEqual(a.url,b.url)
        c.release()
        a.release()
        self.assertTrue(a.take_next())
        self.assertEqual(a.url,self.entry['url'])
        a.release()
        self.assertEqual(sum(self.pool.used.values()),0)

    def test_shared_pool_concurrency(self):
        # An identical provider entered twice must not multiply its slots.
        self.cfg.native_backups.append(dict(self.cfg.native_backups[0],pool='mirror'))
        pool=failover.NativePool(self.cfg)
        pool.refresh(self.lineup,M['load_m3u'],self.fail)
        primary=pool.admit('xc-14',self.entry)
        def try_it(_):
            try:return pool.admit('xc-14',self.entry)
            except ValueError:return None
        with ThreadPoolExecutor(max_workers=8) as group:
            results=list(filter(None,group.map(try_it,range(24))))
        self.assertEqual(len(results),1)
        route=results[0]
        self.assertEqual(route.url,'http://fixture.invalid/b')
        route.release()
        primary.release()
        self.assertTrue(primary.take_next())
        self.assertEqual(primary.url,'http://fixture.invalid/b')
        primary.release()
        self.assertFalse(sum(pool.used.values()))
        self.cfg.native_backups[1]['pool']='SECOND'
        with self.assertRaises(ValueError):failover.validate(self.cfg)

    def test_primary_tracks_configured_tuners_and_old_setting_is_retired(self):
        import json
        for n in (1,5,64):
            self.cfg.available_tuners=n
            self.cfg.write_to(self.path)
            data=json.loads(self.path.read_text())
            data['primary_connections']=99
            self.path.write_text(json.dumps(data))
            cfg=ui.Config.load(str(self.path),strict=True,environment=False)
            pool=failover.NativePool(cfg)
            leases=[pool.admit('xc-14',self.entry) for _ in range(n)]
            with self.assertRaises(ValueError):
                pool.admit('xc-14',self.entry)
            self.assertEqual(pool.used['primary'],n)
            for lease in leases:lease.release()
            self.assertEqual(pool.used['primary'],0)
            cfg.write_to(self.path,preserve_unknown=True)
            self.assertNotIn('primary_connections',json.loads(self.path.read_text()))

    def test_refresh_freezes_session_and_preserves_last_good(self):
        a=self.pool.admit('xc-14',self.entry)
        self.file.write_text(self.file.read_text().replace('/b','/next'))
        self.pool.refresh(self.lineup,M['load_m3u'],self.fail)
        a.release()
        self.assertTrue(a.take_next())
        self.assertTrue(a.url.endswith('/b'))
        a.release()
        warn=Mock()
        for data in ('#EXTM3U\n','not an m3u playlist',
                     '#EXTINF:-1 tvg-chno="xc-14",Name\nfile:///etc/passwd\n'):
            self.file.write_text(data)
            self.pool.refresh(self.lineup,M['load_m3u'],warn)
            warn.assert_called_once()
            self.assertTrue(self.pool.providers[0][1]['xc-14'].endswith('/next'))

    def test_exhausted_keeps_slate_and_stale_return_cannot_allocate(self):
        state=M['EmulatorState'](self.root,1)
        t=state.tuners['T1']
        t.backend_mode='SLATE'; t.secured=True; t.status='OUTAGE'
        t.lifecycle=M['StreamState'].RUNNING
        t.source_return_after=1
        t.native_route=self.pool.admit('xc-14',self.entry)
        t.native_route.release()
        one=self.pool.admit('xc-14',self.entry)
        two=self.pool.admit('xc-14',self.entry)
        with patch.dict(G,_state=state), patch.object(Engine,'_dispatch_recovery') as recovery:
            Engine._schedule_source_return('T1',t.session_gen,t.writer_gen)
            self.assertFalse(t.cleanup_scheduled)
            self.assertTrue(t.secured)
            self.assertFalse(t.native_route.held)
            two.release()
            t.source_return_after=1
            Engine._schedule_source_return('T1',t.session_gen+1,t.writer_gen)
            recovery.assert_not_called()
            self.assertFalse(t.native_route.held)
            one.release()


    def test_five_ordered_sources_skip_unavailable_and_redundant_urls(self):
        for i in range(1,6):
            path=self.root/f'backup-{i}'
            stream='b' if i==2 else str(i)
            if i!=3:
                path.write_text('#EXTM3U\n#EXTINF:-1,More\nhttp://fixture.invalid/extra\n'
                                f'#EXTINF:-1,News West\nhttp://fixture.invalid/{stream}\n')
            spec=dict(pool=f'Provider {i}',limit=i,playlist=str(path))
            self.cfg.native_backups.append(spec)
            if i==5:
                with self.assertRaises(ValueError): failover.validate(self.cfg)
                break
            pool=failover.NativePool(self.cfg)
            warn=Mock()
            pool.refresh(self.lineup,M['load_m3u'],warn)
            route=pool.admit('xc-14',self.entry)
            expected=['b','1']+(['4'] if i==4 else [])+['a']
            for leaf in expected:
                route.release()
                self.assertTrue(route.take_next())
                self.assertEqual(route.url,'http://fixture.invalid/'+leaf)
                self.assertEqual(sum(pool.used.values()),1)
            route.release()
            self.assertEqual(sum(pool.used.values()),0)
            self.assertEqual(warn.call_count,int(i>=3))

    def test_mixed_catalog_conflicts_and_duplicate_suppression(self):
        self.file.write_text('''#EXTM3U
#EXTINF:-1 tvg-chno="xc-14",News East
http://fixture.invalid/east
#EXTINF:-1 tvg-id="g",NEWS   West [HD]
http://fixture.invalid/west
#EXTINF:-1 tvg-id="g",News West
http://fixture.invalid/west
#EXTINF:-1,News West +1
http://fixture.invalid/shift
#EXTINF:-1 tvg-language="es",Movie
http://fixture.invalid/es
#EXTINF:-1 tvg-region="East",Prime
http://fixture.invalid/prime
#EXTINF:-1 tvg-shift="1",Golf
http://fixture.invalid/plus1
#EXTINF:-1 tvg-id="a",Match
http://fixture.invalid/match
#EXTINF:-1 tvg-id="b",Match
http://fixture.invalid/other
#EXTINF:-1,Music
http://fixture.invalid/one
#EXTINF:-1,Music
http://fixture.invalid/two
#EXTINF:-1 tvg-name="Fútbol",
http://fixture.invalid/sport
#EXTINF:-1,Invalid
file:///invalid
#EXTINF:-1,
http://fixture.invalid/no-name
#EXTINF:-1,News
''')
        def row(name,guide='',**fields):
            return dict(name=name,tvg_id=guide,raw_attrs={'tvg-'+k:v for k,v in fields.items()},
                        url='http://fixture.invalid/original')
        lineup={'good':row('News West','g'),'movie':row('Movie',language='en'),
                'regional':row('Prime',region='West'),'time':row('Golf',shift='0'),
                'id':row('Match','a'),'dupe':row('Music'),'unicode':row('Fu\u0301tbol'),
                'base':row('News'),'missing':row(''),'unmatched':row('Not Listed')}
        warn=Mock()
        for _ in range(2):self.pool.refresh(lineup,M['load_m3u'],warn)
        self.assertEqual(warn.call_count,2) # one primary and one source advisory, not per row
        self.assertNotIn('fixture.invalid',str(warn.call_args_list))
        self.assertIn('3 invalid',str(warn.call_args_list))
        self.assertIn('ambiguous',str(warn.call_args_list))
        self.assertEqual(self.pool.providers[0][1],{
            'good':'http://fixture.invalid/west','id':'http://fixture.invalid/match',
            'unicode':'http://fixture.invalid/sport'})
        for key in ('good','unicode','id'):
            route=self.pool.admit(key,lineup[key])
            route.release()
            self.assertTrue(route.take_next())
            self.assertEqual(route.url,self.pool.providers[0][1][key])
            route.release()

    def test_conflicting_identity_or_changed_primary_key_is_not_a_match(self):
        self.file.write_text('#EXTM3U\n#EXTINF:-1 tvg-id="east",News West\nhttp://fixture.invalid/b\n')
        conflict=dict(self.entry,tvg_id='west')
        pool=self.pool
        pool.refresh({'x':conflict},M['load_m3u'],Mock())
        self.assertFalse(pool.providers[0][1])
        pool.refresh(self.lineup,M['load_m3u'],self.fail)
        changed=pool.admit('xc-14',dict(self.entry,name='News East'))
        self.assertEqual(len(changed.options),1)
        changed.release()
        pool.refresh({'x':self.entry,'y':dict(self.entry,url='other')},M['load_m3u'],Mock())
        self.assertFalse(pool.providers[0][1])

    def test_refresh_does_not_block_early_tune_or_start_overlapping_loads(self):
        pool=failover.NativePool(self.cfg)
        app=M['XCstreamApp']()
        started=threading.Event()
        proceed=threading.Event()
        original=failover._fetch_backup
        def slow(*args):
            started.set()
            if not proceed.wait(4): raise AssertionError('blocked backup')
            return original(*args)
        def wait(_):
            self.assertTrue(started.wait(2))
            return app.wait.call_count==2
        app.wait=Mock(side_effect=wait)
        engine=M['EPGEngine']
        early=pool.admit('xc-14',self.entry.copy())
        self.assertEqual(len(early.options),1)
        with patch.dict(engine.refresh_cache_loop.__globals__,CFG=self.cfg,APP=app,
                        _state=NS(native_pool=pool),UPSTREAM_LINEUP=self.lineup,
                        _INITIAL_M3U_SNAPSHOT=None,CURRENT_EPG={},_XMLTV_EPG={},
                        _current_program_cache={},_resolve_provider_input=Mock(return_value=None)):
            with patch.object(failover,'_fetch_backup',side_effect=slow) as fetch:
                try:
                    engine.refresh_cache_loop()
                    fetch.assert_called_once()
                finally:
                    proceed.set()
                    app.join_workers(4)
                    app.request_shutdown()
        early.release()
        self.assertTrue(early.take_next())
        self.assertEqual(early.url,'http://fixture.invalid/b')
        early.release()

    def test_redundant_primary_url_and_identical_layout_different_urls(self):
        self.file.write_text('#EXTM3U\n#EXTINF:-1,News West\n'+self.entry['url']+'\n')
        self.pool.refresh(self.lineup,M['load_m3u'],self.fail)
        route=self.pool.admit('xc-14',self.entry)
        self.assertEqual(len(route.options),1)
        route.release()
        self.file.write_text(self.file.read_text().replace('/a\n','/b\n'))
        self.pool.refresh(self.lineup,M['load_m3u'],self.fail)
        new=self.pool.admit('xc-14',self.entry)
        self.assertEqual(len(new.options),2)
        new.release()


class External(unittest.TestCase):
    def setUp(self):
        self.api=Mock()
        self.api.endpoint.hostname='127.0.0.1'
        self.api.channel.return_value='guid'
        self.api.status.return_value=dict(url='one',stream_id=1,owner='a',started_at=7)
        self.api.rotate.return_value=dict(channel='guid',new_url='two',previous_stream_id=1,new_stream_id=2)
        self.handler=Mock(client_address=('127.0.0.1',42))
        self.old=StreamSource('first','News','one')
        self.new=StreamSource('second','News','two')
        self.registry=DispatchRegistry(self.api)
        self.link,first=self.registry.register('23',self.handler,self.old)
        self.assertTrue(first)
        self.addCleanup(self.registry.close,self.link)
        self.link._connected=Mock(return_value=True)
        self.t=NS(dispatch_link=self.link,session_gen=2,writer_gen=3,backend_mode='SLATE',secured=True,
                  status='OUTAGE',cleanup_scheduled=False,validator_dead_air=False,lock=threading.RLock(),
                  upstream_url='one',direct_source=self.old,matched_slate_profile=object())
        self.link.delivered=(2,3)
        self.link.hold_slate((2,3))
        self.warn=Mock()
        self.state=NS(lock=threading.Lock(),tuners={'T1':self.t})
        self.link.bind(self.state,self.t,2,self.warn)

    def tail(self):
        self.link.at_tail(self.t,2,self.warn)

    def test_only_exact_curl_can_replace_after_confirmed_slate(self):
        with ThreadPoolExecutor(max_workers=2) as workers:
            try:
                pending=workers.submit(self.tail)
                with self.link.cv:
                    self.assertTrue(self.link.cv.wait_for(lambda:self.link.expected,timeout=1))
                self.assertFalse(self.link.attach(Mock(client_address=('127.0.0.2',1)),self.new))
                other=Mock(client_address=('127.0.0.1',12))
                self.assertFalse(self.link.attach(other,self.old))
                attached=workers.submit(self.link.attach,other,self.new)
                pending.result(1)
                other.send_response.assert_called_once_with(200)
                self.assertEqual(self.t.upstream_url,'two')
                self.assertIsNone(self.t.matched_slate_profile)
                self.assertFalse(self.link.hold_slate((2,3)))
                self.tail()
                self.api.rotate.assert_called_once()
            finally:self.link.close()
            self.assertTrue(attached.result(1))

    def test_replacement_cannot_take_another_direct_reservation(self):
        self.state.tuners['T2']=NS(lock=threading.RLock(),direct_source=self.new)
        self.link.source=self.new
        with self.assertRaises(ConnectionAbortedError):
            self.link._replace_source(self.t,(2,3))
        self.assertIs(self.t.direct_source,self.old)
        self.assertEqual(self.t.upstream_url,'one')
        self.state.tuners['T2'].direct_source=None
        with self.assertRaises(ConnectionAbortedError):
            self.link._replace_source(self.t,(2,4))
        self.assertIs(self.t.direct_source,self.old)

    def test_no_backup_retains_route_once(self):
        self.api.rotate.return_value=None
        self.tail();self.tail()
        self.api.rotate.assert_called_once()
        self.assertEqual(self.t.direct_source,self.old)
        self.assertFalse(self.link.hold_slate((2,3)))

    def test_no_rotation_from_noncurrent_or_undelivered_generation(self):
        for attr,value in [('writer_gen',4),('session_gen',3),('secured',False),('status','IDLE'),
                           ('validator_dead_air',True),('cleanup_scheduled',True),('backend_mode','UPSTREAM')]:
            with patch.object(self.t,attr,value):
                self.tail()
        self.link.delivered=None
        self.tail()
        self.api.rotate.assert_not_called()

    def test_stale_while_checking_does_not_post(self):
        def stale(_):
            self.t.writer_gen+=1
            return self.api.status.return_value
        self.api.status.side_effect=stale
        self.tail()
        self.api.rotate.assert_not_called()

    def test_client_disconnect_never_rotates(self):
        self.link._connected.return_value=False
        with self.assertRaises(ConnectionAbortedError): self.tail()
        self.api.rotate.assert_not_called()

    def test_ambiguous_post_never_repeated(self):
        self.api.rotate.side_effect=ValueError()
        with self.assertRaises(ConnectionAbortedError): self.tail()
        self.tail()
        self.api.rotate.assert_called_once()
        self.assertEqual(self.t.upstream_url,'one')

    def test_stale_dispatcharr_identity_skips_rotation(self):
        self.link.identity=('guid','retired',7)
        self.tail()
        self.api.rotate.assert_not_called()

    def test_writer_drains_full_blocks_and_finishes_ts_packet_before_switch(self):
        self.api.rotate.return_value=None
        self.link.write(b'x'*65536)
        self.link.write(b'y')
        self.api.rotate.assert_not_called()
        self.link.write(b'z'*(-65537%188))
        self.api.rotate.assert_called_once()
        self.assertEqual(self.handler.wfile.write.call_count,3)

    def test_slow_reader_return_cannot_switch_after_deadline(self):
        self.link.deadline=0
        self.assertFalse(self.link.hold_slate((2,3)))
        self.tail()
        self.api.rotate.assert_not_called()

    def test_wrong_previous_stream_cannot_publish(self):
        self.api.rotate.return_value['previous_stream_id']=11
        with self.assertRaises(ConnectionAbortedError):self.tail()
        self.assertEqual(self.t.upstream_url,'one')
        self.assertFalse(self.link.rotating)

    def test_unchanged_direct_and_disabled_methods(self):
        c=ui.Config(direct_enabled=True,standard_m3u_enabled=False)
        self.assertEqual(interface_label(c),'Direct')
        self.assertEqual(failover.active(c),'Not Configured')
        self.assertEqual(failover.active(replace(c,failover_method='native')),'Not Configured')
        self.assertEqual(failover.active(replace(c,failover_method='dispatcharr')),'Not Configured')

    def test_invalid_channel_or_wrong_address_rejected(self):
        for number in ('../12','01','12/','0',''):
            with self.assertRaises(ValueError):self.registry.register(number,self.handler,self.old)
        with self.assertRaises(ValueError):
            self.registry.register('1',Mock(client_address=('127.0.0.2',1)),self.old)

    def test_token_endpoint_and_response_cannot_escape(self):
        api=DispatchAPI('http://127.0.0.1:9191','fixture-only')
        for value in ('https://example.invalid/?secret=x','ftp://host','http://name@host/'):
            with self.assertRaises(ValueError):DispatchAPI(value,'fixture-only')
        with patch('xcstream.dispatcharr.http.client.HTTPConnection') as conn:
            conn.return_value.request.side_effect=OSError('fixture-only')
            with self.assertRaisesRegex(ValueError,'Dispatcharr unavailable') as caught:
                api.verify()
            self.assertNotIn('fixture-only',str(caught.exception))
            conn.return_value.close.assert_called_once()


class Setup(ui.Fixture, unittest.IsolatedAsyncioTestCase):
    running = ui.KeyboardTests.running
    until = ui.KeyboardTests.until
    key = ui.KeyboardTests.key
    text = ui.KeyboardTests.text

    async def test_release_guard_preserves_settings_and_native_access(self):
        for initial in (False, True):
            stored = replace(self.cfg, direct_enabled=True, failover_method='dispatcharr',
                             dispatcharr_url='https://fixture.invalid', dispatcharr_token='fixture')
            self.session.candidate = stored
            with patch.object(DispatchAPI, 'verify') as verify:
                async with self.running(initial=initial):
                    if not initial:
                        await self.key('1')
                    self.assertEqual(failover.active(self.ui.cfg), 'Not Configured')
                    self.assertNotIn('Dispatcharr', interface_label(self.ui.cfg))
                    await self.key('5')
                    self.assertEqual([row[0] for row in self.ui.entries()], ['XCstream'])
                    await self.key('1')
                    self.assertEqual(self.ui.screen.name, 'XCstream Failover')
                    self.session.commit(self.ui.cfg)
                    self.assertEqual(ui.Config.load(str(self.path), strict=True, environment=False), stored)
                    verify.assert_not_called()

    # Retain coverage for the dormant integration without enabling it in release builds.
    @patch.object(failover, 'DISPATCHARR_AVAILABLE', True)
    async def test_verified_only_and_exclusive_in_both_modes(self):
        self.m3u.write_text('#EXTM3U\n#EXTINF:-1 tvg-chno="1",Name\nhttp://fixture.invalid/main\n')
        other=self.root/'alternate'
        other.write_text('#EXTM3U\n#EXTINF:-1 tvg-chno="1",Name\nhttp://fixture.invalid/b\n')
        for initial in (False,True):
            self.session.candidate=replace(self.cfg,direct_enabled=True,hdhomerun_enabled=True)
            async with self.running(initial=initial):
                if not initial:await self.key('1')
                self.assertIn('Not Configured',self.text())
                await self.key('5')
                self.assertEqual(self.ui.screen.name,'Failover')
                self.assertEqual([r[:2] for r in self.ui.entries()],
                                 [('XCstream','Not Configured'),('Dispatcharr','Not Configured')])
                await self.key('1')
                self.assertEqual(self.ui.entries(), [('Add Backup Source','',0)])
                for key in ('1','1','Pool\r','2','2',str(other)+'\r','3','2\r','\x1b'):
                    await self.key(key)
                self.assertEqual(self.ui.screen.name,'XCstream Failover',self.ui.message)
                self.assertEqual(self.ui.entries()[0][:2],('Pool','File'))
                self.assertEqual(interface_label(self.ui.cfg),'M3U · Direct · HDHomeRun · Failover')
                self.assertEqual(self.ui.cfg.native_backups[0]['limit'],2)
                backups = [dict(spec) for spec in self.ui.cfg.native_backups]
                self.assertEqual(self.ui.entries()[-1][0],'Disable')
                await self.keys('\x1b','2')
                self.assertEqual(self.ui.message,'Disable XCstream failover before configuring Dispatcharr.')
                self.assertEqual(self.ui.screen.name,'Failover')
                self.assertEqual(failover.active(self.ui.cfg),'XCstream')
                await self.keys('1','3')
                self.assertEqual(self.ui.entries()[0][:2],('XCstream','Disabled'))
                await self.key('2')
                self.assertEqual([r[:2] for r in self.ui.entries()],
                                 [('URL','Not Configured'),('API Token','Not Configured')])
                await self.key('1')
                await self.key('http://127.0.0.1:9191\r')
                self.assertTrue(self.ui.private_editor())
                await self.key('private-fixture')
                self.assertNotIn('private-fixture',self.text())
                with patch.object(DispatchAPI,'verify',side_effect=ValueError('Unavailable')):
                    await self.key('\r')
                self.assertEqual(self.ui.cfg.failover_method,'')
                self.assertFalse(self.ui.cfg.dispatcharr_token)
                self.assertEqual(self.ui.cfg.native_backups,backups)
                with patch.object(DispatchAPI,'verify') as verify:
                    await self.key('\r')
                    verify.assert_called_once()
                self.assertEqual(interface_label(self.ui.cfg),'M3U · Direct · HDHomeRun · Dispatcharr')
                self.assertNotIn('private-fixture',repr(self.ui.cfg))
                self.session.validate_save(self.ui.cfg)
                self.session.commit(self.ui.cfg)
                saved=ui.Config.load(str(self.path),strict=True,environment=False)
                self.assertEqual(saved.dispatcharr_token,'private-fixture')
                self.assertEqual(failover.active(saved),'Dispatcharr')
                self.assertEqual(saved.native_backups,backups)
                self.session.candidate = replace(saved)
                for _ in range(2):
                    self.assertEqual([r[1] for r in self.ui.entries()],['Disabled','Configured'])
                    await self.key('1')
                    self.assertEqual(self.ui.message,'Disable Dispatcharr failover before configuring XCstream.')
                    self.assertEqual(self.ui.cfg,saved)
                    await self.key('2')
                    self.assertEqual([r[:2] for r in self.ui.entries()],
                                     [('URL','Configured'),('API Token','Configured'),('Disable','')])
                    await self.key('3')
                    self.assertEqual([r[1] for r in self.ui.entries()],['Disabled','Disabled'])
                    self.assertEqual(interface_label(self.ui.cfg),'M3U · Direct · HDHomeRun')
                    await self.key('1')
                    self.assertEqual(self.ui.entries()[-1][0],'Enable')
                    await self.key('3')
                    self.assertEqual([r[1] for r in self.ui.entries()],['Configured','Disabled'])
                    self.assertEqual(self.ui.cfg,replace(saved,failover_method='native'))
                    await self.key('2')
                    self.assertEqual(self.ui.message,'Disable XCstream failover before configuring Dispatcharr.')
                    await self.keys('1','3','2')
                    self.assertEqual(self.ui.entries()[-1][0],'Enable')
                    with patch.object(DispatchAPI,'verify') as verify:
                        await self.key('3')
                        verify.assert_called_once()
                    self.assertEqual(self.ui.cfg,saved)
                await self.keys('2','3','\x1b')
                self.assertEqual(self.ui.entries()[-1][:2],('Failover','Disabled'))
                self.assertEqual(self.ui.cfg,replace(saved,failover_method=''))
                self.session.validate_save(self.ui.cfg)
                self.session.commit(self.ui.cfg)
                self.assertEqual(ui.Config.load(str(self.path),strict=True,environment=False),self.ui.cfg)
                self.assertEqual(failover.active(saved),'Dispatcharr')

    async def keys(self,*items):
        for item in items: await self.key(item)

    @patch.object(failover, 'DISPATCHARR_AVAILABLE', True)
    async def test_dispatcharr_url_validation_and_shared_notice(self):
        notice='Enter a valid URL beginning with http:// or https://.'
        for initial in (False,True):
            self.session.candidate=replace(self.cfg,direct_enabled=True)
            async with self.running(initial=initial):
                if not initial: await self.key('1')
                await self.keys('4','1','-\r')
                self.assertEqual(self.ui.editor.label,'Server URL')
                self.assertEqual(self.ui.contextual_status(),(notice,True))
                await self.keys('\x1b','\x1b','5','2','1')
                with patch.object(DispatchAPI,'verify') as verify:
                    for value in ('-', 'https://user:private@fixture.invalid', 'https://fixture.invalid?x=1'):
                        await self.key(value+'\r')
                        self.assertEqual(self.ui.editor.label,'URL')
                        if '?' in value:
                            self.assertIn('without credentials or parameters',self.ui.message)
                        else:
                            self.assertEqual(self.ui.contextual_status(),(notice,True))
                        self.assertFalse(self.ui.cfg.dispatcharr_url)
                        await self.key('\x15')  # Clear the invalid input, stay in this editor.
                    await self.key('https://fixture.invalid\r')
                    self.assertTrue(self.ui.private_editor())
                    verify.assert_not_called()
                await self.keys('\x1b','\x1b')
                self.assertFalse(self.ui.cfg.dispatcharr_url)
                self.assertIsNone(self.ui.editor)
                self.assertFalse(self.path.exists())

    @patch.object(failover, 'DISPATCHARR_AVAILABLE', True)
    async def test_dispatcharr_independent_edits_and_reverification(self):
        for initial in (False,True):
            stored=replace(self.cfg,direct_enabled=True,failover_method='dispatcharr',
                           dispatcharr_url='https://old.invalid',dispatcharr_token='old-fixture')
            self.session.candidate=stored
            async with self.running(initial=initial):
                if not initial: await self.key('1')
                await self.keys('5','2','1')
                with patch.object(DispatchAPI,'verify',side_effect=ValueError(
                        'https://example.invalid/private token=secret-fixture')):
                    await self.key('https://new.invalid\r')
                self.assertIs(self.ui.cfg,stored)
                self.assertEqual(self.ui.editor.label,'URL')
                for private in ('example.invalid','private','secret-fixture'):
                    self.assertNotIn(private,self.ui.message)
                with patch.object(DispatchAPI,'request',autospec=True,return_value={'channels':[]}) as check:
                    await self.key('\r')
                    self.assertEqual(self.ui.cfg,replace(stored,dispatcharr_url='https://new.invalid'))
                    await self.keys('2','2')
                    self.assertTrue(self.ui.private_editor())
                    self.assertNotIn('old-fixture',self.text())
                    await self.key('new-fixture\r')
                    self.assertEqual([(api.endpoint.hostname,api.token,path)
                                      for (api,path),_ in check.call_args_list],
                                     [('new.invalid','old-fixture','/proxy/ts/status'),
                                      ('new.invalid','new-fixture','/proxy/ts/status')])
                    self.assertEqual(self.ui.cfg.dispatcharr_token,'new-fixture')
                    await self.keys('2','3','2','1','https://third.invalid\r')
                    self.assertEqual(self.ui.entries()[1][1],'Disabled')
                    self.assertEqual(self.ui.cfg.dispatcharr_url,'https://third.invalid')
                    self.assertEqual(check.call_count,3)
                with patch.object(DispatchAPI,'verify',side_effect=ValueError('Unavailable')):
                    await self.keys('2','3')
                self.assertEqual(self.ui.message,'Unavailable')
                self.assertEqual(self.ui.cfg.failover_method,'')
                self.assertEqual(self.ui.entries()[-1][0],'Enable')
                await self.keys('\x1b','\x1b','2','5','2')
                self.assertEqual(self.ui.message,'Enable Direct to use Dispatcharr.')
                self.assertEqual(self.ui.cfg.dispatcharr_token,'new-fixture')
                self.assertFalse(self.path.exists())

    async def test_backup_edit_remove_readd_and_duplicates(self):
        async with self.running():
            await self.keys('1','5','1','1','1','\r')
            self.assertIn('Enter a backup name',self.ui.message)
            self.assertEqual(self.ui.cfg.native_backups,[])
            await self.keys('Main\r','2')
            self.assertEqual([row[0] for row in self.ui.entries()],['Xtream Codes','File','URL'])
            await self.keys('2',str(self.m3u)+'\r')
            self.assertEqual(self.ui.message,'Already configured as the primary source.')
            self.assertEqual(self.ui.cfg.native_backups[0]['pool'],'Main')
            await self.keys('3','0\r')
            self.assertIn('Minimum',self.ui.message)
            await self.keys('\x1b','3','4\r','\x1b','2','1','mAIN\r')
            self.assertIn('unique',self.ui.message)
            self.assertEqual(len(self.ui.cfg.native_backups),1)
            b=self.root/'second'
            b.write_text(self.m3u.read_text().replace('/live','/other'))
            await self.keys('\x1b','1','Two\r','2','2',str(b)+'\r')
            self.assertEqual(self.ui.message,'Source: Verified')
            await self.key('\x1b')
            for i in range(3,6):
                await self.keys(str(i),'1',f'Backup {i}\r','2','2',str(b)+'\r')
                self.assertEqual(self.ui.message,'Already configured as a backup source.')
                await self.key('\x1b')
            self.assertEqual(len(self.ui.cfg.native_backups),5)
            self.assertEqual(len(self.ui.entries()),6)
            self.assertEqual(self.ui.entries()[-1][0],'Disable')
            self.assertNotIn('Add Backup',self.text())
            self.assertNotIn('Primary connections',self.text())
            await self.keys('2','4')
            self.assertIn('Add Backup Source',self.text())
            await self.keys('5','1','Two\r','2','2',str(b)+'\r','1','Last\r','\x1b')
            self.assertEqual([row[0] for row in self.ui.entries()],
                             ['Main','Backup 3','Backup 4','Backup 5','Last','Disable'])
            self.assertEqual(self.ui.cfg.native_backups[0]['limit'],4)
            self.session.validate_save(self.ui.cfg)
            self.session.commit(self.ui.cfg)
            saved=ui.Config.load(str(self.path),strict=True,environment=False)
            self.assertEqual(saved.native_backups,self.ui.cfg.native_backups)
            await self.key('\x1b')
            self.assertEqual(self.ui.entries()[0][:2],('XCstream','Configured'))

    @staticmethod
    def wait_for_cancel(*args,**kwargs):
        from xcstream.input_sources import check_input_cancelled
        for _ in range(200):
            check_input_cancelled()
            threading.Event().wait(.01)
        raise AssertionError('verification cancellation not detected')

    @patch.object(failover, 'DISPATCHARR_AVAILABLE', True)
    async def test_disabled_edits_cancel_retry_and_save(self):
        stored=replace(self.cfg,direct_enabled=True,dispatcharr_token='saved-fixture',
                       dispatcharr_url='https://fixture.invalid',
                       native_backups=[dict(pool='First',playlist=str(self.m3u),limit=2)])
        self.session.commit(stored)
        async with self.running():
            await self.keys('1','5','1','1','3','4\r','\x1b')
            self.assertEqual(self.ui.entries()[-1][0],'Enable')
            self.assertEqual(self.ui.cfg.native_backups[0]['limit'],4)
            await self.keys('\x1b','2','2')
            with patch.object(DispatchAPI,'verify',side_effect=self.wait_for_cancel):
                self.pipe.send_text('replacement-fixture\r')
                await self.until(lambda:self.ui.busy and self.ui.check_cancel is not None)
                self.pipe.send_text('\x1b')
                await self.until(lambda:'Check canceled' in self.ui.message)
            self.assertTrue(self.ui.private_editor())
            self.assertEqual(self.ui.cfg.dispatcharr_token,'saved-fixture')
            self.assertEqual(ui.Config.load(str(self.path),strict=True,environment=False),stored)
            with patch.object(DispatchAPI,'verify') as verify:
                await self.key('\r')
                verify.assert_called_once()
            self.assertEqual(self.ui.cfg.dispatcharr_token,'replacement-fixture')
            self.assertEqual([r[1] for r in self.ui.entries()],['Disabled','Disabled'])
            await self.keys('\x1b','\x1b','s','\r')
            self.assertTrue(self.ui.saved)
            self.assertEqual(ui.Config.load(str(self.path),strict=True,environment=False),self.ui.cfg)

    async def test_backup_cancellation_preserves_prior_source(self):
        self.session.candidate=replace(self.cfg,failover_method='native',
            native_backups=[dict(pool='First',playlist=str(self.m3u),limit=2)])
        async with self.running():
            original=self.ui.cfg
            await self.keys('1','5','1','1','2','3')
            with patch.object(self.session,'verify_source',side_effect=self.wait_for_cancel):
                self.pipe.send_text('http://fixture.invalid/test\r')
                await self.until(lambda:self.ui.busy and self.ui.check_cancel is not None)
                self.pipe.send_text('\x1b')
                await self.until(lambda:'Check canceled' in self.ui.message)
            self.assertIs(self.ui.cfg,original)
            self.assertEqual(self.ui.cfg.native_backups[0]['playlist'],str(self.m3u))
            self.assertFalse(self.path.exists())

    async def test_http_xtream_and_url_backups_in_both_modes(self):
        import test_remote_inputs as remote
        server=remote.RemoteInputTests()
        server.setUpClass()
        server.setUp()
        self.addCleanup(server.doCleanups)
        for initial in (False,True):
            self.session.candidate=replace(self.cfg)
            async with self.running(initial=initial):
                if not initial:await self.key('1')
                await self.keys('5','1','1','1','XC\r','2','1',server.url+'\r','account\r')
                self.assertTrue(self.ui.private_editor())
                await self.key('password')
                self.assertNotIn('password',self.text())
                await self.key('\r')
                self.assertEqual(self.ui.screen.name,'Backup',self.ui.message)
                self.assertEqual(self.ui.entries()[1][1],'Xtream Codes')
                await self.keys('3','5\r','\x1b','2','1','Playlist\r','2','3',server.url+'/lineup\r')
                self.assertEqual(self.ui.entries()[1][1],'URL')
                self.assertEqual(self.ui.cfg.native_backups[0]['limit'],5)
                self.assertEqual(self.ui.cfg.m3u_path,str(self.m3u))
                self.assertFalse(self.ui.cfg.xtream_server)
                self.guide.assert_not_called()
                self.assertFalse(self.session.verification)
                original=self.ui.cfg
                await self.keys('2','3',server.url+'/bad\r')
                self.assertIs(self.ui.cfg,original)
                self.assertTrue(self.ui.warning)
                await self.keys('\x1b','\x1b','\x1b','1','2','1','\r','\r','wrong\r')
                self.assertIn('Authentication',self.ui.message)
                self.assertIs(self.ui.cfg,original)
                self.assertNotIn('wrong',self.ui.message)
                self.assertNotIn('password',repr(self.ui.cfg))
                self.session.commit(self.ui.cfg)
                saved=ui.Config.load(str(self.path),strict=True,environment=False)
                pool=failover.NativePool(saved)
                lineup=M['load_m3u'](str(self.m3u))
                pool.refresh(lineup,M['load_m3u'],self.fail)
                route=pool.admit('c',lineup['c'])
                self.assertEqual(len(route.options),3)
                self.assertTrue(route.options[1][1].endswith('/42.ts'))
                self.assertTrue(route.options[2][1].endswith('/live.ts'))
                route.release()
                warnings=Mock()
                server.broken=True
                for _ in range(2):pool.refresh(lineup,M['load_m3u'],warnings)
                server.broken=False
                self.assertEqual(warnings.call_count,2)
                self.assertNotIn('password',str(warnings.call_args_list))
                retained=pool.admit('c',lineup['c'])
                self.assertEqual(len(retained.options),3)
                retained.release()
                self.assertEqual(sum(pool.used.values()),0)

    @patch.object(failover, 'DISPATCHARR_AVAILABLE', True)
    async def test_cancel_does_not_commit_token(self):
        self.session.candidate=replace(self.cfg,direct_enabled=True)
        async with self.running(initial=True):
            for k in ('5','2','2','secret-fixture\r','\x1b','\x1b'):
                await self.key(k)
            self.assertEqual(self.ui.cfg.dispatcharr_token,'')
            self.assertFalse(self.path.exists())
