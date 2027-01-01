"""passthrough: catch-up, movies and episodes, from the provider to the player as they come.

They are files, or parts of files, and players skip in them. So they do not go through the
live engine: no FFmpeg, no buffer, no Slate. The player's request is made to the provider,
with the part it asks for (Range), and the answer goes back unchanged. Only the clock of a
recording that jumps is put right on the way, see catchup_clock.

    kind_of(path)         "other" for catch-up, a movie or an episode, "live" for a channel
    live_channel(path)    the number of the channel in a live address
    what_is(path, q)      ("movie", "9"), ("episode", "10") or ("catch-up", "71 2026-12-28:18-30")
    pass_through(...)     does the work, with the BaseHTTPRequestHandler of the request
    piece_address(...)    the address a player gets for a piece of HLS, and
    open_piece(...)       what such an address stands for

The provider's redirects are followed here and never sent to the player. Many providers allow
one stream for each channel and look at the address that asks. If live and catch-up come from
the same place, the provider can end one for the other.

Standard library only."""
import base64, gzip, hashlib, hmac, http.client, os, re, socket, ssl, struct, threading, time, zlib
from collections import deque
from urllib.parse import quote, unquote, urljoin, urlsplit

from . import catchup_clock

SILENT = 60      # seconds the provider may say nothing
PAUSED = 600     # seconds a player may take nothing. Somebody who pauses and turns off the TV must not keep a tuner and a connection all night. Players that go on later ask again
SMALL = 4 << 20   # bytes. A part that is not larger than this is one of many, see small_part()
TRIES = 5         # so many times may the provider end in the middle of one part
GAP = 1 << 20     # so far ahead may the next one be to be read from the same connection
AHEAD = 64 << 20  # bytes of a piece of HLS that are kept for a player that is slow to take them, unless it wants the next one already
CONNECT = 15     # seconds it may take to answer at all. The next request of the player waits for that
BIGGEST = 8 << 20   # bytes. No HLS list is as large as this
CUT = struct.pack("hh" if os.name == "nt" else "ii", 1, 0)   # close() tells the provider at once (RST). Without it Linux can leave one that is sending in the belief that it goes on, for a minute
ANY = ssl._create_unverified_context()   # certificates are not checked: those of many providers are not valid
AGENT = "VLC/3.0.20 LibVLC/3.0.20"   # for a player that does not say what it is
ASKED = "user-agent", "accept", "range", "if-range"                     # from the player to the provider
ANSWERED = "Content-Type", "Content-Encoding", "Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified", "ETag", "Retry-After"   # and back

OTHER = re.compile(r"^/(?:timeshift/[^/]+/[^/]+/\d+/[^/]+|(?:movie|series)/[^/]+/[^/]+)/\d+(?:\.\w*)?$")
LIVE = re.compile(r"^/(?:live/)?[^/]+/[^/]+/(\d+)(?:\.\w*)?$")
PIECE = re.compile(r"^/piece/([0-9a-f]{32})/((catch-up|movie|episode)/([^/]+)/(https?)/([^/?]+)(/.*))$")
NO_PARTS = set()   # what the provider gives only as a whole, so that it is not asked twice each time
SECRET = os.urandom(32)   # signs the pieces. A new one for each run: HLS that plays during a restart has to be started again


def kind_of(path):
    path = path.split("?", 1)[0]
    return "other" if OTHER.match(path) or path == "/streaming/timeshift.php" else "live" if LIVE.match(path) else None


def live_channel(path):
    return LIVE.match(path.split("?", 1)[0])[1]


def what_is(path, q):
    """("catch-up", "71 2026-12-28:18-30"), ("movie", "9") or ("episode", "10")"""
    p = path.split("/")
    if p[1] == "timeshift":
        return "catch-up", f"{p[6].split('.')[0]} {p[5]}"
    if p[1] == "streaming":
        return "catch-up", f"{q.get('stream', '')} {q.get('start', '')}"
    return "movie" if p[1] == "movie" else "episode", p[4].split(".")[0]


