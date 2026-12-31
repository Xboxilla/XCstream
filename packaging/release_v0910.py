"""Fail-closed verification/assembly of the six binary-only release ZIPs."""
import argparse
from email.parser import Parser
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
import zipfile

from build import VERSION, binary_arch
from media_dependencies import sha256

ROOT = Path(__file__).resolve().parents[1]
TARGETS = set(json.loads((ROOT/'packaging/media-dependencies.json').read_text())['targets'])
DOCS = {'README.md', 'RELEASE.md', 'KERNEL-MEDIA-SERVER.md', 'LICENSE-XCSTREAM.md'}
NOTICES = {'notices/' + p.name for p in (ROOT/'packaging/notices').iterdir() if p.is_file()}
SETUP_METADATA_ROOT = '_internal/prompt_toolkit-3.0.52.dist-info/'
SETUP_METADATA = {SETUP_METADATA_ROOT + name for name in (
    'INSTALLER', 'METADATA', 'RECORD', 'REQUESTED', 'WHEEL', 'top_level.txt',
    'licenses/AUTHORS.rst', 'licenses/LICENSE')}
UPDATE_METADATA = {
    f'_internal/{package}/{name}'
    for package in ('tuf-7.0.1.dist-info', 'securesystemslib-1.6.0.dist-info',
                    'cryptography-51.0.1.dist-info')
    for name in ('INSTALLER','METADATA','RECORD','REQUESTED','WHEEL','licenses/LICENSE')
} | {'_internal/tuf-7.0.1.dist-info/licenses/LICENSE-MIT',
     '_internal/cryptography-51.0.1.dist-info/licenses/LICENSE.APACHE',
     '_internal/cryptography-51.0.1.dist-info/licenses/LICENSE.BSD',
     '_internal/cryptography-51.0.1.dist-info/sboms/cryptography-rust.cyclonedx.json',
     '_internal/cryptography-51.0.1.dist-info/sboms/sbom.json',
     '_internal/setuptools/_vendor/jaraco/text/Lorem ipsum.txt',
     '_internal/certifi/cacert.pem', '_internal/certifi/py.typed'}


def verify_zip(archive, commit):
    with zipfile.ZipFile(archive) as z:
        names = z.namelist()
        if len(names) != len(set(names)):
            raise ValueError('Duplicate ZIP members')
        root = archive.stem
        record = json.loads(z.read(root+'/BUILD.json'))
        target = record['target']
        expected_root = f'XCstream-{VERSION}-{target}'
        executable = expected_root + ('.exe' if target.startswith('windows-') else '')
        tools = {'bin/ffmpeg', 'bin/ffprobe'}
        if target.startswith('windows-'):
            tools = {name+'.exe' for name in tools}
        runtime = record.get('runtime_files', {})
        if target.startswith('linux-'):
            if record.get('bundle_mode') != 'onedir' or '_internal/base_library.zip' not in runtime:
                raise ValueError('Linux requires the single-process frozen runtime')
        elif record.get('bundle_mode') != 'onefile' or runtime:
            raise ValueError('Unexpected runtime layout')
        if set(runtime) & SETUP_METADATA:
            if not SETUP_METADATA <= set(runtime):
                raise ValueError('Incomplete Setup dependency metadata')
            metadata = Parser().parsestr(z.read(root+'/'+SETUP_METADATA_ROOT+'METADATA').decode('utf-8'))
            if metadata['Name'] != 'prompt_toolkit' or metadata['Version'] != '3.0.52':
                raise ValueError('Incorrect Setup dependency metadata')
        for member, digest in runtime.items():
            parts = PurePosixPath(member).parts
            if (len(parts) < 2 or parts[0] != '_internal' or any(p in ('.', '..') for p in parts)
                    or '\\' in member or member.startswith('/')
                    or not (member == '_internal/base_library.zip' or member in SETUP_METADATA or member in UPDATE_METADATA
                            or re.fullmatch(r'[A-Za-z0-9_.+-]+\.so(?:\.[0-9]+)*', parts[-1]))):
                raise ValueError('Unexpected frozen runtime file/source-leak risk')
            data = z.read(root+'/'+member)
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError('Frozen runtime checksum mismatch')
            if member.endswith('.zip'):
                with zipfile.ZipFile(io.BytesIO(data)) as library:
                    for entry in library.namelist():
                        if (not entry.endswith('.pyc') or '..' in PurePosixPath(entry).parts
                                or entry.startswith(('/', 'xcstream/'))):
                            raise ValueError('Unexpected frozen standard library content')
        allowed = {root+'/'+p for p in DOCS | NOTICES | tools | {executable, 'BUILD.json'} | set(runtime)}
        if target not in TARGETS or root != expected_root or set(names) != allowed:
            raise ValueError('Unexpected package content/source-leak risk')
        if (record['git_commit'] != commit or record['version'] != VERSION
                or record['tracked_tree_dirty'] or not record['ffmpeg_included']
                or record['binary_filename'] != executable
                or record['verified_binary_architecture'] != target.split('-')[1]):
            raise ValueError('Incorrect or dirty build provenance')
        pinned = json.loads((ROOT/'packaging/media-dependencies.json').read_text())
        dep = record['media_dependencies']
        if dep['archive_sha256'] != pinned['targets'][target][1] or dep['release'] != pinned['release']:
            raise ValueError('Dependency provenance differs from pins')
        checks = [(executable, record['binary_sha256'])]
        for name in ('ffmpeg', 'ffprobe'):
            tool = dep['tools'][name]
            expected = 'bin/'+name+('.exe' if target.startswith('windows-') else '')
            if tool['filename'] != expected or tool['architecture'] != target.split('-')[1]:
                raise ValueError('Incorrect media dependency identity')
            checks.append((expected, tool['sha256']))
        with tempfile.TemporaryDirectory(prefix='xcstream-archive-check-') as tmp:
            for member, expected_hash in checks:
                data = z.read(root+'/'+member)
                if hashlib.sha256(data).hexdigest() != expected_hash:
                    raise ValueError('Package executable checksum mismatch')
                path = Path(tmp)/Path(member).name
                path.write_bytes(data)
                if binary_arch(path, target.split('-')[0]) != target.split('-')[1]:
                    raise ValueError('Wrong executable architecture')
        for name in DOCS:
            text = z.read(root+'/'+name).decode('utf-8')
            if name != 'LICENSE-XCSTREAM.md' and f'XCstream v{VERSION}' not in text:
                raise ValueError('Stale package documentation')
            if (name == 'LICENSE-XCSTREAM.md' and text.replace('\r\n', '\n')
                    != (ROOT/'packaging'/name).read_text(encoding='utf-8')):
                raise ValueError('Incorrect XCstream license')
        return record


