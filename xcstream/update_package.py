"""Authenticated package staging only: never overwrite installed application/data."""
import hashlib
import json
import os
from pathlib import Path,PurePosixPath
import re
import shutil
import stat
import struct
import tempfile
import zipfile
from xcstream.update_trust import VerifiedRelease

_WINDOWS_RESERVED={'CON','PRN','AUX','NUL',*(f'COM{i}' for i in range(1,10)),*(f'LPT{i}' for i in range(1,10))}


def binary_arch(path, os_name):
    # Same header checks as the existing native release verifier.
    with path.open('rb') as handle:
        header=handle.read(64)
        if os_name=='linux':
            if header[:4]!=b'\x7fELF' or header[4]!=2:raise ValueError('not 64-bit ELF')
            return {62:'amd64',183:'arm64'}[struct.unpack_from('<H' if header[5]==1 else '>H',header,18)[0]]
        if os_name=='windows':
            if header[:2]!=b'MZ':raise ValueError('not PE')
            handle.seek(struct.unpack_from('<I',header,60)[0]);pe=handle.read(6)
            if pe[:4]!=b'PE\0\0':raise ValueError('invalid PE signature')
            return {0x8664:'amd64',0xaa64:'arm64'}[struct.unpack_from('<H',pe,4)[0]]
        if header[:4]!=b'\xcf\xfa\xed\xfe':raise ValueError('not thin native Mach-O')
        return {0x1000007:'amd64',0x100000c:'arm64'}[struct.unpack_from('<I',header,4)[0]]


def digest_file(path):
    with Path(path).open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()


def stage_package(archive, release, parent, *, cancel=None):
    """Return a new private stage directory; remove it entirely on any failure.

    Must be called after fresh TUF verification, never with cached discovery
    alone. The independent installer will own the returned directory.
    """
    if not isinstance(release,VerifiedRelease) or not re.fullmatch(r'[0-9a-f]{64}',release.sha256):
        raise ValueError('Authenticated package digest required')
    archive=Path(archive);parent=Path(parent)
    if archive.stat().st_size!=release.advertised.size or digest_file(archive)!=release.sha256:
        raise ValueError('Update package integrity mismatch')
    expected=release.advertised.package_name.removesuffix('.zip')
    target=release.advertised.target;os_name,arch=target.split('-')
    executable=expected+('.exe' if os_name=='windows' else '')
    parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    if parent.is_symlink():raise ValueError('Unsafe staging directory')
    stage=Path(tempfile.mkdtemp(prefix='stage-',dir=parent))
    try:
        with zipfile.ZipFile(archive) as package:
            entries=package.infolist()
            if len(entries)>4096 or sum(e.file_size for e in entries)>2*1024**3:
                raise ValueError('Update expansion limit exceeded')
            seen=set()
            for entry in entries:
                if cancel is not None and cancel.is_set():raise InterruptedError('Update staging cancelled')
                name=entry.filename;parts=PurePosixPath(name).parts
                if (entry.orig_filename != name or not parts or parts[0]!=expected or len(parts)<2 or any(p in ('','.','..') for p in name.split('/'))
                        or '\\' in name or ':' in name or name.startswith('/')
                        or name.casefold() in seen or entry.flag_bits & 1 or entry.is_dir()
                        or any(p.rstrip(' .')!=p or p.split('.')[0].upper() in _WINDOWS_RESERVED for p in parts)
                        or stat.S_IFMT(entry.external_attr>>16) not in (0,stat.S_IFREG)):
                    raise ValueError('Unsafe or duplicate update member')
                seen.add(name.casefold())
                relative=PurePosixPath(*parts[1:])
                # Current native packages contain application files only.
                if relative.name in ('XCstream.json','XCstream.log','hdhomerun-identities.json'):
                    raise ValueError('Persistent user data must not be packaged')
                destination=stage/str(relative);destination.parent.mkdir(parents=True,exist_ok=True)
                with package.open(entry) as source,destination.open('xb') as output:
                    while True:
                        if cancel is not None and cancel.is_set():raise InterruptedError('Update staging cancelled')
                        block=source.read(65536)
                        if not block:break
                        output.write(block)
                    output.flush();os.fsync(output.fileno())
                destination.chmod(0o700 if str(relative)==executable or parts[1]=='bin' else 0o600)
        manifest=stage/'BUILD.json'
        if manifest.stat().st_size>2*1024**2:raise ValueError('Update manifest exceeds bound')
        record=json.loads(manifest.read_bytes())
        if (record.get('version')!=release.advertised.tag.removeprefix('v') or record.get('target')!=target
                or record.get('binary_filename')!=executable or record.get('tracked_tree_dirty') is not False
                or record.get('verified_binary_architecture')!=arch):
            raise ValueError('Update build identity mismatch')
        hashes={executable:record['binary_sha256'],**record.get('runtime_files',{})}
        tools=record['media_dependencies']['tools']
        for name in ('ffmpeg','ffprobe'):
            filename='bin/'+name+('.exe' if os_name=='windows' else '')
            if tools[name]['filename']!=filename:raise ValueError('Unexpected bundled media path')
            hashes[filename]=tools[name]['sha256']
            if binary_arch(stage/filename,os_name)!=arch:raise ValueError('Bundled media architecture mismatch')
        if binary_arch(stage/executable,os_name)!=arch:raise ValueError('Executable architecture mismatch')
        if record.get('bundle_mode')!=('onedir' if os_name=='linux' else 'onefile'):
            raise ValueError('Wrong update bundle layout')
        if os_name=='linux' and '_internal/base_library.zip' not in hashes:
            raise ValueError('Missing frozen runtime')
        for name,digest in hashes.items():
            path=PurePosixPath(name)
            if path.is_absolute() or '..' in path.parts or '\\' in name or ':' in name:
                raise ValueError('Unsafe manifest path')
            if digest_file(stage/name)!=digest:raise ValueError('Bundled file checksum mismatch')
        # Commit directory entries as well as file data before publishing a
        # pointer to the bundle. A power loss must not leave a durable pointer
        # to runtime files whose directory entries were never synchronized.
        if os.name!='nt':
            directories=[p for p in stage.rglob('*') if p.is_dir()]+[stage,parent]
            for directory in sorted(directories,key=lambda p:len(p.parts),reverse=True):
                descriptor=os.open(directory,os.O_RDONLY|os.O_DIRECTORY)
                try:os.fsync(descriptor)
                finally:os.close(descriptor)
        return stage
    except BaseException:
        shutil.rmtree(stage)
        raise
