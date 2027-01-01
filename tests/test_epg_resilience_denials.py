"""Small offline fixtures for channel salvage and Recent Events retries."""
from concurrent.futures import ThreadPoolExecutor
import inspect
from pathlib import Path
import queue
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
M = runpy.run_path(str(ROOT / 'xcstream_main.py'))
G = M['log'].__globals__


class ChannelResilience(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'source.xml'
        self.dest = self.root / 'published.xml'
        self.logger = Mock()
        p = patch.dict(G, log=self.logger, CURRENT_EPG={}, _XMLTV_EPG={},
                       _PUBLISHED_XMLTV=b'', _XMLTV_CHANNEL_CORRECTION_SIGNATURE=None,
                       UPSTREAM_LINEUP={'c': {'tvg_id': 'c'}}, _current_program_cache={})
        p.start(); self.addCleanup(p.stop)

    def programme(self, channel='c', title='Original programme'):
        e = ET.Element('programme', channel=channel, start='20261127010000 +0000',
                       stop='20261127020000 +0000')
        ET.SubElement(e, 'title').text = title
        return ET.tostring(e, encoding='unicode')

    def write(self, channels, programmes=None):
        self.source.write_text('<tv>' + channels + (self.programme() if programmes is None else programmes) + '</tv>')

    def publish(self):
        M['EPGEngine']._publish_canonical_snapshot(self.source, self.dest)
        return ET.fromstring(self.dest.read_bytes())

    def summaries(self):
        return [c for c in self.logger.call_args_list
                if c.args[0].startswith('EPG updated —') and 'channel declarations' in c.args[0]]

    def test_exact_duplicates_and_metadata_whitespace_preserve_programmes(self):
        self.write('<channel id="c"><display-name> Channel </display-name></channel>'
                   '<channel id="c"><display-name>Channel</display-name></channel>')
        root = self.publish()
        self.assertEqual(len(root.findall('channel')), 1)
        self.assertEqual(root.find('programme').get('channel'), 'c')
        self.assertEqual(root.find('programme/title').text, 'Original programme')
        self.assertEqual(self.summaries()[0].args[0],
                         'EPG updated — 1 channel declarations consolidated, 0 skipped (0 metadata conflicts)')

    def test_invalid_and_padded_ids_skipped_not_remapped_case_sensitive(self):
        self.write('<channel/><channel id=" "/><channel id=" c "/>'
                   '<channel id="c"/><channel id="C"/>',
                   self.programme() + self.programme('C', 'Separate') + self.programme(' c ', 'Never remap'))
        root = self.publish()
        self.assertEqual([c.get('id') for c in root.findall('channel')], ['c', 'C'])
        self.assertEqual({p.get('channel') for p in root.findall('programme')}, {'c', 'C'})
        self.assertNotIn('Never remap', self.dest.read_text())
        self.assertIn('3 skipped', self.summaries()[0].args[0])
        self.assertTrue(any(c.args[0] == 'EPG updated — 1 invalid programs skipped'
                            for c in self.logger.call_args_list))

    def test_conflicting_metadata_keeps_only_shared_fields_and_exact_id(self):
        self.write('<channel id="c" custom="one"><display-name>One</display-name><icon src="same"/></channel>'
                   '<channel id="c" custom="two"><display-name>Two</display-name><icon src="same"/></channel>')
        root = self.publish()
        channel = root.find('channel')
        self.assertEqual(channel.attrib, {'id': 'c'})
        self.assertEqual(channel.find('display-name').text, 'c')
        self.assertEqual(channel.find('icon').get('src'), 'same')
        self.assertEqual(root.find('programme').get('channel'), 'c')
        self.assertIn('1 metadata conflicts', self.summaries()[0].args[0])
        first = self.dest.read_bytes()
        # Reverse conflicting declarations: neither name wins by input order.
        self.write('<channel id="c" custom="two"><display-name>Two</display-name><icon src="same"/></channel>'
                   '<channel id="c" custom="one"><display-name>One</display-name><icon src="same"/></channel>')
        self.publish()
        self.assertEqual(self.dest.read_bytes(), first)

    def test_unusable_or_truncated_updates_preserve_published_guide_and_summary_state(self):
        self.write('<channel id="c"/><channel id="c"/>'); self.publish()
        original = self.dest.read_bytes(); index = G['CURRENT_EPG']
        signature = G['_XMLTV_CHANNEL_CORRECTION_SIGNATURE']
        for bad in ('<tv>', '<guide/>', '<tv><channel id=" "/></tv>',
                    '<tv><channel id="c"/><channel id="c"/></tv>'):
            self.source.write_text(bad); self.logger.reset_mock()
            with self.assertRaises((ValueError, ET.ParseError)): self.publish()
            self.assertEqual(self.dest.read_bytes(), original)
            self.assertIs(G['CURRENT_EPG'], index)
            self.assertEqual(G['_XMLTV_CHANNEL_CORRECTION_SIGNATURE'], signature)
            self.assertEqual(self.summaries(), [])

    def test_summary_only_on_success_no_duplicate_for_unchanged_input(self):
        self.write('<channel id="c"/><channel id="c"/>')
        with patch.object(M['os'], 'replace', side_effect=OSError('fixture')):
            with self.assertRaises(OSError): self.publish()
        self.assertEqual(self.summaries(), [])
        self.assertIsNone(G['_XMLTV_CHANNEL_CORRECTION_SIGNATURE'])
        self.publish(); self.publish()
        self.assertEqual([c.kwargs['hud_silent'] for c in self.summaries()], [True])
        self.assertEqual(len([c for c in self.logger.call_args_list if c.kwargs.get('disk_silent')]), 1)
        self.write('<channel id="c"/>'); self.publish()
        self.write('<channel id="c"/><channel id="c"/>'); self.publish()
        self.assertTrue(self.summaries()[-1].kwargs['hud_silent'])
        self.assertEqual(len([c for c in self.logger.call_args_list if c.kwargs.get('disk_silent')]), 2)

    def test_channel_examples_bounded_secret_safe_totals_exact(self):
        self.write('<channel id="c"/>' + '<channel id="private-secret"><display-name>token=secret</display-name></channel>' * 25 + '<channel/>' * 5)
        self.publish()
        details = [c for c in self.logger.call_args_list if c.args[0].startswith('EPG CHANNEL:')]
        self.assertEqual(len(details), 20)
        self.assertTrue(all(c.kwargs['hud_silent'] for c in details))
        self.assertNotIn('private-secret', str(self.logger.call_args_list))
        self.assertNotIn('token=secret', str(self.logger.call_args_list))
        self.assertIn('24 channel declarations consolidated, 5 skipped', self.summaries()[0].args[0])


class DenialEvents(unittest.TestCase):
    def setUp(self):
        self.state = M['EmulatorState'](Path('/tmp'), 5)
        self.disk = queue.Queue()
        self.now = 0.0
        self.stamp = '16:05:44'
        p = patch.dict(G, _state=self.state, LOG_QUEUE=self.disk)
        p.start(); self.addCleanup(p.stop)
        p = patch.object(M['time'], 'monotonic', side_effect=lambda: self.now)
        p.start(); self.addCleanup(p.stop)
        p = patch.object(M['time'], 'strftime', side_effect=lambda *_: self.stamp)
        p.start(); self.addCleanup(p.stop)

    def deny(self, channel='c', programme='Programme', peer='192.0.2.77', reason='refused', capacity=5):
        message = f'Channel — {programme} {reason}: all {capacity} tuners are in use (player {peer})'
        M['log'](message, 'WARN', recent_key=(channel, message.rsplit(': all ', 1)[0], peer))
        return message

    def test_first_immediate_nine_requests_one_current_entry_all_disk_records(self):
        message = self.deny()
        self.assertEqual(self.state.log_history[0]['display_msg'], message)
        self.assertEqual(self.state.log_history[0]['ts'], '16:05:44')
        for i in range(2, 10):
            self.now += 2.5
            self.stamp = '16:06:04'
            M['log']('Other event')
            self.deny()
        self.assertEqual(len([e for e in self.state.log_history if '_retry_key' in e]), 1)
        latest = self.state.log_history[-1]
        self.assertEqual(latest['ts'], '16:06:04')
        self.assertEqual(latest['level'], 'WARN')
        self.assertEqual(latest['display_msg'], message.replace(' (player ', ' · 9 attempts (player '))
        records = list(self.disk.queue)
        denials = [r for r in records if r[0] == 'WARN']
        self.assertEqual(len(denials), 9)
        self.assertTrue(all(r[1] == message and 'attempts' not in r[1] for r in denials))
        self.assertTrue(all(r[2] for r in denials))

    def test_distinct_id_programme_peer_reason_and_quiet_episode(self):
        self.deny(); self.deny(channel='other'); self.deny(programme='Other')
        self.deny(peer='192.0.2.78'); self.deny(reason='not admitted')
        self.assertEqual(len(self.state.log_history), 5)
        self.now = 61; self.deny()
        self.assertEqual(len(self.state.log_history), 6)
        self.assertEqual(self.state.log_history[-1]['_attempts'], 1)

    def test_capacity_changes_update_display_not_request_identity(self):
        self.deny(); self.deny(capacity=4)
        self.assertEqual(len(self.state.log_history), 1)
        self.assertIn('all 4 tuners are in use · 2 attempts', self.state.log_history[-1]['display_msg'])

    def test_words_of_the_real_message(self):
        with patch.dict(G, get_current_program=lambda *_: {}):
            said = [M['_no_tuner_log_message']('7', 'Sport', n, n, '127.0.0.1') for n in (3, 1)]
        self.assertEqual(said, ['Sport refused: all 3 tuners are in use (player 127.0.0.1)',
                                'Sport refused: the only tuner is in use (player 127.0.0.1)'])
        self.assertEqual(M['_web_event_parts'](said[0].replace('Sport', 'ערוץ 11')),
                         ['', 'ערוץ 11', '', '', ' refused: all 3 tuners are in use (player 127.0.0.1)'])

    def test_concurrent_retries_atomic_and_cache_limit_preserved(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: self.deny(), range(20)))
        self.assertEqual(len(self.state.log_history), 1)
        self.assertEqual(self.state.log_history[-1]['_attempts'], 20)
        self.assertEqual(self.disk.qsize(), 20)
        limit = M['_RECENT_EVENTS_PRESENTATION_CAPACITY']
        for i in range(limit + 1): M['log'](f'Other {i}')
        self.assertEqual(len(self.state.log_history), limit)
        self.deny()
        self.assertEqual(len(self.state.log_history), limit)
        self.assertEqual(self.state.log_history[-1]['_attempts'], 1)

    def test_terminal_and_web_keep_shared_display_and_independent_row_limits(self):
        self.deny(); self.deny()
        status = M['_build_status_dict']()
        self.assertEqual(status['recent_events'][-1]['msg'], self.state.log_history[-1]['display_msg'])
        self.assertNotIn('_retry_key', str(status))
        hud = inspect.getsource(M['terminal_hud_loop'])
        web = inspect.getsource(M['_build_status_dict'])
        self.assertIn('[-CFG.hud_recent_events_rows:]', hud)
        self.assertIn('[-CFG.web_recent_events_rows:]', web)
        self.assertIn('display_msg', hud)


if __name__ == '__main__': unittest.main()
