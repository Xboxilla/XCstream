"""Disposable EPG presentation and actual worker-cancellation checks."""
import asyncio
from dataclasses import replace
import io
from pathlib import Path
import queue
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

import test_setup_fullscreen as base
import test_epg_resilience_denials as epg
from xcstream import input_sources as inputs
from xcstream.source_setup import source_key


class CombinedEPG(unittest.TestCase):
    setUp = epg.ChannelResilience.setUp
    write = epg.ChannelResilience.write
    publish = epg.ChannelResilience.publish
    programme = epg.ChannelResilience.programme

    def test_conflict_fallback_and_one_recent_summary_preserve_disk_details(self):
        self.write('<channel id="c"><display-name>One</display-name></channel>'
                   '<channel id="c"><display-name>Two</display-name></channel><channel/>',
                   self.programme() + self.programme('missing'))
        state = epg.M['EmulatorState'](self.root, 1); disk = queue.Queue()
        with patch.dict(epg.G, log=epg.M['log'], _state=state, LOG_QUEUE=disk):
            root = self.publish()
        self.assertEqual(root.find('channel/display-name').text, 'c')
        self.assertEqual(root.find('channel').get('id'), 'c')
        self.assertEqual(root.find('programme').get('channel'), 'c')
        self.assertEqual(len(state.log_history), 1)
        self.assertEqual(state.log_history[0]['display_msg'],
                         'EPG updated — 1 consolidated (1 conflicts), 1 channels and 1 programmes skipped')
        self.assertEqual(state.log_history[0]['level'], 'WARN')
        records = [r[1] for r in disk.queue]
        self.assertTrue(any(r.startswith('EPG SKIP:') for r in records))
        self.assertIn('EPG updated — 1 invalid programmes skipped', records)
        self.assertTrue(any('channel declarations consolidated' in r for r in records))
        self.assertNotIn(state.log_history[0]['msg'], records)

    def test_existing_display_name_and_channel_summary_dedup_preserved(self):
        self.write('<channel id="c"><display-name>Keep</display-name><icon src="one"/></channel>'
                   '<channel id="c"><display-name>Keep</display-name><icon src="two"/></channel>')
        self.assertEqual(self.publish().find('channel/display-name').text, 'Keep')
        self.publish()
        recent = [c for c in self.logger.call_args_list if c.kwargs.get('disk_silent')]
        self.assertEqual(len(recent), 1)
        self.assertEqual(len([c for c in self.logger.call_args_list
                              if 'channel declarations consolidated' in c.args[0]]), 1)


class CancellationChecks(base.Fixture, unittest.TestCase):
    def test_cancel_during_validation_removes_partial_cache_and_preserves_old(self):
        cfg = replace(self.cfg, live_source='m3u', m3u_path='https://fixture.invalid/list')
        validate = Mock()
        with patch.object(inputs, 'download', return_value=b'original'):
            path = inputs.resolve_input(cfg, 'm3u', self.root, validate)
        cancel = threading.Event(); warning = Mock()
        def stop(_): cancel.set(); inputs.check_input_cancelled()
        with self.assertRaises(inputs.InputCheckCancelled):
            with inputs.input_check_scope(cancel), patch.object(inputs, 'download', return_value=b'replacement'):
                inputs.resolve_input(cfg, 'm3u', self.root, stop, warning)
        self.assertEqual(path.read_bytes(), b'original')
        self.assertFalse(list(path.parent.glob('*.tmp')))
        warning.assert_not_called()
        inputs.check_input_cancelled()  # Context is removed for later checks.

    def test_cancel_parser_closes_input_and_removes_verification_directory(self):
        cancel = threading.Event(); original_read = inputs.CheckedInputReader.read
        streams = []; created = []
        original_temp = tempfile.TemporaryDirectory
        def directory(*args, **kw):
            kw['dir'] = self.root
            result = original_temp(*args, **kw); created.append(Path(result.name)); return result
        def read(reader, size=-1):
            streams.append(reader.stream)
            result = original_read(reader, size)
            cancel.set()
            inputs.check_input_cancelled()
            return result
        cfg = replace(self.cfg, epg_source='xmltv', xmltv_path=str(self.xml))
        with patch.object(inputs.CheckedInputReader, 'read', read), \
                patch.object(tempfile, 'TemporaryDirectory', directory):
            with self.assertRaises(inputs.InputCheckCancelled), inputs.input_check_scope(cancel):
                base.MODULE['_verify_setup_guide'](cfg)
        self.assertTrue(streams and all(s.closed for s in streams))
        self.assertTrue(created and all(not p.exists() for p in created))
        base.MODULE['_verify_setup_guide'](cfg)  # Retry uses a clean context.

    def test_cancelled_download_releases_response_and_all_fetch_slots(self):
        cancel = threading.Event()
        class Response(io.BytesIO):
            status = 200
            def getheader(self, key, default=None): return default
            def read1(self, size): cancel.set(); return b'partial'
        response = Response()
        with patch.object(inputs, 'open_http', return_value=response):
            with self.assertRaises(inputs.InputCheckCancelled), inputs.input_check_scope(cancel):
                inputs.download('https://fixture.invalid/xmltv.php')
        self.assertTrue(response.closed)
        acquired = []
        try:
            for _ in range(4):
                self.assertTrue(inputs.FETCH_SLOTS.acquire(blocking=False)); acquired.append(True)
        finally:
            for _ in acquired: inputs.FETCH_SLOTS.release()


