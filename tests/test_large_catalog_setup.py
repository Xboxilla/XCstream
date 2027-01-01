"""Original JSON response sizes and safe advisory-only provider verification."""
from dataclasses import replace
import json
import threading
import unittest
from unittest.mock import Mock, patch

import test_setup_fullscreen as base
from xcstream import input_sources as inputs
from xcstream.source_setup import source_key

MIB=1024*1024
LOGIN=b'{"user_info":{"auth":1,"status":"Active"}}'
NOTICE='Large provider catalog detected (38 MiB). Processing may impact performance on slower systems.'
CATALOG=b'[{"stream_id":1,"name":"Fixture","epg_channel_id":"guide","category_id":"2"}]'


class CatalogPolicy(base.Fixture,unittest.TestCase):
    def provider(self):
        return replace(self.cfg,live_source='xtream',epg_source='none',
            xtream_server='https://fixture.invalid',xtream_username='fixture-user',xtream_password='fixture-secret')

    def test_original_json_size_not_generated_playlist_known_and_unknown_lengths(self):
        import io
        payload=CATALOG+b' '*4096
        for length in (True,False):
            class Response(io.BytesIO):
                status=200
                def getheader(self,name,default=None):
                    return str(len(self.getvalue())) if name=='Content-Length' and length else default
            with patch.object(inputs,'open_http',side_effect=[Response(LOGIN),Response(payload)]):
                self.assertEqual(base.MODULE['_verify_setup_source'](self.provider()),len(payload))
            metrics={}
            with patch.object(inputs,'download',return_value=payload) as fetch:
                playlist=inputs.live_playlist(self.provider(),diagnostics=metrics)
            self.assertEqual(metrics,{'catalog_bytes':len(payload),'catalog_counts':(0,0,0)})
            self.assertNotEqual(len(playlist),len(payload))
            self.assertIsNone(fetch.call_args.kwargs['limit'])
            self.assertIn(b'tvg-id="guide"',playlist)
            self.assertIn(b'group-title="2"',playlist)
        self.assertEqual((inputs.TIMEOUT,inputs.DEADLINE),(5,30))

    def test_invalid_catalog_preserves_cache_but_not_a_login_failure(self):
        cfg=self.provider();validate=lambda p:base.MODULE['load_m3u'](str(p))
        with patch.object(inputs,'download',side_effect=[LOGIN,CATALOG]):
            cache=inputs.resolve_input(cfg,'m3u',self.root,validate)
        original=cache.read_bytes()
        for bad in (b'{',b'null',b'{}',b'[]',b'[null]',
                    b'[{"stream_id":"invalid"}]'):
            warning=Mock()
            with patch.object(inputs,'download',side_effect=[LOGIN,bad,LOGIN,bad]):
                self.assertEqual(inputs.resolve_input(cfg,'m3u',self.root,validate,warning),cache)
                result=base.MODULE['_verify_setup_source'](cfg)
                self.assertTrue(result.advisory)
                self.assertEqual(result.size,len(bad))
            self.assertEqual(cache.read_bytes(),original)
            warning.assert_called_once()
            self.assertFalse(list((self.root/'inputs').glob('*.tmp')))

    def test_mixed_entries_keep_order_duplicate_urls_and_guide_associations(self):
        cfg=self.provider()
        rows=[None,{},'broken',{'stream_id':'not/a/path'}, {'stream_id':7,'name':'First','epg_channel_id':'a'},
              {'stream_id':'7','name':'Second','epg_channel_id':'b'}, {'stream_id':' 8 ','name':'  '},
              {'stream_id':9,'name':{},'stream_icon':[]}, {'stream_id':10,'name':'Name\ud800'}]
        metrics={}
        with patch.object(inputs,'download',side_effect=[LOGIN,json.dumps(rows).encode()]) as fetch:
            path=inputs.resolve_input(cfg,'m3u',self.root,Mock(),diagnostics=metrics)
        self.assertEqual(fetch.call_count,2)
        self.assertNotIn('action=',fetch.call_args_list[0].args[0])
        self.assertIn('action=get_live_streams',fetch.call_args_list[1].args[0])
        lineup=base.MODULE['load_m3u'](str(path))
        self.assertEqual(list(lineup),['xc-7','xc-7_2','xc-8','xc-9','xc-10'])
        self.assertEqual([row['name'] for row in lineup.values()],['First','Second','8','9','Name?'])
        self.assertEqual(lineup['xc-7']['url'],lineup['xc-7_2']['url'])
        self.assertEqual([lineup[k]['tvg_id'] for k in ('xc-7','xc-7_2')],['a','b'])
        self.assertEqual(metrics['catalog_counts'],(1,2,4))

    def test_authentication_must_be_explicit_and_precede_catalog(self):
        for login in (b'{}',CATALOG,b'{"user_info":{"auth":0}}',b'{"user_info":{"auth":"0"}}',
                      b'{"user_info":{"auth":1,"status":"Disabled"}}',OSError('fixture-secret')):
            with patch.object(inputs,'download',side_effect=[login]) as fetch:
                with self.assertRaises((ValueError,OSError)):
                    base.MODULE['_verify_setup_source'](self.provider())
                fetch.assert_called_once()

    @patch('xcstream.input_sources.SOURCE_INTERVAL', 0)  # each cycle downloads
    def test_corrections_follow_published_counts_not_response_or_file_identity(self):
        cfg=self.provider();m=base.MODULE;g=m['_load_initial_lineup'].__globals__
        a={'stream_id':7,'name':'A'};b=dict(a,name='B')
        # Same totals despite rename, changed totals with identical compiled bytes,
        # two unusable refreshes, unchanged recovery, clean reset, then recurrence.
        catalogs=[[a,a,None],[b,b,None],[b,b,None,None],[],[],[b,b,None,None],[b],[b,b,None,None]]
        downloads=[data for rows in catalogs for data in (LOGIN,json.dumps(rows).encode())]
        observed=[];logger=Mock();state=Mock()
        def wait(_):
            observed.append(tuple(row['name'] for row in g['UPSTREAM_LINEUP'].values()))
            return len(observed)==len(catalogs)
        app=Mock();app.wait.side_effect=wait;app.shutdown_event.is_set.return_value=False
        with patch.dict(g,CFG=cfg,APP=app,APP_DATA_DIR=self.root,log=logger,_state=state,
                        CURRENT_EPG={},_XMLTV_EPG={},_current_program_cache={},
                        wait_for_file_settle=Mock(return_value=True),generate_and_write_xcstream_m3u=Mock()), \
                patch.object(inputs,'download',side_effect=downloads) as fetch:
            g['UPSTREAM_LINEUP']=m['_load_initial_lineup']()
            m['EPGEngine'].refresh_cache_loop()
        self.assertEqual(fetch.call_count,len(downloads))
        self.assertEqual(observed,[('A','A')]+[('B','B')]*5+[('B',),('B','B')])
        warnings=[c.args[0] for c in logger.call_args_list if c.args[1]=='WARN']
        self.assertEqual(warnings,[inputs.catalog_advisory((1,0,1)),inputs.catalog_advisory((1,0,2)),
            'Xtream Codes: No usable streams — keeping previous lineup',inputs.catalog_advisory((1,0,2))])
        state.append_log.assert_called_once_with('M3U update restored — lineup refreshed','INFO',queue_it=False)

    def test_failed_publication_never_replaces_last_good_or_reports_unpublished_counts(self):
        cfg=self.provider();m=base.MODULE;g=m['_load_initial_lineup'].__globals__;logger=Mock()
        with patch.dict(g,CFG=cfg,APP_DATA_DIR=self.root,log=logger), \
                patch.object(inputs,'download',side_effect=[LOGIN,CATALOG,LOGIN,b'[null,{"stream_id":99}]']):
            good=m['_load_initial_lineup']()
            with patch.object(inputs.os,'replace',side_effect=OSError('fixture-secret')):
                self.assertEqual(m['_load_initial_lineup'](),good)
        self.assertEqual(list(good),['xc-1'])
        self.assertNotIn('fixture-secret',str(logger.call_args_list))
        self.assertNotIn('skipped',str(logger.call_args_list))
        self.assertFalse(list((self.root/'inputs').glob('*.tmp')))

    def test_cancelled_json_decode_cannot_publish_then_retry_works(self):
        cfg=self.provider();validate=lambda p:base.MODULE['load_m3u'](str(p))
        with patch.object(inputs,'download',side_effect=[LOGIN,CATALOG]):
            cache=inputs.resolve_input(cfg,'m3u',self.root,validate)
        original=cache.read_bytes();cancel=threading.Event();entered=threading.Event();release=threading.Event()
        finished=threading.Event();results=[];decode=json.loads
        def blocked_decode(payload):
            if payload==LOGIN:return decode(payload)
            entered.set()
            if not release.wait(3):raise AssertionError('decode release timed out')
            return decode(payload)
        def verify():
            try:
                with inputs.input_check_scope(cancel):
                    inputs.resolve_input(cfg,'m3u',self.root,validate,verification=True,diagnostics={})
            except BaseException as exc:results.append(type(exc))
            finally:finished.set()
        with patch.object(inputs,'download',side_effect=[LOGIN,CATALOG]),patch.object(inputs.json,'loads',side_effect=blocked_decode):
            worker=threading.Thread(target=verify);worker.start()
            try:
                self.assertTrue(entered.wait(2));cancel.set()
                self.assertFalse(finished.wait(.05),'must wait for the parser to finish safely')
            finally:release.set();worker.join(3)
        self.assertFalse(worker.is_alive());self.assertEqual(results,[inputs.InputCheckCancelled])
        self.assertEqual(cache.read_bytes(),original)
        self.assertFalse(list((self.root/'inputs').glob('*.tmp')))
        with patch.object(inputs,'download',side_effect=[LOGIN,CATALOG]):
            self.assertEqual(base.MODULE['_verify_setup_source'](cfg),len(CATALOG))


