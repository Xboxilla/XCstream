"""Dispatcharr 0.35 live-proxy integration. No Redis or provider credentials.

Only the existing reader at the tail of a secured Slate can request rotation.
A replacement curl lends its output socket to that reader; it never owns a
second tuner, file cursor, recovery worker or provider selection decision.
"""
import http.client
import json
import select
import socket
import threading
import time
from uuid import UUID

from .failover import check_endpoint
from .input_sources import checked_url, check_input_cancelled, _response_headers


class DispatchAPI:
    def __init__(self, url, token):
        check_endpoint(url, token)
        self.endpoint = checked_url(url)
        self.token = token

    def request(self, path, *, switch=False):
        # Never forward authorization across redirects or through environment proxies.
        p = self.endpoint
        cls = http.client.HTTPSConnection if p.scheme == 'https' else http.client.HTTPConnection
        conn = cls(p.hostname, p.port, timeout=4)
        deadline = time.monotonic() + 4
        try:
            check_input_cancelled()
            conn.request('POST' if switch else 'GET', p.path.rstrip('/') + path,
                         headers={'Authorization': 'ApiKey ' + self.token})
            sock = conn.sock
            with _response_headers(conn, deadline) as response:
                if switch and response.status == 404:
                    return None
                if response.status != 200:
                    raise ValueError()
                body = bytearray()
                while len(body) <= 1048576:
                    check_input_cancelled()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError()
                    if sock.fileno() != -1:
                        sock.settimeout(remaining)
                    chunk = response.read1(65536)
                    if not chunk:
                        break
                    body.extend(chunk)
                if len(body) > 1048576 or response.length:
                    raise ValueError()
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise ValueError()
                check_input_cancelled()
                return data
        except (ValueError, OSError, http.client.HTTPException, RecursionError):
            check_input_cancelled()
            raise ValueError('Dispatcharr unavailable. Check URL and API token.') from None
        finally:
            conn.close()

    def verify(self):
        if not isinstance(self.request('/proxy/ts/status').get('channels'), list):
            raise ValueError('Dispatcharr status unavailable.')

    def channel(self, number):
        item = self.request(f'/api/channels/channels/{number}/')
        if item.get('id') != int(number):
            raise ValueError()
        return str(UUID(str(item.get('uuid'))))

    def status(self, uuid):
        return self.request('/proxy/ts/status/' + uuid)

    def rotate(self, uuid):
        return self.request('/proxy/ts/next_stream/' + uuid, switch=True)


class DispatchRegistry:
    def __init__(self, api):
        self.api = api
        self.lock = threading.Lock()
        self.links = {}

    def register(self, number, handler, source):
        if not (number.isascii() and number.isdecimal() and 0 < len(number) <= 10 and number[0] != '0'):
            raise ValueError()
        peer = handler.client_address[0]
        if peer not in {a[4][0] for a in socket.getaddrinfo(self.api.endpoint.hostname, None)}:
            raise ValueError()
        with self.lock:
            link = self.links.get(number)
            if link is not None:
                return link, False
            link = DispatchLink(self.api, number, peer, handler, source)
            self.links[number] = link
            return link, True

    def close(self, link):
        with self.lock:
            if self.links.get(link.number) is link:
                self.links.pop(link.number)
        link.close()


