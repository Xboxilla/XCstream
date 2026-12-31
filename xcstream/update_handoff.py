"""Owned, pre-engine update startup handshake; never attach to an existing PID.

The candidate remains behind a barrier until the parent durably confirms the
installation. Failure cleanup uses XCstream's existing owned-process helper.
"""

import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time

from xcstream.processes import ManagedProcess
from xcstream.update_install import _atomic_json,_read_json


class ChildHandoff:
    def __init__(self, command, directory, token, release_instance, acquire_instance, *, timeout=240):
        self.command=list(command);self.directory=Path(directory);self.token=token
        self.release_instance=release_instance;self.acquire_instance=acquire_instance
        self.timeout=timeout;self.process=None;self.launched=False;self.control=None
        self.safe_to_restore=False

    def __enter__(self):
        self.control=Path(tempfile.mkdtemp(prefix='handoff-',dir=self.directory))
        _atomic_json(self.control/'request.json',dict(token=self.token,executable=str(Path(self.command[0]).resolve())))
        environment=dict(os.environ,XCSTREAM_UPDATE_CHILD=str(self.control),
                         PYINSTALLER_RESET_ENVIRONMENT='1')
        self.release_instance()
        try:
            # Windows shares the console group so Ctrl+C reaches the candidate
            # normally. A new Windows group disables Ctrl+C by default.
            group=ManagedProcess.spawn_group_kwargs() if os.name!='nt' else {}
            self.process=subprocess.Popen(self.command,env=environment,**group)
            deadline=time.monotonic()+self.timeout
            while time.monotonic()<deadline:
                if self.process.poll() is not None:raise RuntimeError('Updated application exited during startup')
                ready=_read_json(self.control/'ready.json')
                if ready=={'token':self.token}:return self
                time.sleep(.05)
            raise TimeoutError('Updated application did not complete startup')
        except BaseException:
            self._abort()
            raise

    def allow_launch(self):
        try:_atomic_json(self.control/'launch.json',dict(token=self.token))
        except OSError:
            # Replacement may have succeeded before directory sync failed.
            # Never mistake an already released candidate for a blocked child.
            if _read_json(self.control/'launch.json')!={'token':self.token}:raise
        self.launched=True

    def _abort(self):
        if self.process is not None:
            if os.name=='nt' and self.process.poll() is None:
                # A onefile bootloader has a child process. Terminating only
                # its parent can orphan that child. No engine has been released
                # on this failure path: terminate the owned tree as one unit.
                ManagedProcess._force_tree(self.process)
                try:self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:pass
                exited=self.process.poll() is not None
            else:
                exited=ManagedProcess.terminate_tree(self.process,10,5,close_pipes=False).exited
            if not exited:raise RuntimeError('Update child cleanup is incomplete; current application will not start')
        if not self.acquire_instance():raise RuntimeError('Instance ownership could not be reacquired; startup stopped')
        self.safe_to_restore=True
        self._cleanup()

    def _cleanup(self):
        if self.control is None:return
        for name in ('request.json','ready.json','launch.json'):
            (self.control/name).unlink(missing_ok=True)
        try:self.control.rmdir()
        except OSError:pass  # Do not recursively erase unexpected content.

    def __exit__(self,kind,value,tb):
        if kind is not None or not self.launched:self._abort()
        return False

    def wait(self):
        """Supervise only the child we launched; no rollback after engine release."""
        previous={}
        def forward(signum,_frame):
            if self.process.poll() is not None:return
            if os.name!='nt':
                ManagedProcess._signal_posix_group(self.process,signum)
            elif signum==signal.SIGINT:
                pass  # The shared console has already delivered Ctrl+C.
            else:self.process.terminate()
        for sig in (signal.SIGINT,signal.SIGTERM):
            previous[sig]=signal.signal(sig,forward)
        try:return self.process.wait()
        finally:
            for sig,handler in previous.items():signal.signal(sig,handler)
            self._cleanup()


def startup_barrier(executable, *, timeout=300):
    """Candidate hook after normal initialization, before clients are served."""
    value=os.environ.get('XCSTREAM_UPDATE_CHILD')
    if not value:return
    control=Path(value)
    request=_read_json(control/'request.json')
    if (not isinstance(request,dict) or set(request)!={'token','executable'}
            or request['executable']!=str(Path(executable).resolve())
            or not isinstance(request['token'],str) or len(request['token'])!=64
            or control.is_symlink()):
        raise ValueError('Invalid update startup handshake')
    token=request['token']
    _atomic_json(control/'ready.json',dict(token=token))
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        if _read_json(control/'launch.json')=={'token':token}:return
        time.sleep(.05)
    raise TimeoutError('Update startup approval was not received')
