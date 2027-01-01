"""Dashboard-only event isolation, without altering stored event text."""
import copy
import html
import json
from pathlib import Path
import queue
import re
import sys
import unittest
from unittest.mock import patch

from test_acquisition_recent_events import M, G

TITLES = ("חדשות הלילה - עם שרון דוידוביץ'", 'כאן חדשות.', 'أخبار المساء.',
          'أخبار (News 12).', "News 12 — דוידוביץ'", 'Evening News.')
CHANNELS = ('ערוץ 11', 'Channel 12', 'قناة الأخبار', 'News العربية', 'Channel 12', 'BBC One')


def fixture():
    state = M['EmulatorState'](Path('/tmp'), G['CFG'].available_tuners)
    disk = queue.Queue()
    with patch.dict(G, _state=state, LOG_QUEUE=disk, get_buffer_dir_mb=lambda:0,
                    get_public_host=lambda:'127.0.0.1'):
        for channel, title in zip(CHANNELS, TITLES):
            M['log'](f'T1: {channel} — {title}  READY — MPEG-TS · H264/AAC · 1974 KB buffered')
        before = copy.deepcopy(state.log_history)
        data = M['_build_status_dict']()
        page = M['_render_dashboard']()
        assert state.log_history == before
        assert disk.qsize() == len(TITLES)
        for message in (e['msg'] for e in before):
            assert disk.get_nowait()[1] == message
    return data, page


class WebEventBidi(unittest.TestCase):
    def test_parts_preserve_every_character_and_escape_markup(self):
        for prefix, tail in (('T1: ', '  READY — MPEG-TS'), ('', ' refused: all 5 tuners are in use')):
            for title in (*TITLES, '<script>alert("x")</script> & סוף.'):
                message = prefix+'ערוץ 11 — '+title+tail
                parts = M['_web_event_parts'](message)
                self.assertEqual(''.join(parts), message)
                self.assertEqual(parts, [prefix, 'ערוץ 11', ' — ', title, tail])
                rendered = M['_web_event_html'](message)
                self.assertEqual(rendered.count('<bdi dir="auto">'), 2)
                self.assertNotIn('<script>', rendered)
                self.assertEqual(html.unescape(re.sub('<[^>]+>', '', rendered)), message)

    def test_channel_only_and_non_tuner_messages(self):
        self.assertEqual(M['_web_event_html']('T2: أخبار.  STALLED — waiting'),
                         'T2: <bdi dir="auto">أخبار.</bdi>  STALLED — waiting')
        for message in ('EPG updated — 2 programs skipped', 'Unknown <event>',
                        'T1: BBC One — Evening News.  READY — MPEG-TS'):
            self.assertEqual(M['_web_event_parts'](message), [message])
            self.assertEqual(M['_web_event_html'](message), html.escape(message))

    def test_production_initial_and_poll_parts_leave_events_and_disk_unchanged(self):
        data, page = fixture()
        self.assertEqual(len(data['recent_events']), len(TITLES))
        for event in data['recent_events']:
            self.assertEqual(''.join(event['display_parts']), event['msg'])
            self.assertIn(M['_web_event_html'](event['msg']), page)
        self.assertIn("eventMessage(e)", page)
        self.assertIn("parts.join('')!==e.msg", page)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--capture':
        data, page = fixture()
        path = Path(sys.argv[2])
        path.write_text(page)
        path.with_suffix('.json').write_text(json.dumps(data))
    else:
        unittest.main()