def pass_through(player, address, silent=SILENT, log=lambda line: None, back=lambda address: address, turn=None):
    """Fetch `address` and give it to the player as it comes.

    `player` is the BaseHTTPRequestHandler of the player's request. The part it asks for
    (Range) is the part it gets, so skipping works. `turn` comes from TunerCount.using() and sees to it that
    there is never a second connection to the provider. Leave it out only for what is not video. A refusal is passed on like any other
    answer. `back` makes the address a player gets for a piece of HLS; left out, it fetches
    the pieces itself. Raises OSError or HTTPException when there is no answer at all."""
    player.connection.settimeout(PAUSED)
    player.close_connection = True       # one video for each connection
    line, kept = Line(player), None
    try:
        if turn:
            kept = turn.take(line)   # the connection before this one is closed now, or it is this one
            part = small(player)
            old, kept = kept, None
            if old and part and old.fits(player, part[0]) and old.give(line):
                kept = small_part(player, line, old, *part)
                return
            if old:
                old.close()
        kept = carry(player, line, address, silent, log, back, turn=turn)
    except (AttributeError, ValueError, EOFError, zlib.error) as e:   # an address or an answer that makes no sense
        raise OSError(f"{type(e).__name__}: {e}") from e
    finally:
        line.stop()
        line.close()
        if turn:
            turn.done(line, kept)


def carry(player, line, address, silent, log, back, lists=True, turn=None):
    asked = {k.title(): v for k, v in player.headers.items() if k.lower() in ASKED}
    part = small(player) if turn and not turn.piece and player.path not in NO_PARTS else None
    origin = address
    r, address = line.fetch(origin, {**asked, "Range": f"bytes={part[0]}-"} if part else asked, silent)   # to its end: the next part comes from it too
    if part and r.status == 200:   # it takes that for all of the file, which was not asked for
        part = None
        line.hang_up()
        r, address = line.fetch(origin, asked, silent)
        if r.status == 200:
            if len(NO_PARTS) > 1000:
                NO_PARTS.clear()
            NO_PARTS.add(player.path)
    if r.status == 206:
        NO_PARTS.discard(player.path)
    if r.status >= 400:
        log(f"{player.path.split('/')[1].split('?')[0]}: answered {r.status}")
    kind = (r.headers.get("Content-Type") or "").lower()
    # A list is known by how it begins, because its type is often given wrong.
    look, first = player.command != "HEAD" and r.status < 400, b""
    while look and len(first) < 16 and (more := r.read1(262144)):
        first += more
    named = any(a.split("?")[0].lower().endswith(".m3u8") for a in (address, player.path))
    if lists and (is_list(first) or first[:2] == b"\x1f\x8b" and ("mpegurl" in kind or named)):
        return pass_list(player, line, r, first, address, asked, silent, back, origin)
    if lists and player.command != "HEAD" and "Range" in asked and r.status in (206, 416) and first[:1] != b"G" and (named or "mpegurl" in kind):
        # A later part of a list, or what is after its end. Or a video that is only named like one: those are large.
        size = r.headers.get("Content-Range", "").rpartition("/")[2]
        if not size.isdigit() or int(size) < BIGGEST:
            try:
                return pass_list(player, line, r, b"", address, asked, silent, back, origin)
            except NoList:
                line.hang_up()
                return carry(player, line, address, silent, log, back, lists=False, turn=turn)
    if r.status >= 400:   # without its text: a page about an error often has the address in it, and so the login
        player.send_response(r.status)
        for k in ("Content-Range", "Retry-After"):
            if r.headers.get(k):
                player.send_header(k, r.headers[k])
        for k, v in (("Content-Length", "0"), ("Cache-Control", "no-store"), ("Connection", "close")):
            player.send_header(k, v)
        return player.end_headers()
    whole = r.status == 200 or r.headers.get("Content-Range", "").startswith("bytes 0-")
    readable = not re.search(rb"[\0-\x08\x0e-\x1f\x7f]", first[:64])   # video is not, and an encrypted piece can begin with anything
    if turn and r.status < 400 and readable and (whole and re.match(rb"[\xef\xbb\xbf\s]*(<[!?a-z]|\{\s*\")", first, re.I) or "text/html" in kind and not whole):
        raise OSError("a page and no video")   # it can have the address in it, and so the login
    at, size = came_from(r)
    ts = first[:1] == b"G"
    r, first = catchup_clock.steady(player.path, r, first)
    if part and r.status == 206 and at == part[0]:
        return small_part(player, line, Kept(line, r, player.path, at, first, {k: r.headers[k] for k in ANSWERED if r.headers.get(k)}, size, origin, asked, silent), *part)
    with r:
        player.send_response(r.status)
        for k in ANSWERED:
            if r.headers.get(k) and not (k == "Content-Length" and player.command == "HEAD" and "mpegurl" in kind):   # a list gets another length
                player.send_header(k, "video/mp2t" if k == "Content-Type" and "mpegurl" in kind and ts else r.headers[k])
        player.send_header("Cache-Control", "no-store")
        player.send_header("Connection", "close")
        player.end_headers()
        if turn and turn.piece and player.command != "HEAD":
            return read_ahead(player, line, r, first, turn)
        try:
            player.wfile.write(first)
            while player.command != "HEAD" and (data := r.read1(262144)):
                player.wfile.write(data)
        except (OSError, ValueError, http.client.HTTPException):   # the player left, or the other side did
            pass


