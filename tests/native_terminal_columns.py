"""Isolated multilingual HUD fixture; no real tuner or terminal required."""
import re
from pathlib import Path
import runpy
import shutil
import sys
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
M = runpy.run_path(str(ROOT/'xcstream_main.py'))
G = M['_terminal_table_lines'].__globals__


def fields(snaps, width):
    """Capture production-fitted fields before they are combined into rows."""
    captured = []
    fit = M['_terminal_fit']
    def record(*args, **kwargs):
        value = fit(*args, **kwargs)
        captured.append(value)
        return value
    with patch.dict(G, _terminal_fit=record):
        lines = M['_terminal_table_lines'](snaps, width)
    assert len(captured) == 10 * (len(snaps)+1)
    widths, gap = M['_terminal_table_layout'](width)
    gutter = max(0, width-4-sum(widths)-9*gap)
    columns = []; column = 3
    for i, size in enumerate(widths):
        columns.append(column)
        column += size + gap + (gutter if i == 4 else 0)
    return columns, [captured[i:i+10] for i in range(0,len(captured),10)], lines[0]


def fixture():
    now = time.time(); steady = time.monotonic()
    snaps = []
    for i, (status, title, fraction) in enumerate((
        ('STREAMING','חדשות + News 12',.25),
        ('STALLED','כאן חדשות',.5),
        ('OUTAGE','العربية أخبار',.75),
        ('STREAMING','כאן חדשות + News 12',.5),
        ('TUNING','',0),('IDLE','',0)),1):
        active = status not in ('IDLE','TUNING')
        snaps.append(dict(tid=f'T{i}',status=status,secured=active,sess=steady-60,
            stall_s=steady-9,slate_s=steady-15,absorbed=1 if active else 0,
            recoveries=2 if active else 0,channel='Test — בדיקה',title=title,
            prog_s=now-fraction*100 if active else 0,
            prog_e=now+(1-fraction)*100 if active else 0,
            vcodec='HEVC' if active else '---',acodec='AAC' if active else '---',
            bps=962500 if active else 0))
    return snaps


