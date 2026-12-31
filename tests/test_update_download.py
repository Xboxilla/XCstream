from dataclasses import replace
import hashlib
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from xcstream.update_catalog import select_release
from xcstream.update_download import download_package
from xcstream.update_trust import VerifiedRelease
from test_update_catalog import release


class Response:
    def __init__(self,body=b'package fixture',status=200,headers=None,error=None):
        self.status=status;self.headers=headers or {};self.body=body;self.closed=False;self.released=False
        self.error=error
    def read(self,*a,**kw):
        if self.error:raise self.error
        value=self.body;self.body=b'';return value
    def close(self):self.closed=True
    def release_conn(self):self.released=True


class Pool:
    def __init__(self,responses):self.responses=iter(responses);self.calls=[]
    def request(self,*a,**kw):self.calls.append((a,kw));return next(self.responses)


class DownloadTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name)
        self.cancel=threading.Event();data=b'package fixture'
        self.release=VerifiedRelease(replace(select_release([release()],'0.9.11-beta','darwin-arm64'),
                                            size=len(data)),(),hashlib.sha256(data).hexdigest())

    def call(self,pool,**kw):return download_package(self.release,self.root,cancel=self.cancel,pool=pool,**kw)

    def test_success_exact_bytes_and_redirect(self):
        for redirect in (False,True):
            responses=[]
            if redirect:responses.append(Response(status=302,headers={'Location':
                'https://release-assets.githubusercontent.com/github-production-release-asset/123/fixture?token=synthetic'}))
            responses.append(Response(headers={'Content-Length':str(self.release.advertised.size)}))
            pool=Pool(responses);result=self.call(pool)
            self.assertEqual(result.read_bytes(),b'package fixture');result.unlink()
            self.assertTrue(all(r.closed and r.released for r in responses))
            for _,options in pool.calls:
                self.assertFalse(options['redirect']);self.assertFalse(options['retries'])
                self.assertEqual(options['headers']['Accept-Encoding'],'identity')

    def test_rejected_redirects_never_contact_destination(self):
        for url in ('http://release-assets.githubusercontent.com/github-production-release-asset/x',
                    'https://evil.invalid/a','https://user@release-assets.githubusercontent.com/github-production-release-asset/x',
                    'https://release-assets.githubusercontent.com.evil.invalid/x','file:///tmp/x'):
            response=Response(status=302,headers={'Location':url});pool=Pool([response])
            with self.assertRaises(ValueError):self.call(pool)
            self.assertEqual(len(pool.calls),1);self.assertEqual(list(self.root.iterdir()),[])
            self.assertTrue(response.closed and response.released)

    def test_incomplete_oversized_corrupt_and_wrong_declared_length(self):
        for response in (Response(b'partial'),Response(b'package fixture extra'),Response(b'Package fixture'),
                         Response(headers={'Content-Length':'999'}),Response(headers={'Content-Encoding':'gzip'}),
                         Response(status=404)):
            with self.assertRaises(ValueError):self.call(Pool([response]))
            self.assertEqual(list(self.root.iterdir()),[]);self.assertTrue(response.closed and response.released)

    def test_interrupted_transport_and_disk_full_clean_up(self):
        response=Response(error=TimeoutError('transport failed'))
        with self.assertRaises(TimeoutError):self.call(Pool([response]))
        self.assertEqual(list(self.root.iterdir()),[]);self.assertTrue(response.closed)
        with patch('xcstream.update_download.os.fsync',side_effect=OSError(28,'full')):
            with self.assertRaises(OSError):self.call(Pool([Response()]))
        self.assertEqual(list(self.root.iterdir()),[])

    def test_cancellation_and_deadline_before_request(self):
        pool=Pool([]);self.cancel.set()
        with self.assertRaises(InterruptedError):self.call(pool)
        self.cancel.clear();times=iter([0,301])
        with self.assertRaises(TimeoutError):self.call(pool,clock=lambda:next(times))
        self.assertFalse(pool.calls);self.assertEqual(list(self.root.iterdir()),[])


if __name__=='__main__':unittest.main()
