"""Bounded operator-configured inputs. No media engine or tuner ownership."""
import copy
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import NamedTuple
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit
from xcstream import __version__

TIMEOUT = 5
DEADLINE = 30
GUIDE_DEADLINE = 300  # a large guide takes minutes; silence still ends it after TIMEOUT
SOURCE_INTERVAL = 3600  # seconds between downloads of a lineup or guide, unless the check interval was changed
_FETCHED = {}  # cache file -> (when it was downloaded, its identity)
_FAILED = {}   # cache file -> (how often in a row, when it last did, why)
MAX_INPUT = 128 * 1024 * 1024
LARGE_GUIDE_BYTES = 128 * 1024 * 1024  # Setup advisory only; XMLTV is not size-capped.
LARGE_PLAYLIST_BYTES = 128 * 1024 * 1024  # Setup advisory only; M3U is not size-capped.
LARGE_CATALOG_BYTES = 32 * 1024 * 1024  # Setup advisory for the original JSON response.
FETCH_SLOTS = threading.BoundedSemaphore(4)
_CHECK_CONTEXT = threading.local()


class InputCheckCancelled(Exception):
    """Setup-only cancellation; never treated as a provider/cache failure."""


def check_input_cancelled():
    event = getattr(_CHECK_CONTEXT, 'cancel', None)
    if event is not None and event.is_set():
        raise InputCheckCancelled()


@contextmanager
def input_check_scope(cancel):
    previous = getattr(_CHECK_CONTEXT, 'cancel', None)
    _CHECK_CONTEXT.cancel = cancel
    try:
        check_input_cancelled()
        yield
        check_input_cancelled()
    finally:
        _CHECK_CONTEXT.cancel = previous


class CheckedInputReader:
    """Use the existing parser, checking cancellation around its bounded reads."""
    def __init__(self, stream): self.stream = stream
    def read(self, size=-1):
        check_input_cancelled()
        result = self.stream.read(size)
        check_input_cancelled()
        return result


class InputDownloadError(ValueError):
    """Credential-free failure metadata for existing input consumers."""
    def __init__(self, message, *, kind='data', status=None):
        super().__init__(message)
        self.kind, self.status = kind, status


class InputValidationError(ValueError):
    """Preserve a validation category without provider data or file locations."""
    def __init__(self, cause):
        self.kind = input_failure_kind(cause, 'validation')
        super().__init__('Invalid provider input (' + self.kind + ')')


def input_failure_kind(exc, stage):
    if isinstance(exc, (InputDownloadError, InputValidationError)): return exc.kind
    if isinstance(exc, ET.ParseError): return 'xml-parse'
    if isinstance(exc, TimeoutError): return stage + '-timeout'
    if isinstance(exc, OSError): return stage + '-io'
    if stage == 'validation':
        return {'XMLTV root must be tv':'xml-root',
                'XMLTV channel identities are invalid or duplicated':'xml-channel-identities',
                'XMLTV snapshot has no usable programmes':'xml-no-usable-programmes'}.get(str(exc), 'validation')
    return stage + '-failed'


def input_failure_detail(exc, stage, metrics, cache):
    """Fixed labels and numeric metadata only: never stringify an upstream error."""
    detail = ['cause=' + input_failure_kind(exc, stage), 'cache=' + cache]
    for key in ('status', 'encoding', 'content_type', 'bytes', 'seconds'):
        if key in metrics: detail.append(key + '=' + str(metrics[key]))
    return '; '.join(detail)


def is_url(value):
    return str(value).lower().startswith(('http://', 'https://'))


def checked_url(value):
    try:
        p = urlsplit(value)
        if (len(value) > 8192 or p.scheme not in ('http', 'https') or not p.hostname or p.username is not None
                or p.password is not None or p.fragment or '\\' in value
                or any(ord(c) <= 32 or ord(c) == 127 for c in value)):
            raise ValueError()
        p.port
        return p
    except (ValueError, TypeError):
        raise ValueError('Expected an HTTP(S) URL without userinfo, fragments or whitespace.') from None


class Response:
    def __init__(self, connection, response, stream_socket):
        self.connection, self.response = connection, response
        self.stream_socket = stream_socket
    def abort(self):
        try: self.stream_socket.shutdown(socket.SHUT_RDWR)
        except OSError: pass
        self.connection.close()
    def __enter__(self): return self.response
    def __exit__(self, *exc):
        self.response.close()
        self.connection.close()


