"""Reuse the existing offline engine fixture against the current entry point."""
import runpy
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
import test_kms_direct as fixture
from xcstream.hdhomerun import HDHomeRunProjection
class HDHomeRunAdmissionTests(unittest.TestCase):
    request=fixture.DirectAdmissionTests.request
    release_all=fixture.DirectAdmissionTests.release_all
    assert_response=fixture.DirectAdmissionTests.assert_response
    occupy=fixture.DirectAdmissionTests.occupy
    real_stop=fixture.DirectAdmissionTests.real_stop
    test_actual_stop_release_through_both_phases_then_retry_admits=fixture.DirectAdmissionTests.test_actual_stop_release_through_both_phases_then_retry_admits
    test_five_simultaneous_mixed_sessions_share_the_only_pool=fixture.DirectAdmissionTests.test_five_simultaneous_mixed_sessions_share_the_only_pool

    def setUp(self):
        self._real_stop=self.m['Engine'].stop_stream
        fixture.DirectAdmissionTests.setUp(self)
    @classmethod
    def setUpClass(cls):
        cls.m=runpy.run_path(str(Path(__file__).resolve().parents[1]/'xcstream_main.py'))
        cls.g=cls.m['Engine'].start_stream.__globals__

    def test_five_hdhr_requests_capacity_and_disconnect(self):
        self.cfg.hdhomerun_enabled=True
        projection=HDHomeRunProjection()
        projection.reconcile(self.lineup,self.root/'identity.json')
        guide=projection.channels()[0].guide_number
        with patch.dict(self.g,_HDHOMERUN_PROJECTION=projection):
            clients=[self.request(path='/auto/v'+guide,hold=True) for _ in range(5)]
            self.assertEqual(self.state.sessions_total,5)
            rejected=self.request(path='/auto/v'+guide)
            self.assertIn(b' 503 ',bytes(rejected.capture))
            self.release_all()
            self.assertEqual(self.stop.call_count,5)
            self.assertEqual({c.args[0] for c in self.stop.call_args_list},{'T1','T2','T3','T4','T5'})
            for h in clients:self.assertNotIn('error',h.__dict__)