def verify(directory, commit):
    if len(commit) != 40 or any(c not in '0123456789abcdef' for c in commit):
        raise ValueError('Full source SHA required')
    directory = Path(directory)
    records = [verify_zip(p, commit) for p in sorted(directory.glob('*.zip'))]
    if len(records) != 6 or {b['target'] for b in records} != TARGETS:
        raise ValueError('Six unique targets required')
    expected = {f'XCstream-{VERSION}-{t}.zip' for t in TARGETS} | DOCS | {'BUILD.json','SHA256SUMS'}
    if {p.name for p in directory.iterdir()} != expected:
        raise ValueError('Unexpected release files')
    manifest = json.loads((directory/'BUILD.json').read_text())
    if manifest != dict(version=VERSION, git_commit=commit, builds=records):
        raise ValueError('Release and ZIP provenance disagree')
    hashes = {}
    for line in (directory/'SHA256SUMS').read_text().splitlines():
        value, name = line.split('  ', 1)
        if name in hashes or name not in expected:
            raise ValueError('Unexpected checksum entry')
        hashes[name] = value
    if set(hashes) != expected - {'SHA256SUMS'}:
        raise ValueError('Incomplete checksum manifest')
    for name, value in hashes.items():
        if sha256(directory/name) != value:
            raise ValueError('Published checksum mismatch')
    return records


def assemble(source, destination, commit):
    destination.mkdir(parents=True, exist_ok=False)
    records = []
    for archive in sorted(source.rglob(f'XCstream-{VERSION}-*.zip')):
        record = verify_zip(archive, commit)
        if any(b['target'] == record['target'] for b in records):
            raise ValueError('Duplicate build target')
        records.append(record)
        shutil.copy2(archive, destination/archive.name)
    # Sort exactly as verification's archive-name order.
    records.sort(key=lambda b: b['target'])
    (destination/'BUILD.json').write_text(json.dumps(dict(version=VERSION,
        git_commit=commit, builds=records), indent=2)+'\n')
    for name in DOCS:
        source_name = name
        shutil.copy2(ROOT/'packaging'/source_name, destination/name)
    (destination/'SHA256SUMS').write_text(''.join(
        f'{sha256(p)}  {p.name}\n' for p in sorted(destination.iterdir())))
    return verify(destination, commit)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('directory', type=Path)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.output:
        assemble(args.directory, args.output, args.commit)
    else:
        verify(args.directory, args.commit)
    print('PASS: six packages, native binary/tool architectures, exact source SHA, source-free allowlist and checksums')
