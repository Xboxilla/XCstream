"""Final source/guide flow and URL verification; synthetic accounts only."""
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import threading
import unittest
from unittest.mock import Mock, patch

import test_setup_fullscreen as base
from xcstream import input_sources as inputs
from xcstream.setup import verification_failure_message
from xcstream.source_setup import source_key


class VerificationFixtures(base.Fixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        owner = self
        self.requests = []; self.code = 200; self.body = self.m3u.read_bytes(); self.short = False
        class Handler(BaseHTTPRequestHandler):
            def do_GET(h):
                owner.requests.append(h.path)
                h.send_response(owner.code)
                h.send_header('Content-Length', str(len(owner.body) + (10 if owner.short else 0)))
                h.end_headers(); h.wfile.write(owner.body)
            def log_message(*args): pass
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start(); self.addCleanup(self.close)
        self.url = f'http://127.0.0.1:{self.server.server_port}/input?username=synthetic-user&password=synthetic-secret&v=%2B'
        self.trial = replace(self.cfg, live_source='m3u', m3u_path=self.url)

    def close(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(2)

    def test_source_http_categories_survive_disposable_verification(self):
        for code in (401, 403, 404, 503):
            self.code = code
            with self.assertRaises(inputs.InputDownloadError) as caught:
                base.MODULE['_verify_setup_source'](self.trial)
            self.assertEqual(caught.exception.status, code)
            text = verification_failure_message(caught.exception)
            self.assertIn('Authentication' if code in (401,403) else f'HTTP error ({code})', text)
            for secret in (self.url, 'synthetic-user', 'synthetic-secret'): self.assertNotIn(secret, text)
        self.assertEqual(len(self.requests), 4)  # No automatic retries.

    def test_unchanged_urls_exact_and_downloaded_playlist_validated_once(self):
        source = self.session.source_location(self.trial, live=True, kind='URL', raw='')
        self.assertEqual(source.m3u_path, self.url)
        load = base.MODULE['load_m3u']
        with patch.dict(load.__globals__, load_m3u=Mock(wraps=load)):
            size = base.MODULE['_verify_setup_source'](source)
            load.__globals__['load_m3u'].assert_called_once()
            self.assertEqual(size, len(self.body))
        self.assertEqual(len(self.requests), 1)
        # Saved Enter and repasting the exact same URL request identical targets.
        pasted = self.session.source_location(source, live=True, kind='URL', raw=self.url)
        base.MODULE['_verify_setup_source'](pasted)
        self.assertEqual(self.requests[0], self.requests[1])
        self.body = self.xml.read_bytes()
        guide = replace(source, xmltv_path=self.url, epg_source='xmltv')
        with patch.object(base.MODULE['EPGEngine'], '_canonical_guide') as canonical:
            result = self.session.source_location(guide, live=False, kind='URL', raw='')
        self.assertEqual(result.xmltv_path, self.url)
        canonical.assert_not_called()  # Preserve the existing manual-URL validation contract.
        self.assertEqual(self.requests[0], self.requests[2])

    def test_incomplete_download_and_playlist_validation_are_distinct(self):
        self.short = True
        with self.assertRaises(inputs.InputDownloadError) as caught:
            base.MODULE['_verify_setup_source'](self.trial)
        self.assertEqual(caught.exception.kind, 'incomplete')
        self.assertIn('Incomplete download', verification_failure_message(caught.exception))
        self.short = False; self.body = b'#EXTM3U\n'
        with self.assertRaises(ValueError) as caught:
            base.MODULE['_verify_setup_source'](self.trial)
        self.assertIn('No usable channels found.', verification_failure_message(caught.exception))
        self.body = b'not XML'
        with self.assertRaises(ValueError) as caught:
            self.session.source_location(replace(self.trial, xmltv_path=self.url), live=False, kind='URL', raw='')
        self.assertEqual('No valid XMLTV guide found.', verification_failure_message(caught.exception, guide=True))

    def test_transport_failures_and_limits_unchanged_http_and_https(self):
        for scheme in ('http', 'https'):
            trial = replace(self.trial, m3u_path=f'{scheme}://fixture.invalid/get?password=synthetic-secret')
            for exc, expected in ((socket.timeout('synthetic-secret'), 'timed out'),
                                  (ConnectionError('synthetic-secret'), 'Could not retrieve')):
                with patch.object(inputs, 'open_http', side_effect=exc):
                    with self.assertRaises(inputs.InputDownloadError) as caught:
                        base.MODULE['_verify_setup_source'](trial)
                text = verification_failure_message(caught.exception)
                self.assertIn(expected, text); self.assertNotIn('synthetic-secret', text)
        self.assertEqual((inputs.TIMEOUT, inputs.DEADLINE, inputs.MAX_INPUT), (5, 30, 128*1024*1024))


class URLJourneys(base.Fixture, unittest.IsolatedAsyncioTestCase):
    running = base.KeyboardTests.running
    until = base.KeyboardTests.until
    key = base.KeyboardTests.key
    text = base.KeyboardTests.text
    url = 'https://fixture.invalid/get?username=synthetic-user&password=synthetic-secret&v=%2B'

    def test_missing_url_guidance_is_not_misreported_as_provider_failure(self):
        for guide in (False, True):
            for text,expected in (('Enter a complete HTTP(S) URL.', 'Enter a complete URL beginning with http:// or https://.'),
                         ('Expected an HTTP(S) URL without userinfo, fragments or whitespace.', 'Enter a valid URL beginning with http:// or https://.')):
                self.assertEqual(verification_failure_message(ValueError(text), guide=guide), expected)
            self.assertNotIn('synthetic-secret', verification_failure_message(ValueError(self.url), guide=guide))

    async def test_fresh_guided_xtream_then_back_to_file_or_url(self):
        for number, value in (('2', str(self.m3u)), ('3', self.url)):
            self.session.candidate = replace(self.cfg, m3u_path='', xmltv_path='', live_source='auto', epg_source='auto')
            self.session.verify_source = Mock(); self.session.verify_guide = Mock()
            async with self.running(initial=True):
                await self.key(' '); self.assertEqual(self.ui.screen.name, 'Source')
                self.assertTrue(self.ui.screen.guided)
                await self.key('1'); await self.key('https://fixture.invalid\r')
                await self.key('u\r'); await self.key('p\r')
                self.assertEqual(self.ui.cfg.epg_source, 'xtream')
                await self.key(' '); self.assertEqual(self.ui.screen.name, 'Guide')
                await self.key('\x1b'); self.assertEqual(self.ui.screen.name, 'Source')
                await self.key(number); await self.key(value+'\r')
                self.assertEqual(self.ui.screen.name, 'Source')
                self.assertEqual(self.ui.cfg.epg_source, 'none')
                await self.key(' '); self.assertEqual(self.ui.screen.name, 'Guide')
                self.assertEqual(self.ui.entries()[-1][:2], ('None', '✓'))

    async def test_cancelled_modification_preserves_source_guide_and_verification_both_modes(self):
        for initial in (False, True):
            for guide in (False, True):
                self.session.candidate = replace(self.cfg, live_source='xtream', epg_source='xtream',
                    xtream_epg_enabled=True, xmltv_path=self.url,
                    xtream_server='https://fixture.invalid', xtream_username='u', xtream_password='p')
                original = replace(self.session.candidate)
                self.session.verification[source_key(original)] = 'Verified'
                entered = threading.Event()
                def waiting(*args, **kwargs):
                    entered.set()
                    for _ in range(400):
                        inputs.check_input_cancelled()
                        threading.Event().wait(.01)
                    raise AssertionError('Cancellation did not reach worker')
                if not guide: self.session.verify_source = waiting
                with patch('xcstream.setup.download', side_effect=waiting):
                    async with self.running(initial=initial):
                        if guide: await self.key(' ' if initial else '2')
                        else:
                            if not initial: await self.key('1')
                            await self.key('4')
                        await self.key('3')
                        self.pipe.send_text(self.url+'&changed=yes\r')
                        await self.until(entered.is_set)
                        await self.key('\x1b')
                        self.assertEqual(self.ui.message, 'Check canceled. No changes applied.')
                        self.assertEqual(self.ui.cfg, original)
                        self.assertEqual(self.session.verification[source_key(original)], 'Verified')
                        self.assertTrue(self.ui.pending_check.done())
                        self.assertNotIn('synthetic-secret', self.ui.message)

    async def test_provider_to_file_and_url_both_modes_back_and_normal_progression(self):
        for initial in (False, True):
            for number, value in (('2', str(self.m3u)), ('3', self.url)):
                self.session.candidate = replace(self.cfg, live_source='xtream', epg_source='xtream',
                    xtream_epg_enabled=True, xmltv_path=str(self.xml),
                    xtream_server='https://fixture.invalid', xtream_username='u', xtream_password='p')
                self.session.verify_source = Mock(); self.session.verify_guide = Mock()
                async with self.running(initial=initial):
                    if not initial: await self.key('1')
                    await self.key('4')
                    # Actually revisit the configured Xtream credential waterfall.
                    await self.key('1'); await self.key('\r'); await self.key('\r'); await self.key('\r')
                    if initial:
                        await self.key('\x1b')  # Return to the guided Integration step.
                        await self.key(' '); self.assertEqual(self.ui.screen.name, 'Guide')
                        await self.key('\x1b'); await self.key('4')
                        self.assertEqual(self.ui.screen.name, 'Source')
                    await self.key(number); await self.key(value+'\r')
                    self.assertEqual(self.ui.screen.name, 'Source')
                    self.assertEqual((self.ui.cfg.live_source,self.ui.cfg.epg_source), ('m3u','none'))
                    self.assertFalse(self.ui.cfg.xtream_epg_enabled)
                    self.assertEqual((self.ui.cfg.xmltv_path,self.ui.cfg.xtream_username,self.ui.cfg.xtream_password),
                                     (str(self.xml),'u','p'))
                    self.assertNotIn('Choose a guide', self.ui.message)
                    if initial:
                        await self.key('\x1b')
                        await self.key(' '); self.assertEqual(self.ui.screen.name, 'Guide')
                        await self.key('\x1b'); await self.key('4')
                        self.assertEqual(self.ui.screen.name, 'Source')
                    else:
                        await self.key('\x1b'); self.assertEqual(self.ui.screen.name, 'Integration')

    async def test_external_guides_survive_source_switch_both_modes(self):
        for initial in (False, True):
            for guide in (str(self.xml), self.url):
                self.session.candidate = replace(self.cfg, live_source='xtream', epg_source='xmltv',
                    xmltv_path=guide, xtream_server='https://fixture.invalid', xtream_username='u',xtream_password='p')
                self.session.verify_source = Mock()
                async with self.running(initial=initial):
                    if not initial: await self.key('1')
                    await self.key('4'); await self.key('2'); await self.key(str(self.m3u)+'\r')
                    self.assertEqual((self.ui.cfg.epg_source,self.ui.cfg.xmltv_path), ('xmltv',guide))

    async def test_url_visible_editor_configured_selector_and_exact_enter_both_modes(self):
        for initial in (False, True):
            self.session.candidate = replace(self.cfg, live_source='m3u', m3u_path=self.url,
                                             epg_source='xmltv', xmltv_path=self.url)
            self.session.verify_source = Mock()
            async with self.running(initial=initial):
                if not initial: await self.key('1')
                await self.key('4')
                self.assertIn(('URL','✓','URL'), self.ui.entries()); self.assertNotIn('[Configured]', self.text()); self.assertNotIn('synthetic-secret', self.text())
                await self.key('3'); self.assertEqual(self.ui.editor.current, self.url)
                self.assertFalse(self.ui.private_editor())
                await self.key('\r'); self.assertEqual(self.ui.cfg.m3u_path, self.url)
                self.assertIn(('URL','✓','URL'), self.ui.entries()); self.assertNotIn('[Configured]', self.text())
                await self.key('3'); await self.key(self.url)
                await self.key('\x1b[D\x7f')  # Cursor left and backspace: no masking transitions.
                self.assertFalse(self.ui.private_editor())
                await self.key('\x1b'); self.assertEqual(self.ui.cfg.m3u_path, self.url)
                if initial:
                    await self.key('\x1b'); await self.key(' ')
                else:
                    await self.key('\x1b'); await self.key('\x1b'); await self.key('2')
                self.assertEqual(self.ui.screen.name, 'Guide'); self.assertIn(('URL','✓','URL'), self.ui.entries()); self.assertNotIn('[Configured]', self.text())
                await self.key('2'); self.assertEqual(self.ui.editor.current, self.url)
                with patch('xcstream.setup.download', return_value=self.xml.read_bytes()) as fetch:
                    await self.key('\r')
                fetch.assert_called_once_with(self.url, limit=None)
                self.assertEqual(self.ui.cfg.xmltv_path, self.url)
                self.assertIn(('URL','✓','URL'), self.ui.entries()); self.assertNotIn('[Configured]', self.text()); self.assertNotIn('synthetic-secret', self.ui.message)

    async def test_failed_revalidation_preserves_selected_urls_and_status_then_retry_save(self):
        for initial in (False, True):
            self.session.candidate = replace(self.cfg, live_source='m3u', m3u_path=self.url,
                                            epg_source='xmltv', xmltv_path=self.url)
            original = self.session.candidate
            self.session.verification[source_key(original)] = 'Verified'
            self.session.verify_source = Mock(side_effect=[inputs.InputDownloadError('synthetic-secret',kind='http',status=503), None])
            async with self.running(initial=initial):
                if not initial: await self.key('1')
                await self.key('4'); await self.key('3'); await self.key('\r')
                self.assertEqual(self.ui.cfg, original)
                self.assertEqual(self.session.verification[source_key(original)], 'Verified')
                self.assertIn('HTTP error (503)', self.ui.message); self.assertNotIn('synthetic-secret', self.ui.message)
                await self.key('1'); self.assertEqual(self.ui.screen.name, 'Source')
                if initial:
                    await self.key('\x1b'); await self.key(' ')
                else:
                    await self.key('\x1b'); await self.key('\x1b'); await self.key('2')
                await self.key('2')
                with patch('xcstream.setup.download', side_effect=inputs.InputDownloadError('synthetic-secret',kind='http',status=401)):
                    await self.key('\r')
                self.assertEqual(self.ui.cfg.xmltv_path,self.url)
                self.assertIn('Authentication',self.ui.message); self.assertNotIn('synthetic-secret',self.ui.message)
                with patch('xcstream.setup.download', return_value=self.xml.read_bytes()): await self.key('\r')
                self.session.validate_save(self.ui.cfg); self.session.commit(self.ui.cfg)
                self.assertTrue(self.path.exists())


if __name__ == '__main__': unittest.main()
