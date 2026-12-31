"""Focused checks for the blank-L boundary verified in native Terminal fixture H."""
import re
import unittest
from unittest.mock import patch

from native_terminal_columns import M, fields, fixture

SGR = re.compile(r'\x1b\[[0-9;]*m')


class HudRtlBoundaries(unittest.TestCase):
    def test_output_matches_native_verified_h_fields_and_gaps(self):
        snaps = fixture()
        snaps[3]['channel'] = 'قناة 12 — Test'
        snaps[3]['title'] = 'أخبار 12 (News) — لا'
        snaps.append(dict(snaps[-1], tid='T7', status='DEAD'))
        for width in (100, 120, 150, 220):
            with patch.object(M['time'], 'time', return_value=snaps[0]['prog_s']+25):
                _, rows, _ = fields(snaps, width)
                actual = M['_terminal_table_lines'](snaps, width)
            widths, gap = M['_terminal_table_layout'](width)
            gutter = max(0, width-4-sum(widths)-9*gap)
            for index, values in enumerate(rows[1:]):
                line = actual[index+3]
                active_text = snaps[index]['status'] not in ('IDLE', 'DEAD')
                separator = '\u2800' if active_text else ' '
                expected = '  '+separator.join(
                    value+(' '*gutter if i == 4 else '') for i, value in enumerate(values))
                self.assertEqual(line, expected)
                self.assertEqual(M['_terminal_width'](line), width-2)
                # Same final fit used by the real HUD must retain the anchors.
                self.assertEqual(M['_terminal_fit'](line, width-2), line)
                self.assertNotIn('\u2068', line)
                self.assertNotIn('\u202d', line)
                self.assertEqual(line.count('\u2800'), 9 if active_text else 0)

    def test_latin_rows_and_narrow_layout_keep_existing_spaces_and_budget(self):
        snap = dict(fixture()[0], channel='BBC One', title='News 12')
        for width in (10, 20, 80, 120, 150, 220):
            _, rows, _ = fields([snap], width)
            widths, gap = M['_terminal_table_layout'](width)
            gutter = max(0, width-4-sum(widths)-9*gap)
            expected = '  '+(' '*gap).join(
                value+(' '*gutter if i == 4 else '') for i, value in enumerate(rows[1]))
            line = M['_terminal_table_lines']([snap], width)[3]
            self.assertEqual(line, expected)
            self.assertNotIn('\u2800', line)
            self.assertEqual(M['_terminal_width'](line), width-2)

    def test_logical_unicode_colors_progress_and_metrics_unchanged(self):
        titles = ('כאן חדשות', 'العربية أخبار', 'שָׁלוֹם + 12', 'أَخْبَار (News) 12',
                  '中文 עברית', '👩\u200d💻 + בדיקה', 'العربية \u202eunsafe\u202c')
        for status in ('STREAMING', 'STALLED', 'OUTAGE', 'TUNING', 'IDLE', 'DEAD'):
            for title in titles:
                snap = dict(fixture()[0], status=status, channel='Test — בדיקה', title=title,
                            prog_s=100, prog_e=200)
                with patch.object(M['time'], 'time', return_value=150):
                    _, rows, _ = fields([snap], 180)
                    line = M['_terminal_table_lines']([snap], 180)[3]
                values = rows[1]
                if status not in ('IDLE', 'DEAD'):
                    self.assertIn(M['cC']+'Test — בדיקה'+M['RST'], values[5])
                    expected_title = M['_display_text'](title) if status != 'TUNING' else ''
                    self.assertIn(M['W']+expected_title+M['RST'], values[6])
                    self.assertIn('HEVC/AAC', values[8])
                    self.assertEqual(SGR.sub('', values[9]).strip(), '7.7')
                    with patch.object(M['time'], 'time', return_value=150):
                        bar = M['_terminal_progress_bar'](100, 200, 16)
                    self.assertEqual(values[7], bar)
                self.assertNotIn('\u202e', line)
                self.assertNotIn('\x1b[8m', line)


if __name__ == '__main__':
    unittest.main()
