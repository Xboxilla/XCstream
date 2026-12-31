"""Check consumers of the release identity without starting the application."""
import inspect
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from xcstream import __version__, input_sources, setup, setup_tui

ROOT = Path(__file__).resolve().parents[1]


class SourceIdentity(unittest.TestCase):
    def test_compatibility_entry_and_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            outputs = [subprocess.check_output(
                [sys.executable, "-B", str(ROOT / script), "--help"], cwd=tmp,
                timeout=15, text=True) for script in ("xcstream_main.py", "XCstream_v0.9.13-beta.py")]
            self.assertEqual(*outputs)
            self.assertIn(f"XCstream v{__version__}", outputs[0])
            self.assertFalse(list(Path(tmp).iterdir()))

    def test_setup_and_source_share_version(self):
        for consumer in (setup.terminal_setup, setup_tui.SetupApplication):
            self.assertEqual(inspect.signature(consumer).parameters["version"].default, __version__)
        self.assertEqual(input_sources.__version__, __version__)
