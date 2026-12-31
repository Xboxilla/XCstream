"""Focused update suite for all six native build runners."""
from pathlib import Path
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'tests')]
MODULES=('test_update_catalog','test_update_trust','test_update_service','test_update_package',
         'test_update_install','test_update_download','test_update_startup','test_update_bootstrap',
         'test_update_keys','test_update_signing','test_update_tui','test_update_dashboard','test_stall_severity')
if __name__=='__main__':
    suite=unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromName(name) for name in MODULES)
    raise SystemExit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
