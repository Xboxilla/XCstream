"""M3U advisory-only policy; no provider accounts or production launch."""
from dataclasses import replace
import unittest
from unittest.mock import Mock, patch

import test_setup_fullscreen as base
from xcstream import input_sources as inputs
from xcstream.setup import validate_input_file
from xcstream.source_setup import source_key

MIB = 1024 * 1024
NOTICE = 'Large playlist detected (156 MiB). Processing may impact performance on slower systems.'


class PlaylistLimits(base.Fixture, unittest.TestCase):
    def test_m3u_setup_runtime_and_json_api_unlimited(self):
        url='https://fixture.invalid/list'
        cfg=replace(self.cfg,live_source='m3u',m3u_path=url)
        with patch('xcstream.setup.download',return_value=self.m3u.read_bytes()) as fetch:
            self.assertEqual(validate_input_file(url,'m3u_path'),self.m3u.stat().st_size)
            fetch.assert_called_once_with(url,limit=None)
        with patch.object(inputs,'download',return_value=self.m3u.read_bytes()) as fetch:
            self.assertEqual(base.MODULE['_verify_setup_source'](cfg),self.m3u.stat().st_size)
            fetch.assert_called_once_with(url,limit=None)
        with patch.object(inputs,'download',return_value=self.m3u.read_bytes()) as fetch:
            path=inputs.resolve_input(cfg,'m3u',self.root,lambda p:base.MODULE['load_m3u'](str(p)))
            self.assertEqual(path.read_bytes(),self.m3u.read_bytes())
            fetch.assert_called_once_with(url,limit=None)
        provider=replace(cfg,xtream_server='https://fixture.invalid',xtream_username='u',xtream_password='p')
        with patch.object(inputs,'download',return_value=b'[]') as fetch:
            self.assertEqual(inputs.xtream_api(provider,'get_live_streams'),[])
            self.assertIsNone(fetch.call_args.kwargs['limit'])
        self.assertEqual((inputs.TIMEOUT,inputs.DEADLINE),(5,30))


class PlaylistUI(base.Fixture, unittest.IsolatedAsyncioTestCase):
    running=base.KeyboardTests.running
    until=base.KeyboardTests.until
    key=base.KeyboardTests.key

    async def test_file_url_thresholds_verified_amber_no_summary_repeat(self):
        for initial in (False,True):
            for number,value in (('2',str(self.m3u)),('3','https://fixture.invalid/list')):
                for size in (127*MIB,128*MIB,156*MIB):
                    self.session.candidate=replace(self.cfg,epg_source='none')
                    self.session.verify_source=Mock(return_value=size)
                    async with self.running(initial=initial):
                        if not initial: await self.key('1')
                        await self.key('4');await self.key(number);await self.key(value+'\r')
                        self.assertEqual(self.ui.message,NOTICE if size>128*MIB else 'Source: Verified')
                        self.assertEqual(self.ui.warning,size>128*MIB)
                        self.assertEqual(self.session.verification[source_key(self.ui.cfg)],'Verified')
                        self.ui.push('Configuration Summary')
                        self.assertEqual(self.ui.contextual_status(),('',False))

    async def test_failed_check_has_no_advisory_bypass_remains_unverified(self):
        for initial in (False,True):
            self.session.candidate=replace(self.cfg,epg_source='none')
            self.session.verify_source=Mock(side_effect=inputs.InputDownloadError('fixture',kind='incomplete'))
            async with self.running(initial=initial):
                if not initial: await self.key('1')
                await self.key('4');await self.key('3');await self.key('https://fixture.invalid/list\r')
                self.assertIn('Incomplete download',self.ui.message)
                self.assertNotIn('Large playlist',self.ui.message)
                await self.key('3')
                self.assertEqual(self.session.verification[source_key(self.ui.cfg)],'Not Verified')
                self.ui.push('Configuration Summary')
                self.assertEqual(self.ui.contextual_status(),('Source: Not Verified. Channels may be unavailable.',True))


if __name__=='__main__':unittest.main()
