"""Explicitly requested, authenticated native-package download.

Announcements never authorize this operation: callers pass a freshly verified
TUF target. Redirects are limited to GitHub's release asset service. Failures
remove only this operation's newly created temporary archive.
"""
import hashlib
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import urljoin,urlsplit

from xcstream.update_catalog import REPOSITORY
from xcstream.update_trust import VerifiedRelease


def download_package(release, directory, *, cancel, pool=None, clock=time.monotonic):
    import urllib3
    import certifi
    if not isinstance(release,VerifiedRelease) or len(release.sha256)!=64:
        raise ValueError('Authenticated release required')
    ad=release.advertised
    expected=f'{REPOSITORY}/releases/download/{ad.tag}/{ad.package_name}'
    if ad.package_url!=expected or not 0<ad.size<=2*1024**3:
        raise ValueError('Invalid authenticated release package')
    directory=Path(directory);directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    if directory.is_symlink():raise ValueError('Unsafe update download directory')
    owned_pool=pool is None
    if owned_pool:pool=urllib3.PoolManager(cert_reqs='CERT_REQUIRED',ca_certs=certifi.where())
    descriptor,path=tempfile.mkstemp(prefix='download-',suffix='.zip',dir=directory)
    path=Path(path);complete=False;deadline=clock()+300
    try:
        with os.fdopen(descriptor,'wb') as output:
            url=expected
            for attempt in range(4):
                if cancel.is_set():raise InterruptedError('Update download cancelled')
                if clock()>=deadline:raise TimeoutError('Update download timed out')
                response=pool.request('GET',url,preload_content=False,redirect=False,retries=False,
                    timeout=urllib3.Timeout(connect=5,read=5,total=10),
                    headers={'User-Agent':'XCstream-update-download','Accept-Encoding':'identity'})
                try:
                    if response.status in (301,302,303,307,308):
                        next_url=urljoin(url,response.headers.get('Location',''))
                        parts=urlsplit(next_url)
                        if (parts.scheme!='https' or parts.netloc!='release-assets.githubusercontent.com'
                                or parts.fragment or not parts.path.startswith('/github-production-release-asset/')):
                            raise ValueError('Unexpected update redirect')
                        url=next_url;continue
                    if response.status!=200:raise ValueError('Update package unavailable')
                    if response.headers.get('Content-Encoding','identity').lower()!='identity':
                        raise ValueError('Unexpected update response encoding')
                    length=response.headers.get('Content-Length')
                    if length is not None and int(length)!=ad.size:
                        raise ValueError('Update package length mismatch')
                    received=0;digest=hashlib.sha256()
                    while True:
                        if cancel.is_set():raise InterruptedError('Update download cancelled')
                        if clock()>=deadline:raise TimeoutError('Update download timed out')
                        chunk=response.read(65536,decode_content=False)
                        if not chunk:break
                        received+=len(chunk)
                        if received>ad.size:raise ValueError('Update package exceeds authenticated length')
                        digest.update(chunk);output.write(chunk)
                    if received!=ad.size or digest.hexdigest()!=release.sha256:
                        raise ValueError('Update package integrity mismatch')
                    output.flush();os.fsync(output.fileno());complete=True
                    return path
                finally:response.close();response.release_conn()
            raise ValueError('Too many update redirects')
    finally:
        if not complete:path.unlink(missing_ok=True)
        if owned_pool:pool.clear()