def small(player):
    """(from, to) when the player asks for a small part of a file, else None."""
    m = re.match(r"bytes=(\d+)-(\d+)$", player.headers.get("Range") or "")
    return (int(m[1]), int(m[2])) if m and player.command == "GET" and 0 <= int(m[2]) - int(m[1]) < SMALL else None


def came_from(r):
    """(where a part begins, how large the file is) by the answer to a request for it."""
    m = re.match(r"bytes (\d+)-(\d+)/(\d+|\*)$", r.headers.get("Content-Range") or "")
    return (int(m[1]), int(m[2]) + 1 if m[3] == "*" else int(m[3])) if m else (None, 0)


class Kept:
    """An answer of the provider that goes on after the part that the player asked for."""

    def __init__(self, line, r, path, at, rest, head, size, origin, asked, silent):
        """`at` is the place in the file of the first byte that was not given to a player yet."""
        self.line, self.r, self.path, self.at, self.rest, self.head, self.size = line, r, path, at, rest, head, size
        self.origin, self.asked, self.silent = origin, asked, silent
        self.socket, self.made = None, []

    def fits(self, player, a):
        same = player.headers.get("If-Range") in (None, self.head.get("ETag"), self.head.get("Last-Modified"))
        return same and player.path == self.path and 0 <= a - self.at <= GAP and a < self.size

    def again(self):
        """The provider ended it before the end of the file: on from there, if it still is the same file."""
        self.line.hang_up()
        self.r, _ = self.line.fetch(self.origin, {**self.asked, "Range": f"bytes={self.at}-"}, self.silent)
        self.r, _ = catchup_clock.steady(self.path, self.r)
        return self.r.status == 206 and came_from(self.r) == (self.at, self.size) and all(self.r.headers.get(k) == self.head.get(k) for k in ("ETag", "Last-Modified"))

    def leave(self):
        """Away from the request that opened it, which ends now. False when its player is gone already."""
        with self.line.making:
            if self.line.gone:
                return False
            self.socket, self.made, self.line.socket, self.line.made = self.line.socket, self.line.made, None, []
            return True

    def give(self, line):
        """To the request that goes on with it."""
        with line.making:
            if line.gone:
                return False
            self.line, line.socket, line.made, self.socket, self.made = line, self.socket, self.made, None, []
            return True

    def close(self):
        for x in self.made:
            x.close()
        self.made = []


def small_part(player, line, kept, a, b):
    """Some players ask for a movie in hundreds of parts of 64 KB, each a request of its own. The provider
    sees one: its answer is kept for a moment, and the next part is read from where this one ended.
    Returns what is to be kept."""
    b, left = min(b, kept.size - 1), min(b, kept.size - 1) - a + 1
    player.send_response(206)
    for k, v in kept.head.items():
        if k not in ("Content-Length", "Content-Range"):
            player.send_header(k, v)
    for k, v in (("Content-Range", f"bytes {a}-{b}/{kept.size}"), ("Content-Length", str(left)), ("Cache-Control", "no-store"), ("Connection", "close")):
        player.send_header(k, v)
    player.end_headers()
    stays, tries, asked_at = False, 0, None
    try:
        while left:
            data, kept.rest = kept.rest or kept.r.read1(262144), b""
            if not data:
                tries += 1
                if tries > TRIES or kept.at == asked_at or not kept.again():   # nothing came at all: do not ask again at once
                    return None
                asked_at = kept.at
                continue
            skip = min(max(0, a - kept.at), len(data))
            data, kept.rest = data[skip:skip + left], data[skip + left:]
            kept.at += skip + len(data)
            left -= len(data)
            if not left and b + 1 < kept.size:   # before the player has all of it, because then it leaves
                stays = kept.leave()
            player.wfile.write(data)
            line.moved = time.monotonic()
    except (OSError, ValueError, AttributeError, http.client.HTTPException):   # the player left, or the provider did
        if stays:
            kept.close()
        return None
    return kept if stays else None