class CancellationUI(base.Fixture, unittest.IsolatedAsyncioTestCase):
    running = base.KeyboardTests.running
    until = base.KeyboardTests.until
    key = base.KeyboardTests.key

    async def cancelled_download(self, guide):
        entered = threading.Event(); release = threading.Event()
        cleanup = threading.Event(); cleaned = threading.Event(); finish = threading.Event()
        payload = self.xml.read_bytes() if guide else self.m3u.read_bytes()
        class Response(io.BytesIO):
            status = 200
            def getheader(self, key, default=None):
                return str(len(payload)) if key == 'Content-Length' else default
            def read1(self, size):
                entered.set(); release.wait(4)
                return self.read(size)
            def __exit__(self, *args):
                cleanup.set(); finish.wait(4)
                result = super().__exit__(*args); cleaned.set(); return result
        first = Response(payload); second = Response(payload)
        # Existing independent failure/verification state must not be replaced
        # with a cancellation masquerading as a provider error.
        self.session.candidate = replace(self.cfg, epg_source='none',
            live_source='xtream' if guide else 'm3u', xtream_server='https://fixture.invalid',
            xtream_username='fixture-user', xtream_password='fixture-secret')
        original = self.session.candidate
        self.session.verification[source_key(original)] = 'Verified'
        with patch.object(inputs, 'open_http', side_effect=[first, second]) as fetch:
            try:
                async with self.running():
                    guide_key = (original.xtream_server, original.xtream_username, original.xtream_password)
                    self.ui._guide_checks[guide_key] = 'Previous guide error'
                    before_verification = dict(self.session.verification)
                    if guide:
                        self.ui.push('Guide'); self.pipe.send_text('1')
                    else:
                        await self.key('1'); await self.key('4'); await self.key('3')
                        self.pipe.send_text('https://fixture.invalid/list\r')
                    await self.until(entered.is_set)
                    self.pipe.send_text('\x1b'); await asyncio.sleep(.2)
                    self.assertTrue(self.ui.busy); self.assertEqual(self.ui.message, 'Canceling...')
                    self.pipe.send_text('\r1s\x1b'); await asyncio.sleep(.25)
                    self.assertEqual(fetch.call_count, 1)
                    release.set(); await self.until(cleanup.is_set)
                    self.assertTrue(self.ui.busy); self.assertFalse(self.ui.pending_check.done())
                    self.assertEqual(self.ui.message, 'Canceling...')
                    finish.set(); await self.until(lambda: not self.ui.busy and self.ui.task.done())
                    self.assertTrue(cleaned.is_set() and first.closed)
                    self.assertTrue(self.ui.pending_check.done())
                    self.assertEqual(self.ui.message, 'Check canceled. No changes applied.')
                    self.assertEqual(self.ui.cfg, original)
                    self.assertEqual(self.session.verification, before_verification)
                    self.assertEqual(self.ui._guide_checks[guide_key], 'Previous guide error')
                    await self.key('1' if guide else '\r')  # Immediate retry.
                    self.assertEqual(fetch.call_count, 2)
                    if guide:
                        self.assertIs(self.ui._guide_checks[guide_key], True)
                        self.assertEqual(self.session.verification, before_verification)
                    else:
                        self.assertEqual(self.ui._guide_checks[guide_key], 'Previous guide error')
                        self.assertEqual(self.session.verification[source_key(self.ui.cfg)], 'Verified')
                    while self.ui.screen.name != 'Setup': await self.key('\x1b')
                    await self.key('s'); await self.key('\r')
                    self.assertTrue(self.ui.saved); self.assertTrue(self.path.exists())
            finally:
                release.set(); finish.set()

    async def test_source_cancel_waits_for_cleanup_then_retry_and_save(self):
        await self.cancelled_download(False)

    async def test_guide_cancel_waits_for_cleanup_then_retry_and_save(self):
        await self.cancelled_download(True)


if __name__ == '__main__': unittest.main()
