#!/usr/bin/env python3
"""Compatibility entry for existing v0.9.13 source launch commands."""
from pathlib import Path
import runpy

if __name__ == "__main__":
    runpy.run_path(str(Path(__file__).with_name("xcstream_main.py")), run_name="__main__")
else:
    from xcstream_main import *
    from xcstream_main import __version__