def _connect_addresses(addresses, port, timeout, source_address=None):
    """Try only the already checked destinations, within one TCP time budget."""
    until = time.monotonic() + timeout
    last_error = OSError('No upstream address available')
    seen = set()
    for address in addresses:
        check_input_cancelled()
        ip = address[4][0]
        if ip in seen: continue
        seen.add(ip)
        remaining = until - time.monotonic()
        if remaining <= 0: raise TimeoutError() from None
        try:
            return socket.create_connection((ip, port), remaining, source_address)
        except OSError as exc:
            last_error = exc
    raise last_error


def _response_headers(conn, deadline):
    """First response uses the existing overall budget, not TCP's idle timeout.

    Interrupt this request's socket on Setup cancellation/deadline. The bounded
    helper lives only while reading headers; no request is retried or detached.
    """
    check_input_cancelled()
    remaining = deadline - time.monotonic()
    if remaining <= 0: raise TimeoutError()
    stream_socket = conn.sock
    cancel = getattr(_CHECK_CONTEXT, 'cancel', None)
    finished = threading.Event()
    expired = threading.Event()
    def interrupt():
        while not finished.wait(.05):
            overdue = time.monotonic() >= deadline
            if overdue or (cancel is not None and cancel.is_set()):
                if overdue: expired.set()
                try: stream_socket.shutdown(socket.SHUT_RDWR)
                except OSError: pass
                return
    stream_socket.settimeout(remaining)
    watcher = threading.Thread(target=interrupt, name='input-header-wait', daemon=True)
    watcher.start()
    response = None
    try:
        try:
            response = conn.getresponse()
        except (OSError, http.client.HTTPException):
            check_input_cancelled()
            if expired.is_set() or time.monotonic() >= deadline: raise TimeoutError() from None
            raise
        check_input_cancelled()
        if expired.is_set() or time.monotonic() >= deadline: raise TimeoutError()
        return response
    except BaseException:
        if response is not None: response.close()
        raise
    finally:
        finished.set(); watcher.join()
        # Body inactivity retains the original five-second socket timeout.
        try: stream_socket.settimeout(TIMEOUT)
        except OSError: pass


def open_http(url, *, method='GET', headers=None, deadline=None):
    """No environment proxies/cookies; pin DNS per connection, verify TLS.

    A configured private origin is allowed. Cross-origin redirects must resolve
    exclusively to public addresses and cannot downgrade TLS. No caller headers
    other than the explicit Range/conditional allowlist are passed by the relay.
    """
    original = checked_url(url)
    origin = (original.scheme, original.hostname, original.port)
    if deadline is None: deadline = time.monotonic() + DEADLINE
    for _ in range(6):
        check_input_cancelled()
        p = checked_url(url)
        port = p.port or (443 if p.scheme == 'https' else 80)
        addresses = socket.getaddrinfo(p.hostname, port, type=socket.SOCK_STREAM)
        check_input_cancelled()
        if (p.scheme, p.hostname, p.port) != origin:
            if original.scheme == 'https' and p.scheme != 'https':
                raise ValueError('Unsafe upstream redirect')
            if any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
                raise ValueError('Unsafe upstream redirect')
        remaining = deadline - time.monotonic()
        if remaining <= 0: raise TimeoutError()
        conn = (http.client.HTTPSConnection(p.hostname, port, timeout=TIMEOUT,
                context=ssl.create_default_context()) if p.scheme == 'https'
                else http.client.HTTPConnection(p.hostname, port, timeout=TIMEOUT))
        # HTTPSConnection still verifies the certificate against the original
        # hostname; only the socket destination is pinned to the checked IP.
        conn._create_connection = lambda addr, timeout, source_address=None: _connect_addresses(
            addresses, port, min(timeout, max(0, deadline-time.monotonic())), source_address)
        response = None
        try:
            check_input_cancelled()
            target = (p.path or '/') + ('?' + p.query if p.query else '')
            conn.request(method, target, headers={'Accept-Encoding': 'identity', **(headers or {})})
            stream_socket = conn.sock
            response = _response_headers(conn, deadline)
            check_input_cancelled()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader('Location')
                response.close(); conn.close()
                if not location: raise ValueError('Invalid upstream redirect')
                url = urljoin(url, location)
                continue
            return Response(conn, response, stream_socket)
        except BaseException:
            if response is not None: response.close()
            conn.close()
            raise
    raise ValueError('Too many upstream redirects')


