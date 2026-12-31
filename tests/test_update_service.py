"""Isolated discovery timing, bounded HTTP metadata, and owner trust anchor."""
import hashlib
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path
from tuf.api.metadata import Metadata
from xcstream.update_catalog import select_release
from xcstream.update_root import ROOT_BYTES,ROOT_SHA256
from xcstream.update_service import UpdateService,REFRESH_SECONDS,discover,API_URL
from xcstream.update_trust import VerifiedRelease
from test_update_catalog import release


class ServiceTests(unittest.TestCase):
    def test_owner_public_anchor_signatures_and_fingerprint(self):
        self.assertEqual(hashlib.sha256(ROOT_BYTES).hexdigest(),ROOT_SHA256)
        m=Metadata.from_bytes(ROOT_BYTES)
        m.signed.verify_delegate('root',m.signed_bytes,m.signatures)
        self.assertEqual(m.signed.roles['root'].threshold,2)
        self.assertEqual(len(m.signed.roles['root'].keyids),3)
        self.assertTrue(all(set(k.keyval)=={'public'} for k in m.signed.keys.values()))

    def test_install_refresh_is_fresh_serialized_and_rejects_changed_selection(self):
        from dataclasses import replace
        result=VerifiedRelease(select_release([release()],'0.9.11-beta','darwin-arm64'),(), 'a'*64)
        service=UpdateService('0.9.11-beta','darwin-arm64','unused',checker=lambda *a:result)
        self.assertEqual(service.refresh_selected(result),result)
        service._check_lock.acquire()
        try:
            with self.assertRaises(RuntimeError):service.refresh_selected(result)
        finally:service._check_lock.release()
        service.checker=lambda *a:replace(result,sha256='b'*64)
        with self.assertRaises(ValueError):service.refresh_selected(result)
        service.close()
        with self.assertRaises(InterruptedError):service.refresh_selected(result)

    def test_slow_check_never_blocks_consumers_or_overlaps(self):
        entered=threading.Event();release_gate=threading.Event();calls=[]
        def check(*args):calls.append(1);entered.set();release_gate.wait(1);return None
        service=UpdateService('0.9.12-beta','darwin-arm64','unused',checker=check)
        try:
            start=time.monotonic();self.assertIsNone(service.initial_result(.01))
            self.assertLess(time.monotonic()-start,.2)
            self.assertTrue(entered.wait(.2))
            for _ in range(20):service.start();self.assertIsNone(service.notification())
            self.assertEqual(len(calls),1)
            start=time.monotonic();service.close();self.assertLess(time.monotonic()-start,.1)
        finally:release_gate.set();service.close();service._thread.join(1)

    def test_success_and_shutdown_prevent_late_results(self):
        result=VerifiedRelease(select_release([release()],'0.9.11-beta','darwin-arm64'),('Signed',))
        service=UpdateService('0.9.11-beta','darwin-arm64','unused',checker=lambda *a:result)
        self.assertEqual(service.initial_result(.5),result)
        self.assertEqual(service.notification()['version'],'v0.9.12-beta')
        self.assertEqual(service.interval,24*60*60)
        service.close();service._thread.join(1);self.assertIsNone(service.notification())

    def test_failure_is_nonfatal_and_next_period_can_succeed(self):
        checked=threading.Event();count=[]
        def check(*args):
            count.append(1)
            if len(count)==1:raise TimeoutError('fixture')
            checked.set();return None
        service=UpdateService('0.9.12-beta','darwin-arm64','unused',checker=check,interval=.01)
        service.start()
        try:self.assertTrue(checked.wait(1));self.assertIsNone(service.notification())
        finally:service.close();service._thread.join(1)

    def test_metadata_transport_is_bounded_tls_and_never_downloads_packages(self):
        class Response:
            status=200;headers={}
            def __init__(self,payload):self.payload=payload;self.closed=False
            def read(self,*a,**k):data=self.payload;self.payload=b'';return data
            def close(self):self.closed=True
            def release_conn(self):pass
        class Pool:
            def __init__(self,response):self.response=response;self.calls=[];self.cleared=False
            def request(self,*a,**kw):self.calls.append((a,kw));return self.response
            def clear(self):self.cleared=True
        for payload,raises in ((b'[]',False),(b'invalid json',True),(b' '* (2*1024*1024+1),True)):
            response=Response(payload);pool=Pool(response)
            with tempfile.TemporaryDirectory() as tmp,patch('urllib3.PoolManager',return_value=pool) as make:
                if raises:
                    with self.assertRaises(ValueError):discover('0.9.12-beta','darwin-arm64',Path(tmp)/'cache',threading.Event())
                else:self.assertIsNone(discover('0.9.12-beta','darwin-arm64',Path(tmp)/'cache',threading.Event()))
            import certifi
            make.assert_called_once_with(cert_reqs='CERT_REQUIRED',ca_certs=certifi.where())
            self.assertEqual(len(pool.calls),1)
            self.assertEqual(pool.calls[0][0],('GET',API_URL))
            self.assertIs(pool.calls[0][1]['redirect'],False)
            self.assertIs(pool.calls[0][1]['retries'],False)
            self.assertTrue(pool.cleared and response.closed)


if __name__=='__main__':unittest.main()