class DispatchLink:
    def __init__(self, api, number, peer, handler, source):
        self.api, self.number, self.peer = api, number, peer
        self.handler, self.source = handler, source
        self.cv = threading.Condition()
        self.rotating = False
        self.closed = False
        self.expected = None
        self.identity = None
        self.ready = None
        self.done = None
        self.deadline = 0
        self.delivered = None
        self.original = self.output = handler.wfile
        self.sent = 0

    def bind(self, state, tuner, session, warn):
        self.state, self.tuner, self.session, self.warn = state, tuner, session, warn

    def write(self, chunk):
        # The unmodified ring reader supplies 64 KiB blocks. A short read
        # reaches the current tail. Only switch after sending whole TS packets.
        self.output.write(chunk)
        self.sent += len(chunk)
        if (self.ready is not None and self.done != self.ready
                and len(chunk) < 65536 and self.sent % 188 == 0):
            self.delivered = (self.session, self.tuner.writer_gen)
            self.at_tail(self.tuner, self.session, self.warn)

    def hold_slate(self, generation):
        """Nonblocking Watchdog gate, called with tuner ownership checked."""
        with self.cv:
            if self.done == generation:
                return False
            if self.ready != generation:
                self.ready = generation
                self.deadline = time.monotonic() + 5
            if not self.rotating and time.monotonic() >= self.deadline:
                # A slow reader must not be cut off before programme data drains.
                self.done = generation
                return False
            return True

    def attach(self, handler, source):
        with self.cv:
            if self.peer != handler.client_address[0] or not self.rotating or self.closed:
                return False
            self.cv.wait_for(lambda: self.expected or not self.rotating or self.closed, timeout=5)
            if (not self.expected or self.expected != source.url or self.closed
                    or source.proxy_url or not self.rotating):
                return False
            self.handler, self.source = handler, source
            self.expected = None
            self.cv.notify_all()
            self.cv.wait_for(lambda: self.closed or self.handler is not handler)
            return True

    def close(self):
        with self.cv:
            self.closed = True
            self.cv.notify_all()

    def _connected(self):
        sock = self.handler.connection
        return not select.select([sock], [], [], 0)[0] or bool(sock.recv(1, socket.MSG_PEEK))

    def at_tail(self, t, session, warn):
        """Called by the sole HTTP reader, never while holding an engine lock."""
        with t.lock:
            gen = (session, t.writer_gen)
            if not self._current(t, gen) or self.delivered != gen:
                return
            with self.cv:
                if self.ready != gen or self.done == gen or self.closed:
                    return
                self.rotating = True
        try:
            if not self._connected():
                raise ConnectionAbortedError()
            try:
                uuid = self.api.channel(self.number)
                status = self.api.status(uuid)
                identity = (uuid, status.get('owner'), status.get('started_at'))
                if (status.get('url') != self.source.url or not status.get('stream_id')
                        or not all(identity) or (self.identity and self.identity != identity)):
                    raise ValueError()
                self.identity = identity
            except ValueError:
                warn('Dispatcharr status unavailable or stale — retaining current route')
                return
            if not self._connected():
                raise ConnectionAbortedError()
            with t.lock:
                if not self._current(t, gen) or time.monotonic() >= self.deadline:
                    return
            try:
                result = self.api.rotate(uuid)
            except ValueError:
                # The POST may have committed remotely. Never reconnect to an
                # unconfirmed provider or issue a second POST for the same event.
                warn('Dispatcharr switch outcome unknown — closing stale relay')
                raise ConnectionAbortedError() from None
            if result is None:
                warn('Dispatcharr has no eligible backup — retaining current route')
                return
            if (result.get('channel') != uuid or result.get('previous_stream_id') != status['stream_id']
                    or result.get('new_stream_id') in (None, status['stream_id']) or not result.get('new_url')
                    or result['new_url'] == self.source.url):
                raise ConnectionAbortedError()
            with self.cv:
                previous = self.handler
                self.expected = result['new_url']
                self.cv.notify_all()
                if not self.cv.wait_for(lambda: self.handler is not previous or self.closed, timeout=6) or self.closed:
                    warn('Dispatcharr replacement curl did not attach')
                    raise ConnectionAbortedError()
            self._replace_source(t, gen)
            self.handler.send_response(200)
            self.handler.send_header('Content-Type', 'video/mp2t')
            self.handler.send_header('Connection', 'close')
            self.handler.end_headers()
            self.output = self.handler.wfile
        finally:
            with self.cv:
                self.done = gen
                self.rotating = False
                self.expected = None
                self.cv.notify_all()

    def _replace_source(self, t, gen):
        # Serialize with ordinary Direct admission, including tuners that
        # reserved a source but have yet to start (or finish retiring) FFmpeg.
        with self.state.lock:
            for other in self.state.tuners.values():
                if other is not t:
                    with other.lock:
                        if (other.direct_source is not None and
                                other.direct_source.source_id == self.source.source_id):
                            raise ConnectionAbortedError()
            with t.lock:
                if not self._current(t, gen):
                    raise ConnectionAbortedError()
                t.direct_source = self.source
                t.upstream_url = self.source.url
                t.matched_slate_profile = None
                t.last_vcodec = t.last_acodec = '---'

    def _current(self, t, gen):
        return (t.dispatch_link is self and (t.session_gen, t.writer_gen) == gen
                and t.backend_mode == 'SLATE' and t.secured and t.status == 'OUTAGE'
                and not t.cleanup_scheduled and not t.validator_dead_air)
