"""Setup-only presentation contracts; synthetic inputs and real keyboard journeys."""
from dataclasses import asdict, replace
import unittest
from unittest.mock import Mock, patch

import test_setup_fullscreen as base
from xcstream import input_sources as inputs
from xcstream.setup import GuideVerificationError, verification_failure_message, validate_input_file, setup_validation_message, media_correction
from xcstream.source_setup import source_key

MIB=1048576
SUFFIX='Processing may impact performance on slower systems.'
CATALOG='Large provider catalog detected (38 MiB). '+SUFFIX
GUIDE='Large guide detected (156 MiB). '+SUFFIX
COMBINED='Large catalog (38 MiB) and guide (156 MiB) detected. '+SUFFIX


class PresentationMessages(base.Fixture,unittest.TestCase):
    def test_source_url_rejected_content_uses_existing_check_without_second_download(self):
        cfg=replace(self.cfg,live_source='m3u',m3u_path='https://fixture.invalid/feed?password=synthetic')
        for payload,expected in ((self.xml.read_bytes(),'Expected an M3U playlist, not an XMLTV guide.'),
                                 (b'unrecognized','No valid M3U playlist found.'),
                                 (b'#EXTM3U\n','Source: Unavailable. No usable channels found.')):
            with patch.object(inputs,'download',return_value=payload) as fetch:
                with self.assertRaises(ValueError) as caught:base.MODULE['_verify_setup_source'](cfg)
            self.assertEqual(verification_failure_message(caught.exception),expected)
            fetch.assert_called_once_with(cfg.m3u_path,limit=None)
        with patch.object(inputs,'download',return_value=self.m3u.read_bytes()),patch('xcstream.setup.validate_input_file') as sniff:
            base.MODULE['_verify_setup_source'](cfg)
            sniff.assert_not_called()  # Successful sources keep the exact existing path.

    def test_exact_existing_failure_categories_and_secret_safety(self):
        cases={
            'timeout':'Request timed out.', 'transport':'Could not retrieve {object}.',
            'auth':'Authentication or access denied.', 'data':'Invalid or malformed {data}.',
            'encoding':'Unsupported response encoding.', 'incomplete':'Incomplete download.',
            'capacity':'Another input check is busy.', 'http':'HTTP error (503).',
            'unknown':'Verification failed.', 'empty':'No usable {items} found.'}
        for guide in (False,True):
            subject='Guide' if guide else 'Source'
            for kind,detail in cases.items():
                expected=subject+': Unavailable. '+detail.format(object=subject.lower(),
                    data='XMLTV data' if guide else 'source data',items='programs' if guide else 'channels')
                self.assertEqual(str(GuideVerificationError(kind,503,subject=subject)),expected)
                if kind=='empty' and not guide:
                    exc=ValueError('The selected source contains no usable Live TV channels.')
                elif kind=='empty':exc=GuideVerificationError('empty')
                else:exc=inputs.InputDownloadError('https://secret.invalid/u/password',kind=kind,status=503 if kind=='http' else None)
                self.assertEqual(verification_failure_message(exc,guide=guide),expected)
                self.assertNotIn('Try again',expected)
            for code in (401,403):
                self.assertEqual(verification_failure_message(inputs.InputDownloadError('secret',kind='http',status=code),guide=guide),
                    subject+': Unavailable. Authentication or access denied.')
        # Existing generic ValueError/data and empty-catalog classification is unchanged.
        self.assertEqual(verification_failure_message(ValueError('Xtream live lineup is empty')),
                         'Source: Unavailable. Invalid or malformed source data.')

    def test_content_validation_without_extensions_and_specific_mismatches(self):
        for key,valid,wrong,wrong_message,unknown in (
            ('m3u_path',self.m3u.read_bytes(),self.xml.read_bytes(),
             'Expected an M3U playlist, not an XMLTV guide.','No valid M3U playlist found.'),
            ('xmltv_path',self.xml.read_bytes(),self.m3u.read_bytes(),
             'Expected an XMLTV guide, not an M3U playlist.','No valid XMLTV guide found.')):
            path=self.root/'no-extension'
            for remote in (False,True):
                for payload,expected in ((valid,None),(wrong,wrong_message),(b'unrecognized',unknown)):
                    path.write_bytes(payload)
                    with patch('xcstream.setup.download',return_value=payload):
                        value='https://fixture.invalid/input?password=synthetic' if remote else str(path)
                        if expected:
                            with self.assertRaises(ValueError) as caught:validate_input_file(value,key)
                            self.assertEqual(str(caught.exception),expected)
                            self.assertEqual(verification_failure_message(caught.exception,guide=key=='xmltv_path'),expected)
                        else:self.assertEqual(validate_input_file(value,key),len(payload))

    def test_reworded_shared_errors_keep_runtime_rejections(self):
        for url in ('ftp://fixture.invalid','https://u:p@fixture.invalid','https://fixture.invalid/#x','https://fixture.invalid/a b'):
            with self.assertRaises(ValueError) as caught:inputs.checked_url(url)
            self.assertEqual(str(caught.exception),'Expected an HTTP(S) URL without userinfo, fragments or whitespace.')
            self.assertEqual(verification_failure_message(caught.exception),'Enter a valid URL beginning with http:// or https://.')
        self.assertEqual(setup_validation_message('Unclosed path quote. Enter one file or directory.'),
                         'Check the file or folder path for missing quotation marks.')
        self.assertEqual(setup_validation_message('Invalid file path. Use an absolute path or ~/ for your home directory.'),
                         'Enter a valid file or folder path.')
        self.assertEqual(media_correction('executable does not identify as ffprobe'),'The selected file is not the expected media tool.')
        self.assertEqual(media_correction('h264 MPEG-TS stream copy and processing-progress reporting: bad'),
                         'MPEG-TS stream-copy test failed.')


