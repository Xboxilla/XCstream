"""Native-only reproducible build, smoke, provenance and archive assembly."""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'packaging'))
from media_dependencies import install
from xcstream import __version__ as VERSION

def binary_arch(path, os_name):
    with path.open('rb') as handle:
        header = handle.read(64)
        if os_name == 'linux':
            if header[:4] != b'\x7fELF' or header[4] != 2: raise ValueError('not 64-bit ELF')
            return {62:'amd64', 183:'arm64'}[struct.unpack_from('<H' if header[5] == 1 else '>H', header, 18)[0]]
        if os_name == 'windows':
            if header[:2] != b'MZ': raise ValueError('not PE')
            handle.seek(struct.unpack_from('<I', header, 60)[0]); pe = handle.read(6)
            if pe[:4] != b'PE\0\0': raise ValueError('invalid PE signature')
            return {0x8664:'amd64', 0xaa64:'arm64'}[struct.unpack_from('<H', pe, 4)[0]]
        if header[:4] != b'\xcf\xfa\xed\xfe': raise ValueError('not thin native Mach-O')
        return {0x1000007:'amd64', 0x100000c:'arm64'}[struct.unpack_from('<I', header, 4)[0]]

def smoke(binary):
    from PyInstaller.archive.readers import CArchiveReader
    frozen = CArchiveReader(str(binary))
    pyz = frozen.open_embedded_archive('PYZ.pyz')
    assert {'xcstream.setup', 'xcstream.setup_ui', 'xcstream.setup_tui',
            'prompt_toolkit', 'wcwidth', 'xcstream.storage', 'xcstream.direct', 'xcstream.input_sources',
            'xcstream.matched_slate', 'xcstream.custom_slate', 'xcstream.media_tools',
            'xcstream.setup_paths', 'xcstream.slate_resources', 'xcstream.terminal',
            'xcstream.update_service', 'xcstream.update_trust', 'xcstream.update_root',
            'xcstream.update_install', 'xcstream.update_handoff', 'xcstream.update_tui',
            'tuf', 'securesystemslib', 'cryptography', 'urllib3', 'certifi'} <= set(pyz.toc)
    with tempfile.TemporaryDirectory(prefix='xcstream-package-smoke-') as directory:
        root = Path(directory); copied = root / binary.name; shutil.copy2(binary, copied)
        if (binary.parent / '_internal').is_dir():
            shutil.copytree(binary.parent / '_internal', root / '_internal')
        env = {k:v for k,v in os.environ.items() if not k.startswith(('XC_', '_PYI', 'PYINSTALLER'))}
        for flags, expected in ((['--help'], 0), (['--update-self-check'], 0), (['--generate-config', str(root/'starter.json')], 0),
                                (['--headless', '--config', str(root/'missing.json')], 2)):
            result = subprocess.run([str(copied), *flags], stdin=subprocess.DEVNULL,
                capture_output=True, env=env, cwd=root, timeout=40)
            if result.returncode != expected:
                raise RuntimeError(f'frozen smoke failed ({expected} expected): {result.stderr.decode(errors="replace")}')
            if flags == ['--help']: assert VERSION.encode() in result.stdout and b'--setup' in result.stdout
        config = json.loads((root/'starter.json').read_text())
        assert config['direct_enabled'] is False and config['available_tuners'] == 5
        assert (config['ffmpeg_path'], config['ffprobe_path']) == ('', '')
        assert 'show_options_access_url' not in config
        assert config['web_refresh_secs'] == config['hud_refresh_secs'] == 1
        assert 'protected_slate_handoff' not in config and 'streaming_priority' not in config
        assert tuple(config[k] for k in ('check_interval','stall_detect_ticks',
            'stall_active_restart','drop_retry_delay','process_terminate_timeout_secs',
            'min_serve_bytes')) == (2.,25,45,3,3.,131072)
    return ['native frozen help/version', 'native frozen config generation/defaults',
            'native frozen missing headless config fails without setup',
            'modern setup and renderer modules present in frozen executable',
            'native frozen HUD/Web refresh defaults verified',
            'persistent Slate/storage/terminal modules present; mature recovery defaults verified']

