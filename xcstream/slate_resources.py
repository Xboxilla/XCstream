"""Static, conservative CPU budget for background Custom Slate encoding only."""
import os
from pathlib import Path, PurePosixPath
import sys


def encoder_budget(count):
    if not isinstance(count, int) or count <= 2: return 1
    if count <= 5: return 2
    if count <= 7: return 3
    return 4


def linux_quota_limit(proc=Path('/proc/self')):
    """Minimum visible ancestor quota; None means limits cannot be trusted.

    Infinity means no quota was imposed. Resolve this process's cgroup through
    mountinfo (including cgroup namespaces), not a host-wide guessed location.
    """
    try:
        groups = [line.split(':', 2) for line in (proc/'cgroup').read_text().splitlines()]
        mounts = [line.split(' - ', 1) for line in (proc/'mountinfo').read_text().splitlines()]
        limit = float('inf')
        for _, controllers, group in groups:
            v2 = not controllers
            if not v2 and 'cpu' not in controllers.split(','): continue
            matched = False
            for left, right in mounts:
                info, fs = left.split(), right.split()
                if fs[0] != ('cgroup2' if v2 else 'cgroup'): continue
                if not v2 and 'cpu' not in fs[2].split(','): continue
                # Escaped/ambiguous mount paths are uncommon; fail conservative.
                if '\\' in info[3] + info[4] or '..' in PurePosixPath(group).parts: return None
                root = PurePosixPath(info[3])
                try: relative = PurePosixPath(group).relative_to(root)
                except ValueError: continue
                mount = Path(info[4]); current = mount / str(relative)
                matched = True
                while True:
                    if v2:
                        try: quota, period = (current/'cpu.max').read_text().split()
                        except FileNotFoundError: quota, period = 'max', '100000'
                        quota = -1 if quota == 'max' else int(quota)
                        period = int(period)
                    else:
                        quota = int((current/'cpu.cfs_quota_us').read_text())
                        period = int((current/'cpu.cfs_period_us').read_text())
                    if period <= 0 or quota == 0 or quota < -1: return None
                    if quota > 0: limit = min(limit, max(1, quota // period))
                    if current == mount: break
                    current = current.parent
                break
            if not matched: return None
        return limit
    except (OSError, ValueError, IndexError):
        return None


def available_processors():
    try:
        count = getattr(os, 'process_cpu_count', os.cpu_count)()
        if not isinstance(count, int) or count < 1: return None
        if hasattr(os, 'sched_getaffinity'):
            count = min(count, len(os.sched_getaffinity(0)))
        if sys.platform.startswith('linux'):
            quota = linux_quota_limit()
            if quota is None: return None
            count = min(count, quota)
        return int(count) if count > 0 else None
    except (OSError, ValueError, NotImplementedError):
        return None
