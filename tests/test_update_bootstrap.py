import ast
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from xcstream.update_bootstrap import installation_directory,selected_executable
from xcstream.update_install import Installation
import test_update_package as package_fixture


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        fixture=package_fixture.PackageTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        self.fixture=fixture;self.root=fixture.base/'install';self.root.mkdir()
        self.original=self.root/'original';self.original.write_bytes(b'original executable fixture')
        self.store=Installation(self.root)

    def prepare(self):
        archive,release=self.fixture.archive()
        record,token=self.store.prepare(archive,release,'0.9.11-beta',instance_owned=True)
        self.store.activate(token)
        return record,token

    def test_confirmed_bundle_dispatch_and_persistent_installation_directory(self):
        with self.store.exclusive():
            record,token=self.prepare();self.store.confirm(token)
        child=self.store.executable(record)
        self.assertEqual(selected_executable(self.original),child.resolve())
        self.assertIsNone(selected_executable(child))
        self.assertEqual(installation_directory(child),self.root.resolve())
        self.assertEqual(installation_directory(self.original),self.root.resolve())

    def test_pending_transaction_does_not_dispatch_unconfirmed_candidate(self):
        with self.store.exclusive():self.prepare()
        self.assertIsNone(selected_executable(self.original))
        self.assertTrue((self.store.root/'pending.json').exists())
        self.assertIsNone(selected_executable(self.original,recover=True))
        self.assertFalse((self.store.root/'pending.json').exists())

    def test_candidate_does_not_contend_with_parent_transaction(self):
        with self.store.exclusive():
            record,token=self.prepare()
            with patch.dict('os.environ',XCSTREAM_UPDATE_CHILD='owned-handshake'):
                self.assertIsNone(selected_executable(self.store.executable(record)))

    def test_damaged_installed_executable_is_never_dispatched(self):
        with self.store.exclusive():
            record,token=self.prepare();self.store.confirm(token)
        self.store.executable(record).write_bytes(b'corrupt')
        with self.assertRaises(ValueError):selected_executable(self.original)

    def test_entry_integration_is_pre_engine_and_config_location_is_stable(self):
        source=(Path(__file__).resolve().parents[1]/'xcstream_main.py').read_text()
        tree=ast.parse(source)
        main=next(n for n in tree.body if isinstance(n,ast.If) and '__name__' in ast.unparse(n.test))
        body=ast.unparse(main)
        self.assertLess(body.index('selected_executable(sys.executable)'),body.index('parser.parse_args()'))
        self.assertLess(body.index('install_selected('),body.index('atexit.register(ironclad_exit)'))
        startup=body.rindex('startup_barrier(sys.executable)')
        self.assertLess(body.index('_load_initial_lineup()'),startup)
        self.assertLess(startup,body.index("APP.start_worker('proxy-http'"))
        diagnostic=next(n for n in main.body if isinstance(n,ast.If) and ast.unparse(n.test)=='args.update_self_check')
        self.assertIn('raise SystemExit(0)',ast.unparse(diagnostic))
        self.assertNotIn('APP.start_worker',ast.unparse(diagnostic))
        self.assertIn("interactive=False if os.environ.get('XCSTREAM_UPDATE_CHILD') else None",body)
        self.assertIn('_DEFAULT_CONFIG_PATH = _INSTALL_DIR / "XCstream.json"',source)
        self.assertIn('return str(_INSTALL_DIR / "XCstream.log")',source)


if __name__=='__main__':unittest.main()