def download(url, *, limit=MAX_INPUT, diagnostics=None, seconds=None):
    check_input_cancelled()
    metrics = diagnostics if diagnostics is not None else {}
    metrics.clear()
    if not FETCH_SLOTS.acquire(blocking=False): raise InputDownloadError('Input fetch capacity reached', kind='capacity')
    seconds = DEADLINE if seconds is None else seconds
    started = time.monotonic()
    data = bytearray()
    try:
        with open_http(url, headers={'User-Agent': f'XCstream/{__version__}'}, deadline=started+seconds) as response:
            encoding = response.getheader('Content-Encoding', 'identity')
            content_type = response.getheader('Content-Type', '').split(';', 1)[0].strip().lower()
            metrics.update(status=response.status,
                encoding=encoding if encoding in ('identity','gzip','deflate','br') else 'other',
                content_type=content_type if content_type in ('text/xml','application/xml','text/plain',
                    'application/json','text/html','application/octet-stream','') else 'other')
            if response.status != 200: raise InputDownloadError('Input download failed', kind='http', status=response.status)
            if encoding != 'identity':
                raise InputDownloadError('Compressed input response is unsupported', kind='encoding')
            size = response.getheader('Content-Length')
            if size and (not size.isdecimal() or (limit is not None and int(size) > limit)): raise InputDownloadError('Input exceeds download limit', kind='size-limit')
            while True:
                check_input_cancelled()
                if time.monotonic() - started > seconds: raise InputDownloadError('Input download deadline exceeded', kind='timeout')
                chunk = response.read1(65536 if limit is None else min(65536, limit + 1 - len(data)))
                check_input_cancelled()
                if not chunk: break
                data.extend(chunk)
                if limit is not None and len(data) > limit: raise InputDownloadError('Input exceeds download limit', kind='size-limit')
            if size and len(data) != int(size): raise InputDownloadError('Incomplete input download', kind='incomplete')
            return bytes(data)
    except TimeoutError:
        check_input_cancelled()
        raise InputDownloadError('Input download failed or timed out', kind='timeout') from None
    except http.client.IncompleteRead:
        check_input_cancelled()
        raise InputDownloadError('Incomplete input download', kind='incomplete') from None
    except (OSError, UnicodeError, http.client.HTTPException):
        check_input_cancelled()
        raise InputDownloadError('Input download failed or timed out', kind='transport') from None
    finally:
        metrics.update(bytes=len(data), seconds=round(time.monotonic()-started,3))
        FETCH_SLOTS.release()


def live_source(cfg):
    """Select live input independently of optional provider credentials.

    Auto preserves old configurations, preferring an explicit M3U.
    Explicit none never performs a remote live-catalog request.
    """
    selected = getattr(cfg, 'live_source', 'auto')
    if selected not in ('auto', 'none', 'm3u', 'xtream'):
        raise ValueError('Live TV source must be auto, none, m3u or xtream')
    if selected != 'auto': return selected
    if cfg.m3u_path.strip(): return 'm3u'
    return 'xtream' if getattr(cfg, 'xtream_server', '').strip() else 'none'


def has_lineup(cfg):
    return bool(cfg.standard_m3u_enabled or cfg.hdhomerun_enabled) and live_source(cfg) != 'none'


def has_guide(cfg):
    mode = getattr(cfg,'epg_source','auto')
    if mode == 'none': return False
    if mode == 'xmltv': return bool(cfg.xmltv_path)
    if mode == 'xtream': return True
    return bool(cfg.xmltv_path or mode == 'xtream' or cfg.xtream_epg_enabled)


def validate_sources(cfg):
    """Validate selections without requesting media or changing saved values."""
    selected = live_source(cfg) if cfg.standard_m3u_enabled or cfg.hdhomerun_enabled else 'none'
    if not (cfg.standard_m3u_enabled or cfg.direct_enabled or cfg.hdhomerun_enabled):
        raise ValueError('Enable at least one streaming interface.')
    if (cfg.standard_m3u_enabled or cfg.hdhomerun_enabled) and selected == 'none':
        raise ValueError('Select a source for M3U or HDHomeRun integration.')
    if selected == 'm3u' and not cfg.m3u_path:
        raise ValueError('Please enter an M3U playlist file or URL.')
    if cfg.epg_source not in ('auto', 'none', 'xmltv', 'xtream'):
        raise ValueError('Invalid TV Guide selection.')
    if cfg.epg_source == 'xmltv' and not cfg.xmltv_path:
        raise ValueError('Please enter an XMLTV guide file or URL.')
    if selected == 'xtream' or cfg.epg_source == 'xtream' or (has_guide(cfg) and not cfg.xmltv_path):
        if not cfg.xtream_server:
            raise ValueError('Please enter your Xtream Codes credentials.')
        validate_xtream(cfg)


