"""Packaging-only adversarial checks, independent of application runtime."""
import hashlib
import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
import zipfile

import release_v0910 as release


class PackageVerificationTests(unittest.TestCase):
    def package(self, root, *, source=False, wrong_commit=False, corrupt=False, missing_tool=False,
                runtime_source=False, corrupt_runtime=False, stale_docs=False, wrong_license=False,
                setup_metadata=False, extra_metadata=False, wrong_metadata=False, missing_metadata=False,
                windows_license=False):
        target = 'linux-amd64'
        name = f'XCstream-{release.VERSION}-{target}'
        header = bytearray(64)
        header[:6] = b'\x7fELF\x02\x01'
        struct.pack_into('<H', header, 18, 62)
        binary = bytes(header)
        digest = hashlib.sha256(binary).hexdigest()
        library = io.BytesIO()
        with zipfile.ZipFile(library, 'w') as z:
            z.writestr('xcstream/setup.py' if runtime_source else 'encodings/__init__.pyc', b'frozen')
        runtime = {'_internal/base_library.zip': library.getvalue(), '_internal/libpython3.14.so.1.0': binary}
        if setup_metadata or extra_metadata or wrong_metadata or missing_metadata:
            runtime.update({p:b'third-party package metadata' for p in release.SETUP_METADATA})
            runtime[release.SETUP_METADATA_ROOT+'METADATA'] = (
                b'Name: prompt_toolkit\nVersion: 3.0.52\n' if not wrong_metadata else b'Name: xcstream\nVersion: private\n')
            if extra_metadata: runtime[release.SETUP_METADATA_ROOT+'private.py'] = b'proprietary source'
            if missing_metadata: del runtime[release.SETUP_METADATA_ROOT+'licenses/LICENSE']
        pin = json.loads((release.ROOT/'packaging/media-dependencies.json').read_text())
        record = dict(target=target, version=release.VERSION, git_commit=('b' if wrong_commit else 'a')*40,
            tracked_tree_dirty=False, ffmpeg_included=True, binary_filename=name,
            verified_binary_architecture='amd64', binary_sha256=digest,
            bundle_mode='onedir', runtime_files={p:hashlib.sha256(data).hexdigest() for p,data in runtime.items()},
            media_dependencies=dict(release=pin['release'], archive_sha256=pin['targets'][target][1],
                tools={tool:dict(filename='bin/'+tool, sha256=digest, architecture='amd64')
                       for tool in ('ffmpeg','ffprobe')}))
        entries = {name: binary+(b'corrupt' if corrupt else b''), 'bin/ffmpeg':binary,
                   'bin/ffprobe':binary, 'BUILD.json':json.dumps(record).encode()}
        entries.update({p: f'XCstream v{release.VERSION}'.encode() for p in release.DOCS | release.NOTICES})
        entries['LICENSE-XCSTREAM.md'] = (release.ROOT/'packaging/LICENSE-XCSTREAM.md').read_bytes()
        if stale_docs: entries['README.md'] = b'XCstream v0.9.10-beta'
        if wrong_license: entries['LICENSE-XCSTREAM.md'] = b'Incorrect license'
        if windows_license:
            entries['LICENSE-XCSTREAM.md'] = entries['LICENSE-XCSTREAM.md'].replace(b'\r\n',b'\n').replace(b'\n',b'\r\n')
        entries.update(runtime)
        if corrupt_runtime: entries['_internal/libpython3.14.so.1.0'] += b'corrupt'
        if source: entries['xcstream/setup.py'] = b'proprietary source'
        if missing_tool: del entries['bin/ffprobe']
        archive = root/(name+'.zip')
        with zipfile.ZipFile(archive,'w') as z:
            for path, data in entries.items(): z.writestr(name+'/'+path,data)
        return archive

    def test_valid_binary_only_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(release.verify_zip(self.package(Path(tmp)),'a'*40)['target'],'linux-amd64')

    def test_rejects_application_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                release.verify_zip(self.package(Path(tmp),source=True),'a'*40)

    def test_rejects_wrong_commit_or_changed_bytes_or_missing_tool(self):
        for flag in ('wrong_commit','corrupt','missing_tool','stale_docs','wrong_license'):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(ValueError):
                    release.verify_zip(self.package(Path(tmp),**{flag:True}),'a'*40)

    def test_complete_six_target_pins(self):
        pins=json.loads((release.ROOT/'packaging/media-dependencies.json').read_text())
        self.assertEqual(len(pins['targets']),6)
        for filename, checksum in pins['targets'].values():
            self.assertIn('7.1.3-4_portable_',filename)
            self.assertEqual(len(checksum),64)
            int(checksum,16)

    def test_rejects_runtime_source_and_changed_runtime(self):
        for flag in ('runtime_source', 'corrupt_runtime'):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(ValueError):
                    release.verify_zip(self.package(Path(tmp), **{flag:True}), 'a'*40)

    def test_exact_setup_metadata_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            release.verify_zip(self.package(Path(tmp),setup_metadata=True),'a'*40)

    def test_license_utf8_text_is_identical_across_platform_line_endings(self):
        with tempfile.TemporaryDirectory() as tmp:
            release.verify_zip(self.package(Path(tmp),windows_license=True),'a'*40)

    def test_unexpected_or_wrong_setup_metadata_is_rejected(self):
        for flag in ('extra_metadata','wrong_metadata','missing_metadata'):
            with self.subTest(flag=flag),tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(ValueError):
                    release.verify_zip(self.package(Path(tmp),**{flag:True}),'a'*40)


if __name__ == '__main__':
    unittest.main(verbosity=2)
