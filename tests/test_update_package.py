"""Disposable signed-digest archive fixtures; no application or media launched."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import stat
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

from xcstream.update_catalog import select_release, TARGETS
from xcstream.update_package import stage_package
from xcstream.update_trust import VerifiedRelease
from test_update_catalog import release


def header(target):
    system,arch=target.split('-');data=bytearray(80)
    if system=='linux':
        data[:6]=b'\x7fELF\x02\x01';struct.pack_into('<H',data,18,62 if arch=='amd64' else 183)
    elif system=='windows':
        data[:2]=b'MZ';struct.pack_into('<I',data,60,64);data[64:68]=b'PE\0\0'
        struct.pack_into('<H',data,68,0x8664 if arch=='amd64' else 0xaa64)
    else:
        data[:4]=b'\xcf\xfa\xed\xfe';struct.pack_into('<I',data,4,0x1000007 if arch=='amd64' else 0x100000c)
    return bytes(data)


class PackageTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.base=Path(temp.name);self.stages=self.base/'stages'

    def archive(self,target='darwin-arm64',change=None):
        advertised=select_release([release(target=target)],'0.9.11-beta',target)
        root=advertised.package_name[:-4];suffix='.exe' if target.startswith('windows-') else ''
        exe=root+suffix;files={exe:header(target)};tools={}
        for tool in ('ffmpeg','ffprobe'):
            name='bin/'+tool+suffix;files[name]=header(target)
            tools[tool]=dict(filename=name,sha256=hashlib.sha256(files[name]).hexdigest())
        runtime={}
        if target.startswith('linux-'):
            files['_internal/base_library.zip']=b'opaque frozen library fixture'
            runtime={k:hashlib.sha256(v).hexdigest() for k,v in files.items() if k.startswith('_internal/')}
        record=dict(version='0.9.12-beta',target=target,binary_filename=exe,
            binary_sha256=hashlib.sha256(files[exe]).hexdigest(),tracked_tree_dirty=False,
            verified_binary_architecture=target.split('-')[1],runtime_files=runtime,
            bundle_mode='onedir' if target.startswith('linux-') else 'onefile',
            media_dependencies={'tools':tools})
        files={root+'/'+k:v for k,v in files.items()}
        if change:change(record,files,root)
        files[root+'/BUILD.json']=json.dumps(record).encode()
        path=self.base/'package.zip'
        with zipfile.ZipFile(path,'w') as archive:
            for name,value in files.items():
                # Preserve the exact hostile ZIP name on Windows too: the
                # normal ZipInfo constructor rewrites backslashes before the
                # fixture reaches the reader under test.
                info=zipfile.ZipInfo()
                info.filename=info.orig_filename=name
                archive.writestr(info,value)
        data=path.read_bytes();advertised=replace(advertised,size=len(data))
        return path,VerifiedRelease(advertised,(),hashlib.sha256(data).hexdigest())

    def reject(self,change):
        archive,verified=self.archive(change=change)
        with self.assertRaises((ValueError,OSError,KeyError)):stage_package(archive,verified,self.stages)
        self.assertEqual(list(self.stages.iterdir()),[])

    def test_six_native_layouts_and_architecture_headers(self):
        for target in TARGETS:
            with self.subTest(target=target):
                archive,verified=self.archive(target)
                stage=stage_package(archive,verified,self.stages)
                self.assertEqual(json.loads((stage/'BUILD.json').read_bytes())['target'],target)
                self.assertTrue((stage/'bin'/('ffmpeg.exe' if target.startswith('windows') else 'ffmpeg')).is_file())

    def test_hash_and_length_required_before_extraction(self):
        archive,verified=self.archive()
        for changed in (replace(verified,sha256=''),replace(verified,sha256='0'*64),
                        replace(verified,advertised=replace(verified.advertised,size=1))):
            with self.assertRaises(ValueError):stage_package(archive,changed,self.stages)
        self.assertFalse(self.stages.exists())

    def test_unsafe_members_and_user_data_rejected(self):
        for bad in ('../escape','/absolute','dir/../../escape','bin\\escape','bin:escape',
                    'XCstream.json','XCstream.log','hdhomerun-identities.json',
                    'CON','bin/NUL.txt','bin/name.','bin/name ','bin/name\x00hidden'):
            with self.subTest(bad=bad):self.reject(lambda r,f,root:f.update({root+'/'+bad:b'no'}))

    def test_symlinks_and_duplicate_names_rejected(self):
        for kind in ('link','duplicate'):
            archive,verified=self.archive()
            with zipfile.ZipFile(archive,'a') as package:
                info=zipfile.ZipInfo(verified.advertised.package_name[:-4]+'/escape')
                if kind=='link':info.external_attr=(stat.S_IFLNK|0o777)<<16
                package.writestr(info,'../../outside')
                if kind=='duplicate':package.writestr(info.filename.upper(),'second')
            data=archive.read_bytes();verified=replace(verified,sha256=hashlib.sha256(data).hexdigest(),
                                                      advertised=replace(verified.advertised,size=len(data)))
            with self.assertRaises(ValueError):stage_package(archive,verified,self.stages)
            self.assertEqual(list(self.stages.iterdir()),[])

    def test_wrong_version_platform_and_bundle_mode_rejected(self):
        for key,value in (('version','0.9.10-beta'),('target','windows-arm64'),('bundle_mode','onedir'),
                          ('tracked_tree_dirty',True),('verified_binary_architecture','amd64')):
            with self.subTest(key=key):self.reject(lambda r,f,root:r.update({key:value}))

    def test_incorrect_binary_and_media_digest_rejected(self):
        self.reject(lambda r,f,root:f.update({root+'/'+r['binary_filename']:header('darwin-amd64')}))
        self.reject(lambda r,f,root:r['media_dependencies']['tools']['ffmpeg'].update(sha256='0'*64))

    def test_cancel_and_write_failure_remove_partial_stage(self):
        archive,verified=self.archive();cancel=threading.Event();cancel.set()
        with self.assertRaises(InterruptedError):stage_package(archive,verified,self.stages,cancel=cancel)
        self.assertEqual(list(self.stages.iterdir()),[])
        with patch('xcstream.update_package.os.fsync',side_effect=OSError(28,'No space left')):
            with self.assertRaises(OSError):stage_package(archive,verified,self.stages)
        self.assertEqual(list(self.stages.iterdir()),[])

    def test_existing_data_untouched(self):
        saved=self.base/'XCstream.json';saved.write_bytes(b'owner configuration fixture')
        archive,verified=self.archive();stage_package(archive,verified,self.stages)
        self.assertEqual(saved.read_bytes(),b'owner configuration fixture')


if __name__=='__main__':unittest.main()
