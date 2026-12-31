"""Read-only update discovery. No executable download, install or restart.

One daemon owns requests and TUF cache access. A slow DNS resolver cannot block
startup, dashboard requests or shutdown, nor create overlapping check threads.
"""
import hashlib
import json
from pathlib import Path
import threading
import time
from urllib.parse import urlsplit

from xcstream.update_catalog import select_release
from xcstream.update_root import ROOT_BYTES, ROOT_SHA256
from xcstream.update_trust import verified_release

API_URL = 'https://api.github.com/repos/Xboxilla/XCstream/releases?per_page=100'
METADATA_URL = 'https://raw.githubusercontent.com/Xboxilla/XCstream/main/updates/'
REFRESH_SECONDS = 24 * 60 * 60


def discover(installed, target, cache, stop):
    # Keep signing dependencies out of ordinary imports and existing tests.
    import urllib3
    import certifi
    from tuf.api.exceptions import DownloadHTTPError
    from tuf.ngclient import Updater
    from tuf.ngclient.config import UpdaterConfig
    from tuf.ngclient.fetcher import FetcherInterface

    if hashlib.sha256(ROOT_BYTES).hexdigest() != ROOT_SHA256:
        raise ValueError('Invalid embedded update trust root')
    deadline = time.monotonic() + 15
    pool = urllib3.PoolManager(cert_reqs='CERT_REQUIRED', ca_certs=certifi.where())

    def chunks(url):
        parts = urlsplit(url)
        if url != API_URL and not (
            parts.scheme == 'https' and parts.netloc == 'raw.githubusercontent.com'
            and parts.path.startswith('/Xboxilla/XCstream/main/updates/')
            and not parts.query and not parts.fragment and '/..' not in parts.path):
            raise ValueError('Unexpected update metadata destination')
        if stop.is_set() or time.monotonic() >= deadline: raise TimeoutError('Update check stopped')
        response = pool.request('GET', url, preload_content=False, redirect=False, retries=False,
            timeout=urllib3.Timeout(connect=3, read=3, total=6),
            headers={'User-Agent': 'XCstream-update-check', 'Accept-Encoding': 'identity',
                     'Accept': 'application/vnd.github+json' if url == API_URL else 'application/json'})
        try:
            if response.status != 200: raise DownloadHTTPError('Update metadata unavailable', response.status)
            if response.headers.get('Content-Encoding', 'identity').lower() != 'identity':
                raise ValueError('Unexpected update response encoding')
            while True:
                if stop.is_set() or time.monotonic() >= deadline: raise TimeoutError('Update check stopped')
                chunk = response.read(65536, decode_content=False)
                if not chunk: break
                yield chunk
        finally:
            response.close(); response.release_conn()

    class Fetcher(FetcherInterface):
        def _fetch(self, url): return chunks(url)

    try:
        data = bytearray()
        for chunk in chunks(API_URL):
            data.extend(chunk)
            if len(data) > 2*1024*1024: raise ValueError('Update announcement exceeds bound')
        advertised = select_release(json.loads(data), installed, target)
        if advertised is None: return None
        cache = Path(cache)
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        if cache.is_symlink(): raise ValueError('Unsafe update metadata directory')
        updater = Updater(str(cache), METADATA_URL, bootstrap=ROOT_BYTES, fetcher=Fetcher(),
            config=UpdaterConfig(max_root_rotations=16,max_delegations=0,
                                 targets_max_length=2*1024*1024,prefix_targets_with_hash=False))
        return verified_release(updater, advertised)
    finally:
        pool.clear()


class UpdateService:
    def __init__(self, installed, target, cache, *, checker=discover, interval=REFRESH_SECONDS, stop=None):
        self.installed, self.target, self.cache = installed, target, cache
        self.checker, self.interval = checker, interval
        self._stop = stop if stop is not None else threading.Event()
        self._checked = threading.Event()
        self._lock = threading.Lock()
        self._check_lock = threading.Lock()
        self._thread = None
        self._release = None

    def start(self):
        with self._lock:
            if self._thread is not None or self._stop.is_set() or not self.target: return
            self._thread = threading.Thread(target=self._run, name='xcstream-update-discovery', daemon=True)
            self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            try:
                with self._check_lock:
                    result = self.checker(self.installed, self.target, self.cache, self._stop)
            except Exception: result = None  # Never leak transport details or interrupt streaming.
            with self._lock:
                self._release = None if self._stop.is_set() else result
            self._checked.set()
            if self._stop.wait(self.interval): return

    def initial_result(self, timeout=2.0):
        self.start()
        self._checked.wait(max(0.0, min(float(timeout), 2.0)))
        with self._lock: return self._release

    def notification(self):
        with self._lock: release = self._release
        if release is None: return None
        return {'version':release.advertised.tag, 'url':release.advertised.page_url}

    def refresh_selected(self, selected):
        """Reauthorize immediately before installation without overlapping refreshes."""
        if not self._check_lock.acquire(blocking=False):
            raise RuntimeError('Another update check is in progress')
        try:
            if self._stop.is_set():raise InterruptedError('Update check stopped')
            fresh=self.checker(self.installed,self.target,self.cache,self._stop)
            if (fresh is None or fresh.advertised!=selected.advertised or fresh.sha256!=selected.sha256):
                raise ValueError('The selected update is no longer available')
            return fresh
        finally:self._check_lock.release()

    def close(self):
        self._stop.set()
        with self._lock: self._release = None
