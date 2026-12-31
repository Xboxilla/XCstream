"""Pinned, architecture-checked external tools; never modify application discovery."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import subprocess
import tarfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def sha256(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def install(target, destination, architecture):
    manifest = json.loads((ROOT / 'packaging/media-dependencies.json').read_text())
    name, expected = manifest['targets'][target]
    cache = ROOT / 'artifacts/dependency-downloads'
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / name
    url = manifest['base_url'] + name
    if not archive.exists():
        with urllib.request.urlopen(url, timeout=120) as response:
            payload = response.read()
        if hashlib.sha256(payload).hexdigest() != expected:
            raise ValueError('Media dependency download hash mismatch')
        archive.write_bytes(payload)
    if sha256(archive) != expected:
        raise ValueError('Cached media dependency hash mismatch')
    destination.mkdir(parents=True, exist_ok=True)
    suffix = '.exe' if target.startswith('windows-') else ''
    allowed = {'ffmpeg' + suffix, 'ffprobe' + suffix}
    if name.endswith('.zip'):
        with zipfile.ZipFile(archive) as source:
            entries = [(i.filename, source.read(i)) for i in source.infolist() if not i.is_dir()]
    else:
        with tarfile.open(archive) as source:
            entries = []
            for member in source:
                if member.isdir():
                    continue
                if not member.isfile():
                    raise ValueError('Unexpected link/device in dependency archive')
                entries.append((member.name, source.extractfile(member).read()))
    tools = {}
    for member, payload in entries:
        path = PurePosixPath(member)
        if path.is_absolute() or '..' in path.parts:
            raise ValueError('Unsafe media archive member')
        if path.name not in allowed or path.name in tools:
            raise ValueError('Unexpected media archive content: ' + member)
        output = destination / path.name
        output.write_bytes(payload)
        output.chmod(0o755)
        actual_arch = architecture(output, target.split('-')[0])
        if actual_arch != target.split('-')[1]:
            raise ValueError('Media dependency architecture mismatch')
        result = subprocess.run([str(output), '-version'], capture_output=True, text=True,
                                errors='replace', timeout=30, check=True)
        version = result.stdout.splitlines()[0]
        if not version.startswith(path.stem + ' version 7.1.3'):
            raise ValueError('Unexpected media tool identity/release')
        tools[path.stem] = dict(filename='bin/' + path.name, sha256=sha256(output),
                               architecture=actual_arch, version=version)
    if set(tools) != {'ffmpeg', 'ffprobe'}:
        raise ValueError('Incomplete media pair')
    return dict(publisher=manifest['publisher'], release=manifest['release'],
                url=url, archive_sha256=expected, source_url=manifest['source_url'],
                tools=tools)