class AdvisoryJourneys(base.Fixture,unittest.IsolatedAsyncioTestCase):
    running=base.KeyboardTests.running
    key=base.KeyboardTests.key
    until=base.KeyboardTests.until
    text=base.KeyboardTests.text

    async def enter_provider(self,initial):
        if not initial:await self.key('1')
        await self.key('4');await self.key('1')
        await self.key('\r');await self.key('\r');await self.key('\r')

    def configure(self,guide='auto'):
        self.session.candidate=replace(self.cfg,live_source='xtream',epg_source=guide,xmltv_path='',
            xtream_epg_enabled=False,xtream_server='https://fixture.invalid',xtream_username='synthetic-user',xtream_password='synthetic-password')
        self.session.verification.clear()

    async def test_automatic_pair_advisories_failures_and_summary_both_modes(self):
        for initial in (False,True):
            for catalog,guide,expected in (
                (38,156,COMBINED),(38,128,CATALOG),(32,156,GUIDE),
                (32,128,'Source: Verified · Guide: Xtream Codes'),
                (38,None,CATALOG+' Guide: Unavailable. Request timed out.'),
                (32,None,'Source: Verified · Guide: Unavailable. Request timed out.')):
                self.configure();self.session.verify_source=Mock(return_value=catalog*MIB)
                self.session.verify_guide=Mock(side_effect=GuideVerificationError('timeout')) if guide is None else Mock(return_value=guide*MIB)
                async with self.running(initial=initial):
                    await self.enter_provider(initial)
                    self.assertEqual(self.ui.message,expected)
                    warning=catalog>32 or guide is None or guide>128
                    self.assertEqual(self.ui.warning,warning)
                    self.assertEqual(self.ui.status()[0][0],'class:warning' if warning else 'class:secondary')
                    self.assertEqual(self.session.verification[source_key(self.ui.cfg)],'Verified')
                    self.assertEqual(self.ui.cfg.epg_source,'xtream')
                    self.session.verify_source.assert_called_once();self.session.verify_guide.assert_called_once()
                    # Actual formatted screen/status output at normal and narrow widths.
                    for width in (80,45):
                        self.out.columns=width
                        self.assertNotIn('synthetic-password',self.text()+str(self.ui.status()))
                        self.assertTrue(all(len(line)<=width-8 for _,text in self.ui.status() for line in text.splitlines()))
                    self.ui.push('Configuration Summary')
                    self.assertEqual(self.ui.contextual_status(),('',False))
                    self.assertNotIn('Large ',self.text())

    async def test_independent_catalog_guide_checks_never_combine_both_modes(self):
        for initial in (False,True):
            self.configure('xtream');self.session.verify_source=Mock(return_value=38*MIB)
            self.session.verify_guide=Mock(return_value=156*MIB)
            async with self.running(initial=initial):
                await self.enter_provider(initial)
                self.assertEqual(self.ui.message,CATALOG);self.session.verify_guide.assert_not_called()
                self.ui.push('Guide');await self.key('1')
                self.assertEqual(self.ui.message,GUIDE);self.assertIs(self.ui.guide_result(self.ui.cfg),True)
                self.ui.push('Source');await self.key('1')
                await self.key('\r');await self.key('\r');await self.key('\r')
                self.assertEqual(self.ui.message,CATALOG);self.session.verify_guide.assert_called_once()

    async def test_failure_menu_all_actions_and_independent_guide_failure_both_modes(self):
        for initial in (False,True):
            self.configure('none');self.session.verify_source=Mock(side_effect=inputs.InputDownloadError('synthetic-password',kind='http',status=503))
            async with self.running(initial=initial):
                await self.enter_provider(initial)
                before=asdict(self.ui.cfg)
                self.assertEqual(self.ui.screen.name,'Source unavailable')
                self.assertEqual([r[0] for r in self.ui.entries()],['Try Again','Change Source','Continue Without Verification','Enter Login Again'])
                self.assertEqual(self.ui.message,'Source: Unavailable. HTTP error (503).')
                await self.key('1');self.assertEqual(self.session.verify_source.call_count,2)
                await self.key('2');self.assertEqual(self.ui.screen.name,'Source')
                self.assertEqual(asdict(self.ui.cfg),before)
                await self.key('1');await self.key('\r');await self.key('\r');await self.key('\r')
                await self.key('3')
                self.assertEqual(self.session.verification[source_key(self.ui.cfg)],'Not Verified')
                self.ui.push('Guide');await self.key('3')
                with patch('xcstream.setup.download',side_effect=inputs.InputDownloadError('synthetic-password',kind='auth',status=401)):
                    await self.key('https://fixture.invalid/guide?password=synthetic\r')
                self.assertEqual(self.ui.message,'Guide: Unavailable. Authentication or access denied.')
                self.assertEqual(self.ui.screen.name,'Guide');self.assertIsNotNone(self.ui.editor)
                self.assertEqual(self.session.verification[source_key(self.ui.cfg)],'Not Verified')
                await self.key('\x1b');self.ui.push('Configuration Summary')
                self.assertEqual(self.ui.contextual_status(),('Source: Not Verified. Channels may be unavailable.',True))
                await self.key('\r');self.assertTrue(self.ui.saved)

    async def test_editor_descriptions_and_local_guidance_both_modes(self):
        for initial in (False,True):
            async with self.running(initial=initial):
                for live in (True,False):
                    self.ui.push('Source' if live else 'Guide')
                    for kind in ('File','URL'):
                        await self.ui.select_source(kind,live=live)
                        self.assertEqual(self.ui.editor.title,('Source ' if live else 'Guide ')+kind)
                        self.assertEqual(self.ui.editor.help,'Channel playlist (M3U).' if live else 'TV guide (XMLTV).')
                        if kind=='URL':
                            await self.key('https://u:p@fixture.invalid\r')
                            self.assertEqual(self.ui.message,'Enter a valid URL beginning with http:// or https://.')
                            self.assertIsNotNone(self.ui.editor)
                        await self.key('\x1b')


if __name__=='__main__':unittest.main()