def validate_xtream(cfg):
    server = getattr(cfg, 'xtream_server', '')
    if not server: return
    p = checked_url(server)
    if p.query: raise ValueError('Xtream server URL must not contain a query')
    for name in ('xtream_username', 'xtream_password'):
        value = getattr(cfg, name, '')
        if not value or len(value) > 256 or any(ord(c) < 32 for c in value):
            raise ValueError('Xtream username and password are required (maximum 256 characters)')


def xtream_url(cfg, endpoint, params=None):
    validate_xtream(cfg)
    return cfg.xtream_server.rstrip('/') + '/' + endpoint + '?' + urlencode(
        {'username': cfg.xtream_username, 'password': cfg.xtream_password, **(params or {})})


def media_url(cfg, kind, identity, extension):
    if kind != 'live' or not str(identity).isdecimal():
        raise ValueError('Invalid media identity')
    if not extension.isalnum() or len(extension) > 8: raise ValueError('Invalid media extension')
    return cfg.xtream_server.rstrip('/') + '/' + '/'.join(quote(str(v), safe='') for v in (
        kind, cfg.xtream_username, cfg.xtream_password, str(identity) + '.' + extension))


def xtream_api(cfg, action='', params=None, *, diagnostics=None):
    try:
        payload = download(xtream_url(cfg, 'player_api.php',
            {'action': action, **(params or {})} if action else {}), limit=None)
        if diagnostics is not None: diagnostics['catalog_bytes'] = len(payload)
        data = json.loads(payload)
    except (RecursionError, UnicodeError):
        raise ValueError('Invalid Xtream catalog') from None
    if not isinstance(data, (list, dict)): raise ValueError('Invalid Xtream catalog')
    return data


class CatalogCheck(NamedTuple):
    size: int
    advisory: str
    primary_notice: str = ''


def authenticate_xtream(cfg):
    account = xtream_api(cfg)
    check_input_cancelled()
    info = account.get('user_info') if isinstance(account, dict) else None
    if not isinstance(info, dict) or 'auth' not in info:
        raise InputDownloadError('Invalid Xtream authentication response')
    if info['auth'] not in (1, '1') or str(info.get('status', '')).strip().lower() in (
            'disabled', 'banned', 'expired'):
        raise InputDownloadError('Xtream authentication denied', kind='auth')
    allowed = str(info.get('max_connections') or '')
    return int(allowed) if allowed.isdecimal() else 0


def catalog_advisory(counts):
    duplicates, unnamed, skipped = counts
    details = []
    if duplicates: details.append(f"{duplicates} duplicate {'ID' if duplicates == 1 else 'IDs'} retained")
    if unnamed: details.append(f'{unnamed} unnamed')
    if skipped: details.append(f'{skipped} skipped')
    return 'Xtream lineup — ' + ', '.join(details) if details else ''


