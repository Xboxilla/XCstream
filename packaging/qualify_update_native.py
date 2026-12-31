"""Native frozen handoff/rollback in a disposable installation, no media engine.

Real TUF signatures/expiry are tested separately with disposable keys. This
test supplies the already verified build archive directly to the coordinator;
it never uses production signing keys, a provider, personal files or recordings.
"""
import argparse
import hashlib
from pathlib import Path
import shutil
import sys
import tempfile
import threading
from types import SimpleNamespace
import zipfile
import json

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from xcstream.update_catalog import AdvertisedRelease,REPOSITORY
from xcstream.update_trust import VerifiedRelease
from xcstream.update_startup import install_selected
from xcstream.update_install import Installation
from xcstream.update_handoff import ChildHandoff
from xcstream.update_bootstrap import selected_executable


def qualify(archive):
    archive=Path(archive).resolve()
    with zipfile.ZipFile(archive) as package:
        build=json.loads(package.read(archive.stem+'/BUILD.json'))
    tag='v'+build['version'];target=build['target']
    with archive.open('rb') as stream:digest=hashlib.file_digest(stream,'sha256').hexdigest()
    release=VerifiedRelease(AdvertisedRelease(tag,target,REPOSITORY+'/releases/tag/'+tag,
        archive.name,REPOSITORY+'/releases/download/'+tag+'/'+archive.name,archive.stat().st_size),
        ('Native fixture',),digest)
    # The version comparison is a fixture, not an assertion that v0.9.11
    # shipped an updater. Customers install the first updater version manually.
    service=SimpleNamespace(installed='0.9.11-beta',refresh_selected=lambda selected:release)
    with tempfile.TemporaryDirectory(prefix='xcstream-native-update-') as directory:
        root=Path(directory);store=Installation(root)
        for name in ('XCstream.json','XCstream.log','guide-data','slate-cache'):
            (root/name).write_bytes(b'preserved owner-data fixture')
        ownership=[True]
        def relinquish():
            assert ownership[0];ownership[0]=False
        def regain():ownership[0]=True;return True
        def local_download(_release,destination,**kwargs):
            destination.mkdir(parents=True,exist_ok=True)
            result=destination/'fixture.zip';shutil.copyfile(archive,result);return result
        def handoff(executable,token,fail=False):
            arguments=['--headless','--config',str(root/'missing.json')] if fail else ['--update-self-check']
            return ChildHandoff([str(executable),*arguments],store.root,token,relinquish,regain,timeout=60)
        first=install_selected(service,release,store,instance_owned=True,cancel=threading.Event(),
                               download=local_download,launch_and_check=handoff)
        assert first.wait()==0
        installed=store.active();assert installed is not None
        assert selected_executable(root/'stable-launcher')==store.executable(installed).resolve()
        assert list((store.root/'downloads').iterdir())==[]
        assert list(store.root.glob('handoff-*'))==[]
        # Exercise first-update rollback separately, without inventing a newer
        # signed version or changing the package under test.
        failure=Installation(root/'failure');failure.directory.mkdir()
        ownership[0]=True
        def failed_handoff(executable,token):
            return ChildHandoff([str(executable),'--headless','--config',str(root/'missing.json')],
                                failure.root,token,relinquish,regain,timeout=60)
        try:
            install_selected(service,release,failure,instance_owned=True,cancel=threading.Event(),
                             download=local_download,launch_and_check=failed_handoff)
        except RuntimeError:pass
        else:raise AssertionError('Failed startup was accepted')
        assert ownership[0] and failure.active() is None
        assert not (failure.root/'pending.json').exists()
        assert list(failure.root.glob('handoff-*'))==[]
        def timeout_handoff(executable,token):
            return ChildHandoff([str(executable),'--update-self-check'],failure.root,token,
                                relinquish,regain,timeout=.001)
        try:
            install_selected(service,release,failure,instance_owned=True,cancel=threading.Event(),
                             download=local_download,launch_and_check=timeout_handoff)
        except (RuntimeError,TimeoutError):pass
        else:raise AssertionError('Native timeout was not enforced')
        assert ownership[0] and failure.active() is None
        assert list(failure.root.glob('handoff-*'))==[]
        for name in ('XCstream.json','XCstream.log','guide-data','slate-cache'):
            assert (root/name).read_bytes()==b'preserved owner-data fixture'
    print('PASS: native frozen trust/TLS startup handshake, commit, failure rollback, ownership and data preservation')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--archive',type=Path,required=True)
    qualify(parser.parse_args().archive)
