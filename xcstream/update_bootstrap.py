"""Small stable-entrypoint helpers for versioned native application bundles."""
from pathlib import Path
import os
import signal
import subprocess

from xcstream.update_install import Installation, _read_json
from xcstream.update_package import digest_file


def installation_directory(executable):
    directory=Path(executable).resolve().parent
    if directory.parent.name=='versions' and directory.parent.parent.name=='.xcstream-updates':
        return directory.parent.parent.parent
    return directory


def selected_executable(executable, *, recover=False):
    """Read-only dispatch, or recovery when caller owns the instance lock."""
    executable=Path(executable).resolve();root=installation_directory(executable)
    store=Installation(root)
    if not store.root.exists():return None
    # The installer parent retains exclusive transaction ownership while the
    # candidate is at its startup barrier. Do not try to take its lock here.
    if os.environ.get('XCSTREAM_UPDATE_CHILD'):return None
    if recover:
        with store.exclusive():store.recover()
    active=store.active()
    pending=_read_json(store.root/'pending.json')
    if pending is not None:
        # An interrupted transaction is not a successful installation. Do not
        # modify its journal before ordinary instance ownership is acquired.
        active=store._pending(pending.get('token'))['previous']
    if active is None:return None
    selected=store.executable(active)
    if selected.resolve()==executable:return None
    if not selected.is_file() or digest_file(selected)!=active['sha256']:
        raise ValueError('Installed update integrity check failed')
    return selected


def launch_installed(executable,args):
    """Dispatch an already confirmed bundle, not an installation or update check."""
    command=[str(executable),*args]
    environment=dict(os.environ,PYINSTALLER_RESET_ENVIRONMENT='1')
    if os.name!='nt':
        os.execve(command[0],command,environment)
        raise RuntimeError('Application dispatch unexpectedly returned')
    # Windows has no POSIX process replacement. Share the console so Ctrl+C is
    # delivered to the child, and keep the launcher alive for service ownership.
    previous=signal.signal(signal.SIGINT,lambda *_:None)
    try:
        child=subprocess.Popen(command,env=environment)
        return child.wait()
    finally:signal.signal(signal.SIGINT,previous)