def build(target, allow_dirty=False):
    os_name, architecture = target.split('-')
    actual_os = {'Linux':'linux','Darwin':'darwin','Windows':'windows'}[platform.system()]
    actual_arch = {'x86_64':'amd64','amd64':'amd64','aarch64':'arm64','arm64':'arm64'}[platform.machine().lower()]
    if (os_name, architecture) != (actual_os, actual_arch): raise ValueError('Native matching OS/architecture is required')
    sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    dirty = bool(subprocess.check_output(['git','status','--porcelain'], cwd=ROOT))
    if dirty and not allow_dirty: raise ValueError('Commit tracked changes before release build')
    name = f'XCstream-{VERSION}-{target}'
    out = ROOT / 'artifacts' / target; out.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, XCSTREAM_BUILD_NAME=name)
    with tempfile.TemporaryDirectory(prefix='xcstream-build-') as temporary:
        env['PYINSTALLER_CONFIG_DIR'] = str(Path(temporary) / 'cache')
        dist = Path(temporary) / 'dist'
        subprocess.run([sys.executable, '-m', 'PyInstaller', '--clean', '--noconfirm',
            '--workpath', temporary, '--distpath', str(dist), str(ROOT / 'XCstream.spec')], cwd=ROOT, env=env, check=True)
        if os_name == 'linux':
            shutil.copytree(dist / name, out, dirs_exist_ok=True)
        else:
            shutil.copy2(dist / (name + ('.exe' if os_name == 'windows' else '')), out)
    binary = out / (name + ('.exe' if os_name == 'windows' else ''))
    verified = binary_arch(binary, os_name); assert verified == architecture
    checks = smoke(binary)
    dependency = install(target, out / 'bin', binary_arch)
    # Reuse the exact application capability implementation and overlay recipe;
    # this verifier does not import/start the application or change its state.
    from xcstream.media_tools import discover_compatible_pair
    source = ast.parse((ROOT / 'xcstream_main.py').read_text(encoding='utf-8'))
    overlays = next(n for n in source.body if isinstance(n, ast.FunctionDef)
                    and n.name == '_fixed_slate_overlays')
    scope = {'VERSION': VERSION}
    exec(compile(ast.Module(body=[overlays], type_ignores=[]), '<release-overlay>', 'exec'), scope)
    pair = discover_compatible_pair(out, None, scope['_fixed_slate_overlays']())
    if tuple(Path(p).parent for p in pair) != (out / 'bin', out / 'bin'):
        raise ValueError('Package did not qualify its own adjacent media tools')
    checks += ['native bundled FFmpeg/ffprobe identity and architecture',
               'native automatic adjacent-bin discovery and application media preflight']
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    metadata = dict(version=VERSION, git_commit=sha, tracked_tree_dirty=dirty,
        target=target, verified_binary_architecture=verified, python=platform.python_version(),
        binary_filename=binary.name, binary_sha256=digest, smoke_checks=checks,
        build_run=os.environ.get('GITHUB_RUN_ID','local'), ffmpeg_included=True,
        media_dependencies=dependency, signed=False)
    metadata['bundle_mode'] = 'onedir' if os_name == 'linux' else 'onefile'
    metadata['runtime_files'] = {str(p.relative_to(out)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted((out / '_internal').rglob('*')) if p.is_file()} if os_name == 'linux' else {}
    (out / 'BUILD.json').write_text(json.dumps(metadata, indent=2)+'\n')
    shutil.copy2(ROOT / 'packaging/README.md', out / 'README.md')
    shutil.copy2(ROOT / 'packaging/RELEASE.md', out / 'RELEASE.md')
    shutil.copy2(ROOT / 'packaging/KERNEL-MEDIA-SERVER.md', out / 'KERNEL-MEDIA-SERVER.md')
    shutil.copy2(ROOT / 'packaging/LICENSE-XCSTREAM.md', out / 'LICENSE-XCSTREAM.md')
    shutil.copytree(ROOT / 'packaging/notices', out / 'notices', dirs_exist_ok=True)
    archive = out / (name + '.zip')
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as package:
        for path in [binary, out/'BUILD.json', out/'README.md', out/'RELEASE.md',
                     out/'KERNEL-MEDIA-SERVER.md', out/'LICENSE-XCSTREAM.md', *(out/'bin').rglob('*'), *(out/'notices').rglob('*'),
                     *(out / p for p in metadata['runtime_files'])]:
            if path.is_file(): package.write(path, arcname=name+'/'+str(path.relative_to(out)))
    archive_digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (out/'SHA256SUMS').write_text(f'{digest}  {binary.name}\n{archive_digest}  {archive.name}\n')
    # Fail closed on the actual native archive, including dependency metadata,
    # before it becomes eligible for private staging or public distribution.
    from release_v0910 import verify_zip
    verify_zip(archive, sha)
    print(json.dumps(metadata, indent=2)); print(f'Archive SHA256: {archive_digest}')
    return archive

if __name__ == '__main__':
    parser = argparse.ArgumentParser(); parser.add_argument('--target', required=True)
    parser.add_argument('--allow-dirty', action='store_true', help='provisional local build only; never publish')
    args = parser.parse_args(); build(args.target, args.allow_dirty)