def live_playlist(cfg, *, diagnostics=None):
    streams = xtream_api(cfg, 'get_live_streams', diagnostics=diagnostics)
    if not isinstance(streams, list): raise InputDownloadError('Invalid Xtream catalog')
    lines = ['#EXTM3U']
    seen = {}
    duplicates = unnamed = skipped = 0
    def clean(value):
        if not isinstance(value, (str, int, float)): return ''
        return str(value or '').replace('"', "'").replace('\r', ' ').replace('\n', ' ')
    for item in streams:
        check_input_cancelled()
        sid = str(item.get('stream_id', '')).strip() if isinstance(item, dict) else ''
        if not sid.isdecimal():
            skipped += 1
            continue
        # Disambiguate only the local watch key, never the provider URL or guide ID.
        seen[sid] = occurrence = seen.get(sid, 0) + 1
        channel = f'xc-{sid}'
        if occurrence > 1:
            duplicates += 1
            channel += f'_{occurrence}'
        name = clean(item.get('name')).strip()
        if not name:
            unnamed += 1
            name = sid
        logo = item.get('stream_icon')
        if not isinstance(logo, str): logo = ''
        # Only as a whole part of the address: a short login can be in any other word.
        decoded = unquote(logo)
        parts = re.split(r'[/?&=:@]', decoded)
        if any(x in parts or (re.search(r'[/?&=:@]', x) and x in decoded)
               for x in (cfg.xtream_password, cfg.xtream_username)): logo = ''
        days = str(item.get('tv_archive_duration') or 0).partition('.')[0] if str(item.get('tv_archive') or 0) == '1' else '0'
        catchup = f' catchup="xc" catchup-days="{days}"' if days.isdecimal() and int(days) and occurrence == 1 else ''
        lines += [f'#EXTINF:-1 tvg-chno="{channel}" xcstream-num="{clean(item.get("num"))}" tvg-id="{clean(item.get("epg_channel_id"))}" '
                  f'tvg-logo="{clean(logo)}" group-title="{clean(item.get("category_id"))}"{catchup},{name}',
                  media_url(cfg, 'live', sid, 'ts')]
    if diagnostics is not None:
        diagnostics['catalog_counts'] = (duplicates, unnamed, skipped)
    if not seen: raise InputDownloadError('No usable streams', kind='empty')
    return ('\n'.join(lines) + '\n').encode(errors='replace')


def _input_identity(path):
    """File identity for one validation cycle only. Unavailable means reparse."""
    try:
        info = path.stat()
    except OSError:
        return None
    if not info.st_ino:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass(frozen=True)
class ValidatedInput:
    """A parsed lineup or prepared guide, valid only for this acquisition."""
    path: Path
    identity: tuple
    value: object = field(repr=False)

    def current(self):
        return self.value if self.identity == _input_identity(self.path) else None


