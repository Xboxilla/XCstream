from contextlib import contextmanager
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock,patch

from xcstream.update_handoff import ChildHandoff
from xcstream.update_install import Installation
from xcstream.update_startup import interactive_update_allowed,startup_choice,install_selected
import test_update_package as package_fixture


class StartupPolicyTests(unittest.TestCase):
    def allowed(self,**changes):
        values=dict(frozen=True,stdin=Mock(isatty=lambda:True),stdout=Mock(isatty=lambda:True),
                    args=(),env={},container=False)
        return interactive_update_allowed(**(values|changes))

    def test_headless_service_source_and_container_never_prompt(self):
        self.assertTrue(self.allowed())
        for changes in (dict(frozen=False),dict(args=['--headless']),dict(args=['--setup']),
                        dict(env={'INVOCATION_ID':'fixture'}),dict(env={'container':'docker'}),
                        dict(env={'XCSTREAM_UPDATE_CHILD':'fixture'}),dict(container=True),
                        dict(stdin=Mock(isatty=lambda:False)),dict(stdout=Mock(isatty=lambda:False))):
            with self.subTest(changes=changes):self.assertFalse(self.allowed(**changes))

    def test_headless_is_nonblocking_current_quit_and_decline_do_not_install(self):
        service=Mock();choose=Mock()
        self.assertEqual(startup_choice(service,allowed=False,choose=choose),('current',None))
        service.initial_result.assert_not_called();choose.assert_not_called()
        for decision in ('current','quit','update'):
            choose.return_value=decision;ad=service.initial_result.return_value
            self.assertEqual(startup_choice(service,allowed=True,choose=choose),
                             (decision,ad if decision=='update' else None))
        service.initial_result.return_value=None;choose.reset_mock()
        self.assertEqual(startup_choice(service,allowed=True,choose=choose),('current',None))
        choose.assert_not_called()


class OrchestrationTests(unittest.TestCase):
    def setUp(self):
        fixture=package_fixture.PackageTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        self.fixture=fixture;self.archive,self.release=fixture.archive()
        self.store=Installation(fixture.base/'install');self.store.directory.mkdir()
        self.service=Mock(installed='0.9.11-beta');self.service.refresh_selected.return_value=self.release
        self.cancel=threading.Event()

    def run_install(self,launch,**extra):
        values=dict(instance_owned=True,cancel=self.cancel,launch_and_check=launch,
                    download=lambda *a,**k:self.archive)
        return install_selected(self.service,self.release,self.store,**(values|extra))

    def test_success_confirms_only_after_ready_and_releases_child(self):
        child=Mock()
        @contextmanager
        def launch(path,token):
            self.assertTrue(path.is_file());self.assertTrue((self.store.root/'pending.json').exists())
            yield child
        self.assertIs(self.run_install(launch),child)
        child.allow_launch.assert_called_once();self.assertIsNotNone(self.store.active())
        self.assertFalse(self.archive.exists());self.assertFalse((self.store.root/'pending.json').exists())

    def test_failure_before_ready_and_at_release_restore_original(self):
        for fail_at_ready in (True,False):
            self.archive,self.release=self.fixture.archive();self.service.refresh_selected.return_value=self.release
            child=Mock();child.allow_launch.side_effect=OSError('cannot release')
            @contextmanager
            def launch(path,token):
                if fail_at_ready:raise RuntimeError('bad application')
                yield child
            def owned_launch(path,token):
                result=launch(path,token);result.safe_to_restore=True;return result
            with self.assertRaises((RuntimeError,OSError)):self.run_install(owned_launch)
            self.assertIsNone(self.store.active());self.assertFalse(self.archive.exists())

    def test_unresolved_child_must_not_rollback_or_start_current(self):
        @contextmanager
        def launch(path,token):
            raise RuntimeError('child did not exit')
            yield
        with self.assertRaisesRegex(RuntimeError,'ownership is unresolved'):self.run_install(launch)
        self.assertIsNotNone(self.store.active())
        self.assertTrue((self.store.root/'pending.json').is_file())
        self.assertFalse(self.archive.exists())

    def test_no_instance_ownership_and_revoked_selection_never_download(self):
        downloader=Mock()
        with self.assertRaises(PermissionError):self.run_install(Mock(),instance_owned=False,download=downloader)
        downloader.assert_not_called();self.assertFalse(self.store.root.exists())
        self.service.refresh_selected.side_effect=ValueError('revoked')
        with self.assertRaises(ValueError):self.run_install(Mock(),download=downloader)
        downloader.assert_not_called();self.assertIsNone(self.store.active())


class NativePOSIXHandoffTests(unittest.TestCase):
    """Actual Python child processes, NOT native frozen-binary qualification."""
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name)
        self.release=Mock();self.acquire=Mock(return_value=True)

    def test_child_stays_blocked_until_confirmed_then_exits(self):
        marker=self.root/'engine-started'
        code=('import sys; from pathlib import Path; from xcstream.update_handoff import startup_barrier; '
              'startup_barrier(sys.executable,timeout=3); Path(sys.argv[1]).write_text("started")')
        with ChildHandoff([sys.executable,'-c',code,str(marker)],self.root,'a'*64,
                          self.release,self.acquire,timeout=3) as handoff:
            self.assertFalse(marker.exists());handoff.allow_launch()
        self.assertEqual(handoff.wait(),0);self.assertEqual(marker.read_text(),'started')
        self.release.assert_called_once();self.acquire.assert_not_called()
        self.assertEqual(list(self.root.glob('handoff-*')),[])

    def test_failed_child_and_timeout_are_reaped_before_instance_reacquisition(self):
        for code in ('raise SystemExit(3)','import time;time.sleep(30)'):
            with self.assertRaises((RuntimeError,TimeoutError)):
                with ChildHandoff([sys.executable,'-c',code],self.root,'b'*64,
                                  self.release,self.acquire,timeout=.15):pass
            self.assertEqual(list(self.root.iterdir()),[])
        self.assertEqual(self.acquire.call_count,2)


if __name__=='__main__':unittest.main()
