"""Final presentation checks only; no media processes or application startup."""
from dataclasses import replace
from pathlib import Path
import re
import unittest
from unittest.mock import patch

import test_acquisition_recent_events as runtime

M,G=runtime.M,runtime.G
ROOT=Path(__file__).resolve().parents[1]


class FinalPresentation(unittest.TestCase):
    def test_idle_clears_channel_and_session_counts_in_first_snapshot_only(self):
        state=M['EmulatorState'](Path('/tmp'),1)
        t=state.tuners['T1'];t.channel_name='Saved channel';t.channel_id='fixture'
        t.session_absorbed=4;t.session_recoveries=2
        state.total_absorbed=44;state.total_recoveries=12
        cfg=replace(G['CFG'],available_tuners=1)
        with patch.dict(G,_state=state,CFG=cfg,get_buffer_dir_mb=lambda:0):
            for status in ('STREAMING','STALLED','OUTAGE','IDLE','DEAD','STREAMING'):
                t.status=status
                data=M['_build_status_dict']();row=data['tuners'][0]
                expected=('',0,0) if status in ('IDLE','DEAD') else ('Saved channel',4,2)
                self.assertEqual((row['channel'],row['session_absorbed'],row['session_recoveries']),expected)
                self.assertEqual((data['total_absorbed'],data['total_recoveries']),(44,12))
                self.assertEqual((t.channel_name,t.session_absorbed,t.session_recoveries),('Saved channel',4,2))

    def test_hebrew_and_latin_have_identical_color_and_intensity_all_statuses(self):
        snap=dict(tid='T1',secured=True,sess=1,stall_s=1,slate_s=1,absorbed=4,recoveries=2,
                  channel='Aא',title='Zז',prog_s=100,prog_e=200,vcodec='H264',acodec='AAC',bps=1000000)
        for status in ('STREAMING','STALLED','OUTAGE'):
            line=M['_terminal_table_lines']([dict(snap,status=status)],160)[3]
            attributes=set();observed={}
            for token in re.findall(r'\x1b\[[0-9;]*m|.',line):
                if token.startswith('\x1b['):
                    for attr in map(int,token[2:-1].split(';')):
                        if attr==0:attributes.clear()
                        else:attributes.add(attr)
                elif token in 'AאZז':observed[token]=set(attributes)
            self.assertEqual(observed['A'],observed['א'])
            self.assertEqual(observed['Z'],observed['ז'])
            self.assertEqual(observed['א'],{36})
            self.assertEqual(observed['ז'],{97})
            self.assertNotIn(2,observed['ז'])

    def test_entry_and_pinned_width_dependency_are_in_build_inputs(self):
        self.assertTrue((ROOT/'xcstream_main.py').is_file())
        self.assertFalse((ROOT/'XCstream_v0.9.12-beta.py').exists())
        from xcstream import __version__
        self.assertEqual(M['VERSION'], __version__)
        spec=(ROOT/'XCstream.spec').read_text()
        self.assertIn("Analysis(['xcstream_main.py']",spec)
        self.assertIn("'wcwidth'",spec)
        self.assertIn('wcwidth==0.2.13',(ROOT/'packaging/requirements-setup.txt').read_text())
        self.assertIn('-r requirements-setup.txt',(ROOT/'packaging/requirements-build.txt').read_text())
        self.assertIn("from xcstream import __version__ as VERSION",(ROOT/'packaging/build.py').read_text())


if __name__=='__main__':unittest.main()