def resolve_input(cfg, kind, directory, validate, warn=lambda message: None, *, verification=False, diagnostics=None,
                  reuse_validated=False, wait=False):
    """Validate before atomically replacing a private source cache. Never save
    effective cache paths into the user's configuration. Revalidate LKG on reuse.
    With reuse_validated, a remote input may return a ValidatedInput instead of a
    path. Call current() at consumption time, after any file-settling wait.
    With wait, what was downloaded stays in use and a failed download is not tried again.
    """
    check_input_cancelled()
    value = cfg.m3u_path if kind == 'm3u' else cfg.xmltv_path
    if kind == 'm3u':
        if not (cfg.standard_m3u_enabled or cfg.hdhomerun_enabled): return None
        selected = live_source(cfg)
        if selected == 'none': return None
        if selected == 'm3u' and not value:
            raise ValueError('Selected M3U Live TV source has no file or URL')
        if selected == 'xtream' and not cfg.xtream_server:
            raise ValueError('Selected Xtream Live TV source has no server')
        xtream = selected == 'xtream'
    else:
        mode = getattr(cfg,'epg_source','auto')
        if mode == 'none': return None
        xtream = mode == 'xtream' or bool(mode == 'auto' and cfg.xtream_server and cfg.xtream_epg_enabled and not value)
    if not xtream and not is_url(value): return Path(value).expanduser() if value else None
    identity = (json.dumps((cfg.xtream_server, cfg.xtream_username, cfg.xtream_password)) if xtream else value)
    destination = Path(directory) / 'inputs' / (hashlib.sha256(identity.encode()).hexdigest() + '.' + kind)
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    reuse = reuse_validated and not verification

    def validate_input(path):
        before = _input_identity(path) if reuse else None
        result = validate(path)
        if not before or not result:
            return None
        if before != _input_identity(path):
            raise ValueError(f'{kind.upper()} changed during validation')
        return ValidatedInput(path, before, result)

    if reuse:
        # Without this the provider is asked to sign in and for all of its lists every two minutes, 720
        # times a day, and a guide of 200 MB is downloaded as often. After a failure it is asked again then.
        every = SOURCE_INTERVAL if getattr(cfg, 'epg_poll_interval', 120) == 120 else 0
        when, known = _FETCHED.get(destination, (0, None))
        if known and known == _input_identity(destination) and (wait or time.monotonic() - when < every):
            return destination
        # One that refuses is not asked 720 times a day either. A provider that is only away is back sooner.
        failures, last, denied = _FAILED.get(destination, (0, 0, None))
        held = denied if failures and (wait or every and time.monotonic() - last < min(1800 if input_failure_kind(denied, '') == 'auth' else 600, 50 * 2 ** failures)) else None
    temporary = None
    metrics = {}
    stage = 'download'
    try:
        if reuse and held is not None: raise copy.copy(held)
        if kind == 'xml':
            data = download(xtream_url(cfg, 'xmltv.php') if xtream else value, limit=None, diagnostics=metrics, seconds=GUIDE_DEADLINE)
        elif xtream:
            if diagnostics is not None: diagnostics.clear()
            allowed = authenticate_xtream(cfg)
            if diagnostics is not None: diagnostics.update(authenticated=True, connections=allowed)
            data = live_playlist(cfg, diagnostics=diagnostics)
        else:
            data = download(value, limit=None)
        stage = 'cache-write'
        check_input_cancelled()
        fd, name = tempfile.mkstemp(dir=destination.parent, suffix='.tmp')
        temporary = Path(name)
        with os.fdopen(fd, 'wb') as handle: handle.write(data)
        check_input_cancelled()
        stage = 'validation'
        parsed = validate_input(temporary)
        check_input_cancelled()
        stage = 'cache-publish'
        previous = _input_identity(destination) if parsed else None
        if not destination.exists() or destination.read_bytes() != data:
            check_input_cancelled()
            if parsed and parsed.current() is None:
                # Never replace the last good cache with a changed staging file.
                raise ValueError(f'{kind.upper()} changed before cache publication')
            os.replace(temporary, destination)
            if parsed:
                # Rename can update ctime. Require the same file, size and mtime,
                # then guard the full identity through the caller's settle wait.
                published = _input_identity(destination)
                if published and published[:4] == parsed.identity[:4]:
                    parsed = ValidatedInput(destination, published, parsed.value)
                else:
                    parsed = None
        elif parsed:
            # The existing cache was byte-identical; guard both sides of that comparison.
            if previous and previous == _input_identity(destination) and parsed.current() is not None:
                parsed = ValidatedInput(destination, previous, parsed.value)
            else:
                parsed = None
        check_input_cancelled()
        if reuse:
            _FETCHED[destination] = (time.monotonic(), _input_identity(destination))
            _FAILED.pop(destination, None)
        return parsed or destination
    except (ValueError, OSError, TypeError, KeyError, ET.ParseError) as exc:
        check_input_cancelled()
        if reuse and held is None: _FAILED[destination] = (min(failures + 1, 9), time.monotonic(), copy.copy(exc))  # without its traceback, which holds the download
        if kind == 'm3u' and xtream and diagnostics is not None:
            if getattr(exc, 'kind', '') == 'empty':
                skipped = diagnostics.get('catalog_counts', (0, 0, 0))[2]
                reason = 'No usable streams' + (f' ({skipped} skipped)' if skipped else '')
            elif diagnostics.get('authenticated'):
                reason = 'Lineup unavailable'
            elif getattr(exc, 'kind', '') == 'auth' or getattr(exc, 'status', None) in (401, 403):
                reason = 'Authentication denied'
            else:
                reason = 'Provider unavailable'
            diagnostics['catalog_error'] = reason
        if verification:
            # Disposable Setup verification needs the original failure category,
            # not the runtime's last-known-good fallback result.
            raise
        if destination.exists():
            try:
                # Never carry a rejected or unpublished candidate into fallback.
                parsed = None
                parsed = validate_input(destination)
            except (ValueError, OSError, TypeError, KeyError, ET.ParseError) as cache_error:
                if kind != 'xml': raise
                detail = input_failure_detail(exc, stage, metrics, 'invalid')
                raise ValueError('XML remote input unavailable or invalid; no validated cached input [' + detail
                                 + '; cached_cause=' + input_failure_kind(cache_error, 'validation') + ']') from None
            suffix = ' [' + input_failure_detail(exc, stage, metrics, 'last-known-good') + ']' if kind == 'xml' else ''
            warn(f'{kind.upper()} remote refresh failed — preserving last-known-good input' + suffix)
            return parsed or destination
        suffix = ' [' + input_failure_detail(exc, stage, metrics, 'missing') + ']' if kind == 'xml' else ''
        raise ValueError(f'{kind.upper()} remote input unavailable or invalid; no validated cached input' + suffix) from None
    finally:
        if temporary is not None: temporary.unlink(missing_ok=True)