def read_ahead(player, line, r, first, turn):
    """A piece of HLS is taken from the provider as fast as it comes, and the connection is closed and the
    turn given on while the player is still at it. Players ask for the next piece before they have
    read this one, and wait for the answer. Without this both would wait for each other."""
    parts, size, over, news = deque([first]), len(first), False, threading.Condition()

    def read():
        nonlocal size, over
        try:
            while data := r.read1(262144):
                with news:
                    parts.append(data)
                    size += len(data)
                    news.notify_all()
                    line.moved = time.monotonic()   # it comes, so the next one waits
                    while size > AHEAD and not line.gone and not turn.wanted():
                        news.wait(0.5)
        except (OSError, ValueError, AttributeError, http.client.HTTPException):
            pass   # the player left, or the provider did
        finally:
            line.stop()
            line.close()
            turn.done(line)
            with news:
                over = True
                news.notify_all()
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        while True:
            with news:
                while not parts and not over:
                    news.wait(0.5)
                if not parts:
                    return
                data = parts.popleft()
                size -= len(data)
                news.notify_all()
            player.wfile.write(data)
    except (OSError, ValueError):
        pass   # the player left
    finally:
        line.stop()
        reader.join()


class NoList(OSError):
    """What was named like a list is none."""


def is_list(data):
    return data.lstrip(b"\xef\xbb\xbf \r\n")[:7] == b"#EXTM3U"


def fixed(player, text, origin):
    """A list of catch-up that goes on is read again every few seconds. Where a playlist says how long ago
    a show was, that would be another place each time, and the picture would stop. So the player gets
    a list with one address in it, the one of now, and reads that again."""
    again = player.path.startswith(("/timeshift/", "/streaming/")) and "#EXTINF" in text and "#EXT-X-ENDLIST" not in text and "#EXT-X-STREAM-INF" not in text
    return f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=8000000\n{origin}\n" if again else text


def pass_list(player, line, r, first, address, asked, silent, back, origin):
    """HLS is not video but a list of addresses with a few seconds of video each. back() puts
    this server in front of each, so the player comes back here for every piece, and the
    pieces are passed through like any other video. Nothing else in the list is changed.
    A part of it can be asked for too. ffmpeg, set to reconnect, asks for what comes after
    the end, and without a proper "there is no more" it would ask for the list for ever."""
    m = re.match(r"bytes 0-(\d+)/(\d+)$", r.headers.get("Content-Range") or "")
    if r.status == 416 or r.status == 206 and not (m and int(m[1]) + 1 == int(m[2])):   # the parts of the provider's list are not those of this one: all of it
        r.close()
        line.hang_up()   # never two connections at once
        r, address = line.fetch(address, {k: v for k, v in asked.items() if k not in ("Range", "If-Range")}, silent)
        first = b""
    with r:
        text = first + r.read(BIGGEST)
    if len(text) >= BIGGEST:
        raise NoList("too large for a list")
    if text[:2] == b"\x1f\x8b":
        text = gzip.decompress(text)
    if not is_list(text):
        raise NoList("not a list")
    text = fixed(player, text.decode("utf-8-sig", "replace"), origin)

    def full(m):
        there = urljoin(address, m[2].strip())
        return m[1] + (back(there) if there.startswith(("http://", "https://")) else m[2]) + m[3]
    text = re.sub(r'(?m)^(#[^\n]*)$', lambda m: re.sub(r'()((?<!URI=")https?://[^\s"]+)()', full, m[1]), text)   # in other tags
    text = re.sub(r"(?m)^#[^\n]*$", lambda m: re.sub(r'(\bURI=")([^"]+)(")', full, m[0]), text)
    text = re.sub(r"(?m)^([ \t]*)([^#\s][^\r\n]*)()", full, text).encode()
    status, size, more = 200, len(text), ()
    m = re.match(r"bytes=(\d+)-(\d*)$", asked.get("Range") or "")
    if m:
        a, b = int(m[1]), min(int(m[2] or size), size - 1)
        status, more = (206, (("Content-Range", f"bytes {a}-{b}/{size}"),)) if a <= b else (416, (("Content-Range", f"bytes */{size}"),))
        text = text[a:b + 1]
    player.send_response(status)
    for k, v in (("Content-Type", "application/vnd.apple.mpegurl"), ("Content-Length", str(len(text))), ("Accept-Ranges", "bytes"), *more, ("Cache-Control", "no-store"), ("Connection", "close")):
        player.send_header(k, v)
    player.end_headers()
    player.wfile.write(text)


