"""Versioned update transaction. Never overwrite application or user-data files.

The caller must hold XCstream's existing instance ownership for the entire
transaction. This additional installation-local lock excludes other updater
processes. No engine/process termination or signal handling lives here.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import stat

from xcstream.update_catalog import Version
from xcstream.update_package import stage_package


def _private_directory(path):
    path=Path(path)
    path.mkdir(mode=0o700,parents=True,exist_ok=True)
    info=path.lstat()
    if not stat.S_ISDIR(info.st_mode):raise ValueError('Unsafe update directory')
    if os.name!='nt' and (info.st_uid!=os.getuid() or info.st_mode & 0o022):
        raise PermissionError('Update directory is not privately owned')
    return path


def _sync_directory(path):
    if os.name!='nt':
        descriptor=os.open(path,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(descriptor)
        finally:os.close(descriptor)


def _atomic_json(path, value):
    temporary=path.with_name('.'+path.name+'.'+secrets.token_hex(12))
    try:
        descriptor=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(descriptor,'wb') as output:
            output.write(json.dumps(value,sort_keys=True).encode()+b'\n')
            output.flush();os.fsync(output.fileno())
        os.replace(temporary,path)
        _sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _read_json(path):
    if path.is_symlink():raise ValueError('Unsafe update state file')
    try:
        if path.stat().st_size>16384:raise ValueError('Update state exceeds bound')
        return json.loads(path.read_bytes())
    except FileNotFoundError:return None


class Installation:
    def __init__(self, directory):
        self.directory=Path(directory)
        self.root=self.directory/'.xcstream-updates'
        self.locked=False

    @contextmanager
    def exclusive(self):
        if self.locked:raise RuntimeError('Update lock is already held')
        _private_directory(self.root)
        flags=os.O_RDWR|os.O_CREAT|getattr(os,'O_NOFOLLOW',0)
        descriptor=os.open(self.root/'installation.lock',flags,0o600)
        held=False
        try:
            info=os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:raise ValueError('Unsafe update lock')
            if os.name=='nt':
                import msvcrt
                if info.st_size==0:os.write(descriptor,b'0')
                os.lseek(descriptor,0,0);msvcrt.locking(descriptor,msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(descriptor,fcntl.LOCK_EX|fcntl.LOCK_NB)
            held=self.locked=True
            yield self
        finally:
            self.locked=False
            if held:
                if os.name=='nt':
                    os.lseek(descriptor,0,0);msvcrt.locking(descriptor,msvcrt.LK_UNLCK,1)
                else:fcntl.flock(descriptor,fcntl.LOCK_UN)
            os.close(descriptor)

    def _require_lock(self):
        if not self.locked:raise RuntimeError('Exclusive installation ownership required')

    def active(self):
        """Read-only lookup: no directory creation during ordinary launch."""
        value=_read_json(self.root/'active.json')
        if value is not None:self._validate(value)
        return value

    def _validate(self,value):
        if not isinstance(value,dict) or set(value)!= {'version','directory','executable','sha256'}:
            raise ValueError('Invalid installed update record')
        Version.parse(value['version'])
        for key in ('directory','executable'):
            if not isinstance(value[key],str) or not re.fullmatch(r'[A-Za-z0-9_.+-]+',value[key]) or value[key] in ('.','..'):
                raise ValueError('Invalid installed update path')
        if not isinstance(value['sha256'],str) or not re.fullmatch('[0-9a-f]{64}',value['sha256']):
            raise ValueError('Invalid installed update digest')
        candidate=self.root/'versions'/value['directory']
        if candidate.is_symlink() or (candidate/value['executable']).is_symlink():
            raise ValueError('Unsafe installed update path')

    def executable(self,value):
        self._validate(value)
        return self.root/'versions'/value['directory']/value['executable']

    def prepare(self, archive, release, installed, *, instance_owned, cancel=None):
        self._require_lock()
        if not instance_owned:raise PermissionError('XCstream instance ownership required')
        if Version.parse(release.advertised.tag)<=Version.parse(installed):
            raise ValueError('Update must be newer than the running version')
        if _read_json(self.root/'pending.json') is not None:
            raise ValueError('An earlier update has not completed recovery')
        previous=self.active()
        if previous and Version.parse(release.advertised.tag)<=Version.parse(previous['version']):
            raise ValueError('Update must be newer than the active version')
        versions=_private_directory(self.root/'versions')
        stage=stage_package(archive,release,versions,cancel=cancel)
        record=json.loads((stage/'BUILD.json').read_bytes())
        value=dict(version=release.advertised.tag,directory=stage.name,
                   executable=record['binary_filename'],sha256=record['binary_sha256'])
        self._validate(value)
        token=secrets.token_hex(32)
        # Persist rollback information before changing the active pointer.
        _atomic_json(self.root/'pending.json',dict(previous=previous,candidate=value,token=token))
        return value,token

    def activate(self, token):
        self._require_lock()
        pending=self._pending(token)
        _atomic_json(self.root/'active.json',pending['candidate'])

    def confirm(self, token):
        """Called only after the new application's bounded startup handshake."""
        self._require_lock()
        pending=self._pending(token)
        if self.active()!=pending['candidate']:raise ValueError('Update is not active')
        (self.root/'pending.json').unlink()
        _sync_directory(self.root)

    def _pending(self, token):
        pending=_read_json(self.root/'pending.json')
        if (not isinstance(pending,dict) or set(pending)!= {'previous','candidate','token'}
                or not isinstance(token,str) or not secrets.compare_digest(pending['token'],token)):
            raise ValueError('Update transaction ownership mismatch')
        self._validate(pending['candidate'])
        if pending['previous'] is not None:self._validate(pending['previous'])
        return pending

    def recover(self):
        """An interrupted/unacknowledged update always returns to the prior bundle.

        Keep bundles for diagnosis/rollback. Never remove a potentially running
        executable or recursively clean the installation/user-data directory.
        """
        self._require_lock()
        raw=_read_json(self.root/'pending.json')
        if raw is None:return False
        pending=self._pending(raw.get('token'))
        if pending['previous'] is None:
            (self.root/'active.json').unlink(missing_ok=True)
            _sync_directory(self.root)
        else:_atomic_json(self.root/'active.json',pending['previous'])
        (self.root/'pending.json').unlink()
        _sync_directory(self.root)
        return True

    def restore_previous(self, candidate, previous):
        """Only after the startup adapter has stopped/reaped its failed child."""
        self._require_lock()
        if self.active()!=candidate:raise ValueError('Active update ownership changed')
        if previous is None:
            (self.root/'active.json').unlink()
            _sync_directory(self.root)
        else:
            self._validate(previous)
            _atomic_json(self.root/'active.json',previous)
