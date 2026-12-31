"""Health-counter presentation must never affect Recent Events or worker policy."""
from dataclasses import replace
from pathlib import Path
import queue
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_acquisition_recent_events import M, G
from xcstream.ts_coverage import TSCoverageMetrics


class ObserverHealthDiagnostics(unittest.TestCase):
    def test_verbose_only_rate_limit_all_roles_and_disk_only(self):
        state=M['EmulatorState'](Path('/tmp'),1)
        worker=SimpleNamespace(generation=7,metrics=Mock(return_value=TSCoverageMetrics(11,222,9,200,2,1,8,333)))
        tuner=state.tuners['T1']
        tuner.validator=SimpleNamespace(coverage_worker=worker)
        tuner.ts_reentry_observer=SimpleNamespace(_worker=worker)
        tuner.ts_bridge_worker=worker
        disk=queue.Queue()
        with patch.dict(G,_state=state,LOG_QUEUE=disk,_OBSERVER_HEALTH_LAST_AT=None,
                        CFG=replace(G['CFG'],verbose_diagnostics=False)), \
             patch.object(M['time'],'monotonic',return_value=100) as clock:
            M['_log_observer_health']();worker.metrics.assert_not_called()
            with patch.dict(G,CFG=replace(G['CFG'],verbose_diagnostics=True)):
                M['_log_observer_health']()
                self.assertEqual(worker.metrics.call_count,3)
                clock.return_value=159.99;M['_log_observer_health']()
                self.assertEqual(worker.metrics.call_count,3)
                clock.return_value=160;M['_log_observer_health']()
                self.assertEqual(worker.metrics.call_count,6)
            self.assertEqual(len(state.log_history),0)
            records=[disk.get_nowait() for _ in range(disk.qsize())]
            self.assertEqual(len(records),6)
            for level,message,_ in records:
                self.assertEqual(level,'NOTE')
                self.assertIn('generation=7',message)
                for key in ('submitted_jobs=11','submitted_bytes=222','processed_jobs=9','processed_bytes=200',
                            'dropped_jobs=2','stale_jobs=1','max_queue_depth=8','processing_ns=333'):
                    self.assertIn(key,message)
            self.assertTrue(all(any(role in message for _,message,_ in records) for role in ('coverage','reentry','bridge')))

    def test_shutdown_does_not_enqueue_and_diagnostic_failure_is_contained(self):
        state=M['EmulatorState'](Path('/tmp'),1)
        state.tuners['T1'].validator=SimpleNamespace(coverage_worker=SimpleNamespace(generation=9,metrics=Mock(side_effect=RuntimeError('test'))))
        with patch.dict(G,_state=state,CFG=replace(G['CFG'],verbose_diagnostics=True),
                        _OBSERVER_HEALTH_LAST_AT=None,_record_internal_issue=Mock()) as _:
            with patch.object(G['LOG_STOP_EVENT'],'is_set',return_value=True):
                M['_log_observer_health']()
                state.tuners['T1'].validator.coverage_worker.metrics.assert_not_called()
            M['_log_observer_health']()
            G['_record_internal_issue'].assert_called_once()


if __name__=='__main__':unittest.main()