class Line:
    """The connection to the other side, which ends as soon as the player is gone. Otherwise
    something that nobody watches would stay open until the next piece of video comes."""

    def __init__(self, player):
        self.player, self.socket, self.gone, self.making, self.made = player, None, False, threading.Lock(), []
        self.moved, self.part = 0, small(player)   # for Turn
        threading.Thread(target=self.watch, daemon=True).start()

    def watch(self):
        try:
            while not self.gone:
                try:
                    if self.player.connection.recv(1, socket.MSG_PEEK):
                        return   # not gone: it asks for something else already
                    break
                except TimeoutError:   # PAUSED is for what is sent. One that plays says nothing for hours
                    pass
        except ValueError:
            return   # https: there is no looking ahead, so it shows when the next video is sent
        except OSError:
            pass
        self.stop()

    def stop(self):
        """Closed when this returns, and never opened again."""
        self.gone = True
        self.hang_up()

    def push(self):
        """Another request gets the turn. The player's side ends too, because a thread that waits for a
        paused player would keep the provider's socket open."""
        self.stop()
        try:
            self.player.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def close(self):
        """For the thread of this connection only. shutdown() is not enough: on Linux a provider that is
        sending notices nothing until the socket is really closed."""
        for x in self.made:
            x.close()
        self.made = []

    def hang_up(self):
        with self.making:   # one that is just being made is closed as well
            try:
                self.socket and socket.socket.shutdown(self.socket, socket.SHUT_RDWR)   # the plain one: that of ssl would let the other thread read what is encrypted
            except OSError:
                pass
            self.socket = None

    def fetch(self, address, headers, silent):
        """The answer, and the address it came from in the end."""
        login = None   # of http://user:pass@host, and for which server it is
        for _ in range(10):
            u = urlsplit(address)
            c = http.client.HTTPSConnection(u.hostname, u.port, timeout=CONNECT, context=ANY) if u.scheme == "https" else http.client.HTTPConnection(u.hostname, u.port, timeout=CONNECT)
            with self.making:
                if self.gone:
                    raise OSError("not needed any more")
                self.close()
                self.made = [c]
                c.connect()
                c.sock.settimeout(silent)
                c.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, CUT)
                self.socket = c.sock
            here = u.scheme, u.hostname, u.port
            if u.username:
                login = here, {"Authorization": "Basic " + base64.b64encode(f"{unquote(u.username)}:{unquote(u.password or '')}".encode()).decode()}
            c.request(self.player.command, quote((u.path or "/") + ("?" + u.query if u.query else ""), safe="%/:?#[]@!$&'()*+,;=~|"), headers={"User-Agent": AGENT, **headers, **(login[1] if login and login[0] == here else {})})
            r = c.getresponse()
            self.made.append(r)
            if r.status not in (301, 302, 303, 307, 308):
                return r, address
            if not r.headers.get("Location"):
                raise OSError("a redirect to nowhere")
            address = urljoin(address, r.headers["Location"].encode("latin-1", "replace").decode("utf-8", "replace"))
            self.hang_up()
            r.close()
            c.close()
        raise OSError("redirected too often")


# ---------------------------------------------------------------- pieces of HLS
def signed(rest):
    return hmac.new(SECRET, rest.encode(), hashlib.sha256).hexdigest()[:32]


def piece_address(here, kind, item, there):
    """`there` as an address at `here` ("http://host:port"). It is signed, so that only what was
    in a list can be asked for, and this cannot be used to reach anything else."""
    there = quote(there, safe="%/:?#[]@!$&'()*+,;=~|")   # as the player will send it
    rest = f"{kind}/{quote(item, safe='')}/{there.replace('://', '/', 1)}"
    if "/" not in there.split("://", 1)[1]:
        rest += "/"
    return f"{here}/piece/{signed(rest)}/{rest}"


def open_piece(path):
    """(kind, item, address at the provider) of a piece, or None when it is not one of ours.
    `path` is the request exactly as it came, with its query: all of it is signed."""
    m = PIECE.match(path)
    if not m or not hmac.compare_digest(m[1], signed(m[2])):
        return None
    return m[3], unquote(m[4]), f"{m[5]}://{m[6]}{m[7]}"