class CatalogUI(base.Fixture,unittest.IsolatedAsyncioTestCase):
    running=base.KeyboardTests.running
    until=base.KeyboardTests.until
    key=base.KeyboardTests.key

    async def open_provider(self,initial):
        if not initial:await self.key('1')
        await self.key('4');await self.key('1')
        await self.key('\r');await self.key('\r');await self.key('\r')

    def configure(self):
        self.session.candidate=replace(self.cfg,live_source='xtream',epg_source='none',
            xtream_server='https://fixture.invalid',xtream_username='fixture-user',xtream_password='fixture-secret')

    async def test_thresholds_amber_verified_no_summary_repeat_both_modes(self):
        for initial in (False,True):
            for size in (31*MIB,32*MIB,38*MIB):
                self.configure();self.session.verify_source=Mock(return_value=size)
                async with self.running(initial=initial):
                    await self.open_provider(initial)
                    self.assertEqual(self.ui.message,NOTICE if size>32*MIB else 'Source: Verified')
                    self.assertEqual(self.ui.warning,size>32*MIB)
                    self.assertEqual(self.session.verification[source_key(self.ui.cfg)],'Verified')
                    self.assertEqual(self.ui.status()[0][0],'class:warning' if size>32*MIB else 'class:secondary')
                    self.ui.push('Configuration Summary')
                    self.assertEqual(self.ui.contextual_status(),('',False))
                    self.session.verify_guide.assert_not_called()

    async def test_verified_with_warnings_both_modes(self):
        for initial in (False,True):
            for catalog,warning in ((b'[]','No usable streams'),(b'[null]','1 skipped'),
                    (b'[{"stream_id":1},{"stream_id":1}]','1 duplicate ID retained'),
                    (OSError('fixture-secret'),'Lineup unavailable')):
                self.configure()
                with patch.object(inputs,'download',side_effect=[LOGIN,catalog]):
                    async with self.running(initial=initial):
                        await self.open_provider(initial)
                        self.assertEqual(self.session.verification[source_key(self.ui.cfg)],'Verified')
                        self.assertTrue(self.ui.warning)
                        self.assertIn('Source: Verified',self.ui.message)
                        self.assertIn(warning,self.ui.message)
                        self.assertNotIn('fixture-secret',self.ui.message)
                        self.session.verify_guide.assert_not_called()

    async def test_denied_login_or_offline_can_bypass_and_save_both_modes(self):
        for initial in (False,True):
            for response in (b'{"user_info":{"auth":0}}', OSError('fixture-secret')):
                self.configure()
                key=source_key(self.session.candidate)
                self.session.verification[key]='Verified'
                with patch.object(inputs,'download',side_effect=[response]) as fetch:
                    async with self.running(initial=initial):
                        await self.open_provider(initial)
                        self.assertEqual(self.ui.screen.name,'Source unavailable')
                        self.assertEqual(self.session.verification[key],'Unavailable')
                        self.assertNotIn('fixture-secret',self.ui.message)
                        await self.key('3')
                        self.assertEqual(self.session.verification[key],'Not Verified')
                        await self.key('\x1b')
                        if initial:
                            for _ in range(5):await self.key(' ')
                        else:
                            await self.key('\x1b');await self.key('s')
                        self.assertEqual(self.ui.screen.name,'Configuration Summary')
                        await self.key('\r')
                        self.assertTrue(self.ui.saved)
                        self.assertEqual(source_key(base.Config.load(str(self.path),environment=False)),key)
                        fetch.assert_called_once()

    async def test_empty_catalog_and_failed_automatic_guide_are_independent(self):
        self.configure()
        self.session.candidate.epg_source='auto'
        with patch.object(inputs,'download',side_effect=[b'{"user_info":{"auth":"1"}}',b'[]',OSError('fixture-secret')]):
            async with self.running(initial=True):
                await self.open_provider(True)
                self.assertIn('Source: Verified',self.ui.message)
                self.assertIn('No usable streams',self.ui.message)
                self.assertIn('Guide: Unavailable',self.ui.message)
                self.assertNotIn('fixture-secret',self.ui.message)
                self.assertEqual(self.ui.cfg.epg_source,'xtream')
                self.assertEqual(self.session.verification[source_key(self.ui.cfg)],'Verified')

    async def test_failed_large_response_no_advisory_retry_then_save_no_refetch(self):
        for initial in (False,True):
            self.configure();self.session.verification.clear()
            self.session.verify_source=Mock(side_effect=[ValueError('invalid catalog'),38*MIB])
            async with self.running(initial=initial):
                await self.open_provider(initial)
                self.assertTrue(self.ui.warning);self.assertNotIn('Large provider',self.ui.message)
                await self.key('1')
                self.assertEqual(self.ui.message,NOTICE)
                self.assertEqual(self.session.verify_source.call_count,2)
                self.session.validate_save(self.ui.cfg);self.session.commit(self.ui.cfg)
                self.assertEqual(self.session.verify_source.call_count,2)
                self.assertEqual(base.Config.load(str(self.path),environment=False).live_source,'xtream')


if __name__=='__main__':unittest.main()
