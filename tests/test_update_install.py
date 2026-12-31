"""Installation transaction qualification entirely inside disposable directories."""
from dataclasses import replace
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from xcstream.update_install import Installation
import test_update_package as package_fixture


class InstallationTests(unittest.TestCase):
    def setUp(self):
        fixture=package_fixture.PackageTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        self.fixture=fixture;self.directory=fixture.base/'install';self.directory.mkdir()
        self.store=Installation(self.directory)
        for name in ('XCstream.json','XCstream.log','XCstream-old'):
            (self.directory/name).write_bytes(b'unchanged owner file')
        self.archive,self.release=fixture.archive()

    def prepare(self,**kwargs):
        return self.store.prepare(self.archive,self.release,'0.9.11-beta',instance_owned=True,**kwargs)

    def untouched(self):
        for name in ('XCstream.json','XCstream.log','XCstream-old'):
            self.assertEqual((self.directory/name).read_bytes(),b'unchanged owner file')

    def test_prepare_activate_confirm_and_persistence(self):
        with self.store.exclusive():
            record,token=self.prepare()
            self.assertIsNone(self.store.active())
            self.assertTrue(self.store.executable(record).is_file())
            self.store.activate(token);self.assertEqual(self.store.active(),record)
            self.store.confirm(token)
            self.assertFalse(self.store.recover())
        self.assertEqual(Installation(self.directory).active(),record)
        self.untouched()

    def test_interrupted_first_install_restores_original(self):
        for activate in (False,True):
            with self.store.exclusive():
                record,token=self.prepare()
                if activate:self.store.activate(token)
            # A fresh launcher cannot mistake unconfirmed publication for success.
            reopened=Installation(self.directory)
            with reopened.exclusive():
                self.assertTrue(reopened.recover());self.assertIsNone(reopened.active())
                self.assertTrue(reopened.executable(record).is_file())
            self.untouched()

    def test_failed_startup_restores_previous_bundle(self):
        with self.store.exclusive():
            record,token=self.prepare();self.store.activate(token);self.store.confirm(token)
            # Second transaction uses a newer signed-identity fixture.
            self.archive,self.release=self.fixture.archive(change=lambda r,f,p:r.update(version='0.9.13-beta'))
            self.release=replace(self.release,advertised=replace(self.release.advertised,tag='v0.9.13-beta'))
            newer,token=self.store.prepare(self.archive,self.release,'0.9.12-beta',instance_owned=True)
            self.store.activate(token);self.assertEqual(self.store.active(),newer)
            self.assertTrue(self.store.recover());self.assertEqual(self.store.active(),record)
        self.untouched()

    def test_lock_and_instance_ownership_required(self):
        with self.assertRaises(RuntimeError):self.prepare()
        with self.store.exclusive():
            with self.assertRaises(PermissionError):
                self.store.prepare(self.archive,self.release,'0.9.11-beta',instance_owned=False)
            with self.assertRaises(OSError),Installation(self.directory).exclusive():pass
            with self.assertRaises(RuntimeError),self.store.exclusive():pass
        with Installation(self.directory).exclusive():pass
        self.untouched()

    def test_no_downgrade_no_second_pending_no_wrong_token(self):
        with self.store.exclusive():
            for installed in ('0.9.12-beta','0.10.0-beta','1.0.0'):
                with self.assertRaises(ValueError):
                    self.store.prepare(self.archive,self.release,installed,instance_owned=True)
            _,token=self.prepare()
            with self.assertRaises(ValueError):self.prepare()
            for action in (self.store.activate,self.store.confirm):
                with self.assertRaises(ValueError):action('wrong-token')
            with self.assertRaises(ValueError):self.store.confirm(token)
            self.store.recover()

    def test_replacement_failure_leaves_rollback_journal_and_original(self):
        with self.store.exclusive():
            _,token=self.prepare()
            with patch('xcstream.update_install.os.replace',side_effect=PermissionError('denied')):
                with self.assertRaises(PermissionError):self.store.activate(token)
            self.assertIsNone(self.store.active())
            self.assertTrue(self.store.recover())
            self.assertEqual(list(self.store.root.glob('.*.json.*')),[])
        self.untouched()

    def test_symlink_and_untrusted_state_rejected(self):
        with self.store.exclusive():
            _,token=self.prepare()
            pending=self.store.root/'pending.json'
            raw=json.loads(pending.read_bytes());raw['candidate']['directory']='../escape'
            pending.write_text(json.dumps(raw))
            with self.assertRaises(ValueError):self.store.activate(token)
        self.untouched()

    def test_readonly_lookup_does_not_create_update_directory(self):
        self.assertIsNone(self.store.active());self.assertFalse(self.store.root.exists())


if __name__=='__main__':unittest.main()
