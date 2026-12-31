"""Only routine stall severity changes; event visibility and state are retained."""
import ast
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
import test_acquisition_recent_events as fixture


class StallSeverityTests(unittest.TestCase):
    def test_actual_publication_is_info_and_keeps_state_and_visibility(self):
        test = fixture.AcquisitionEvents(); test.setUp(); self.addCleanup(test.doCleanups)
        tuner = test.state.tuners['T1']
        self.assertTrue(fixture.M['Engine']._publish_ts_stall('T1', tuner))
        row = list(test.disk.queue)[-1]
        self.assertEqual(row[0], 'INFO')
        self.assertIn('STALLED — sustained',row[1])
        self.assertEqual(tuner.status,'STALLED')
        self.assertEqual(test.state.active_stalls,1)
        self.assertFalse(fixture.M['Engine']._publish_ts_stall('T1',tuner))
        self.assertEqual(test.state.active_stalls,1)
        # The existing routine stall events are disk-only. Do not unhide them.
        self.assertEqual(test.state.log_history,[])

    def test_both_stall_boundaries_info_panic_still_warn(self):
        source = Path(fixture.M['__file__']).read_text()
        stalls=[];panics=[]
        for node in ast.walk(ast.parse(source)):
            if isinstance(node,ast.Call) and isinstance(node.func,ast.Name) and node.func.id=='log' and len(node.args)>1:
                text=ast.unparse(node.args[0])
                if '  STALLED — ' in text: stalls.append(node)
                if '  STALL PANIC — ' in text: panics.append(node)
        self.assertEqual(len(stalls),2);self.assertEqual(len(panics),1)
        for node in stalls:self.assertEqual(ast.literal_eval(node.args[1]),'INFO')
        self.assertEqual(ast.literal_eval(panics[0].args[1]),'WARN')

    def test_shared_projection_uses_info_without_remapping_other_events(self):
        test=fixture.AcquisitionEvents();test.setUp();self.addCleanup(test.doCleanups)
        fixture.M['log']('STALLED fixture','INFO')
        fixture.M['log']('STALL PANIC fixture','WARN')
        events=fixture.M['_build_status_dict']()['recent_events']
        self.assertEqual({e['msg']:e['level'] for e in events},
                         {'STALLED fixture':'INFO','STALL PANIC fixture':'WARN'})
        self.assertEqual([r[0] for r in test.disk.queue],['INFO','WARN'])


if __name__=='__main__': unittest.main()
