"""Guide-size advisory and summary rules; disposable Setup only."""
from dataclasses import replace
import io
import unittest
from unittest.mock import Mock, patch

import test_setup_fullscreen as base
from xcstream import input_sources as inputs
from xcstream.source_setup import source_key

MIB = 1024 * 1024
NOTICE = 'Large guide detected (156 MiB). Processing may impact performance on slower systems.'


class GuideSizes(base.Fixture, unittest.TestCase):
    def test_setup_url_and_runtime_xml_only_remove_cap(self):
        from xcstream.setup import validate_input_file
        with patch('xcstream.setup.download', return_value=self.xml.read_bytes()) as fetch:
            self.assertEqual(validate_input_file('https://fixture.invalid/guide','xmltv_path'), self.xml.stat().st_size)
            fetch.assert_called_once_with('https://fixture.invalid/guide', limit=None)
        with patch('xcstream.setup.download', return_value=self.m3u.read_bytes()) as fetch:
            validate_input_file('https://fixture.invalid/list','m3u_path')
            fetch.assert_called_once_with('https://fixture.invalid/list', limit=None)
        cfg = replace(self.cfg, epg_source='xmltv', xmltv_path='https://fixture.invalid/guide')
        with patch.object(inputs, 'download', return_value=self.xml.read_bytes()) as fetch:
            inputs.resolve_input(cfg, 'xml', self.root, lambda p: base.MODULE['EPGEngine']._canonical_guide(p))
            self.assertIsNone(fetch.call_args.kwargs['limit'])
        cfg = replace(cfg, epg_source='xtream', xtream_server='https://fixture.invalid',xtream_username='u',xtream_password='p')
        with patch.object(inputs, 'download', return_value=self.xml.read_bytes()) as fetch:
            self.assertEqual(base.MODULE['_verify_setup_guide'](cfg), self.xml.stat().st_size)
            self.assertIsNone(fetch.call_args.kwargs['limit'])

    def test_unlimited_length_checks_timeout_and_cancellation_remain(self):
        class Response(io.BytesIO):
            status = 200
            def getheader(self, name, default=None): return '10' if name=='Content-Length' else default
            def read1(self, size): return self.read(size)
        with patch.object(inputs,'open_http',return_value=Response(b'x')):
            with self.assertRaises(inputs.InputDownloadError) as raised:
                inputs.download('https://fixture.invalid/xml',limit=None)
        self.assertEqual(raised.exception.kind,'incomplete')
        with patch.object(inputs,'open_http',return_value=Response(b'x')), \
             patch.object(inputs.time,'monotonic',side_effect=[0,31,31]):
            with self.assertRaises(inputs.InputDownloadError) as raised:
                inputs.download('https://fixture.invalid/xml',limit=None)
        self.assertEqual(raised.exception.kind,'timeout')
        self.assertEqual((inputs.MAX_INPUT,inputs.TIMEOUT,inputs.DEADLINE),(128*MIB,5,30))


class GuideUI(base.Fixture, unittest.IsolatedAsyncioTestCase):
    running = base.KeyboardTests.running
    until = base.KeyboardTests.until
    key = base.KeyboardTests.key

    async def test_provider_threshold_verified_and_summary_suppression_both_modes(self):
        for initial in (False,True):
            for size in (127*MIB,128*MIB,156*MIB):
                self.session.candidate = replace(self.cfg, live_source='xtream',epg_source='none',
                    xtream_server='https://fixture.invalid',xtream_username='u',xtream_password='p')
                self.session.verify_guide = Mock(return_value=size)
                self.session.verification[source_key(self.session.candidate)]='Verified'
                async with self.running(initial=initial):
                    await self.key(' ' if initial else '2');await self.key('1')
                    self.assertEqual(self.ui.message, NOTICE if size>128*MIB else 'Guide: Verified')
                    self.assertEqual(self.ui.warning,size>128*MIB)
                    self.assertIs(self.ui.guide_result(self.ui.cfg),True)
                    self.ui.push('Configuration Summary')
                    self.assertEqual(self.ui.contextual_status(),('',False))
                    # Optional provider failure stays on Guide, never Summary.
                    key=('https://fixture.invalid','u','p')
                    self.ui._guide_checks[key]='Guide verification failed: fixture'
                    self.assertEqual(self.ui.contextual_status(),('',False))

    async def test_file_url_sizes_and_initial_auto_provider_advisory(self):
        for initial in (False,True):
            self.session.candidate=replace(self.cfg,epg_source='none')
            async with self.running(initial=initial):
                await self.key(' ' if initial else '2')
                for number,location in (('1',str(self.xml)),('2','https://fixture.invalid/guide')):
                    await self.key(number)
                    with patch('xcstream.setup.validate_input_file',return_value=156*MIB):
                        await self.key(location+'\r')
                    self.assertEqual(self.ui.message,NOTICE);self.assertTrue(self.ui.warning)
                    self.assertEqual(self.ui.cfg.epg_source,'xmltv')
            self.session.candidate=replace(self.cfg,m3u_path='',epg_source='auto')
            self.session.verify_source=Mock();self.session.verify_guide=Mock(return_value=156*MIB)
            async with self.running(initial=initial):
                if initial: await self.key(' ')
                else: await self.key('1');await self.key('4')
                await self.key('1');await self.key('https://fixture.invalid\r');await self.key('u\r');await self.key('p\r')
                self.assertEqual(self.ui.message,NOTICE);self.assertTrue(self.ui.warning)
                self.assertEqual(self.session.verification[source_key(self.ui.cfg)],'Verified')
                self.assertIs(self.ui.guide_result(self.ui.cfg),True)

    async def test_summary_exact_unverified_warning_and_direct_only_exception(self):
        for initial in (False,True):
            self.session.candidate=replace(self.cfg,m3u_path='https://fixture.invalid/new-source')
            async with self.running(initial=initial):
                self.ui.push('Configuration Summary')
                for status in ('','Unavailable','Not Verified'):
                    self.session.verification[source_key(self.ui.cfg)]=status
                    self.assertEqual(self.ui.contextual_status(),('Source: Not Verified. Channels may be unavailable.',True))
                    self.assertEqual(self.ui.status()[0][0],'class:warning')
                self.session.verification[source_key(self.ui.cfg)]='Verified'
                self.assertEqual(self.ui.contextual_status(),('',False))
                self.session.candidate=replace(self.ui.cfg,standard_m3u_enabled=False,direct_enabled=True)
                self.session.verification.clear()
                self.assertEqual(self.ui.contextual_status(),('',False))


if __name__=='__main__': unittest.main()
