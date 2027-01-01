"""The line of numbers in the terminal: whole items or none, and an amber 0 without channels."""
import io
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_acquisition_recent_events import M, G


class TerminalMetrics(unittest.TestCase):
    def line(self, columns, lineup):
        out = io.StringIO()
        out.isatty = lambda: True
        config = M['Config'](standard_m3u_enabled=True, live_source='m3u', m3u_path='/a.m3u')
        stop = SimpleNamespace(shutdown_event=SimpleNamespace(is_set=lambda: False), wait=lambda _: True)
        with patch.dict(G, CFG=config, _state=M['EmulatorState'](M['Path']('/tmp'), 5), APP=stop, UPSTREAM_LINEUP=lineup), \
                patch.object(M['sys'], 'stdout', out), patch.object(M['shutil'], 'get_terminal_size', return_value=(columns, 30)):
            M['terminal_hud_loop']()
        return next(line for line in out.getvalue().splitlines() if 'Lineup:' in line)

    def test_items_are_left_out_whole(self):
        for columns, gone in ((130, ()), (100, ('Sessions',)), (80, ('Sessions', 'Buffer')), (50, ('Sessions', 'Buffer', 'Absorbed', 'Recovered'))):
            text = M['strip_ansi'](self.line(columns, {'1': {}}))
            self.assertNotIn('…', text)
            self.assertEqual([n for n in ('Sessions', 'Buffer', 'Absorbed', 'Recovered') if n not in text], list(gone), columns)
            self.assertRegex(text, r'● NOMINAL .*Lineup: 1 .*: 0/5')

    def test_no_channels(self):
        line = self.line(80, {})
        self.assertIn(M['cY'] + '0' + M['RST'], line)   # only that: the next refresh can bring them
        self.assertIn(M['cG'] + 'NOMINAL', line)
        self.assertIn(M['W'] + '1' + M['RST'], self.line(80, {'1': {}}))


if __name__ == '__main__':
    unittest.main()
