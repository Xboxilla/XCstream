"""sharedlive: everyone who watches the same live channel shares one tuner.

XCstream opens a channel again, on another tuner and with another connection to the provider,
for every player that asks for it. That is not needed: the video is in this computer already,
and sending it to a second TV only uses the network at home. The provider sees one viewer.

    shared = SharedLive()                                          # one for the whole program
    shared.watch(player, "http://127.0.0.1:5004/engine/xc-2942")   # for each player. See watch() in players.py

The channel is asked for once. What comes is kept for a moment and goes to everybody on it:

    - The first player gets the video exactly as it comes.
    - One that joins starts at a key picture about JOIN seconds back. So it has a picture at
      once, and something in reserve. One that comes back goes on from about where it was.
    - One that pauses or is slow does not hold up the others.
    - The tuner is given back LINGER seconds after the last one leaves, or at once when it is needed.

INSIDE XCSTREAM

    It has the video of each tuner in a ring buffer already, so a second player could read from
    that one. That is the better way, and then only the rules above are needed from here.
    This file works as it is with any address that gives the video of ONE player. It must not be
    given an address that is shared itself, or it waits for itself.

Standard library only."""
import http.client, os, select, socket, struct, threading, time
from collections import deque
from urllib.parse import urlsplit

JOIN = 10            # seconds of video a player that joins gets at once
AHEAD = 1 << 18      # bytes taken from XCstream before the quickest player has them
LINGER = 0.5         # seconds a channel is kept after the last player left: many hang up and ask again at once
KEEP = 48 << 20      # bytes kept of each channel. Who is further behind than this has to open it again
PASSED = "Content-Type", "Retry-After", "XCstream-Reason", "XCstream-Tuner-Capacity"


class SharedLive:
    def __init__(self):
        self.lock, self.channels = threading.Lock(), {}

    def watch(self, player, address):
        """Everything from the answer to the end. `player` is the BaseHTTPRequestHandler of a GET."""
        who = player.client_address[0]
        with self.lock:
            c = self.channels.get(address)
            if joins := bool(c and not c.over):
                c.players += 1
            else:
                c = self.channels[address] = Channel(address, player.headers.get("User-Agent"), player.client_address[0])
            c.people.append(who)
        try:
            c.play(player, joins)
        finally:
            with self.lock:
                c.people.remove(who)
                c.players -= 1
                c.empty = time.monotonic()
                if c.over or not c.answer:
                    self.end(address, c)
                elif not c.players:
                    timer = threading.Timer(LINGER, self.expire, (address, c))
                    timer.daemon = True
                    timer.start()

    def end(self, address, c):
        if not c.players:
            c.close()
            if self.channels.get(address) is c:
                del self.channels[address]

    def expire(self, address, c):
        with self.lock:
            if time.monotonic() - c.empty >= LINGER - 0.05:   # else somebody was here again since
                self.end(address, c)

    def let_go(self, wanted=lambda address: True):
        """Close now what nobody watches."""
        with self.lock:
            for address, c in list(self.channels.items()):
                if wanted(address):
                    self.end(address, c)

    def watched_by(self, player, wanted=lambda address: True):
        """Whether this address watches a channel now, or waits for it."""
        with self.lock:
            return any(player in c.people for address, c in self.channels.items() if wanted(address))


class Channel:
    def __init__(self, address, agent, first):
        self.address, self.players, self.empty, self.people = address, 1, 0, []
        self.asked = {"XCstream-Player": first, **({"User-Agent": agent} if agent else {})}   # the first player, for the log
        self.news = threading.Condition()
        self.answer = self.socket = None
        self.over = self.closed = False
        self.parts, self.first, self.end = deque(), 0, 0      # (where it begins, video); where the oldest and the newest end
        self.starts, self.pat, self.rest = deque(), 0, b""    # (where, time) of each place a player can start at
        self.been = {}                                        # how far each address had got when it left
        self.places = {}                                      # how far each player is
        threading.Thread(target=self.read, daemon=True).start()

    # ---- from XCstream
    def read(self):
        u = urlsplit(self.address)
        c = http.client.HTTPConnection(u.hostname, u.port)   # it watches over its own channels, so no limit on its silence
        try:
            c.connect()
            c.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if os.name == "nt" else "ii", 1, 0))   # as in passthrough.py: gone at once
            self.socket = c.sock
            if self.closed:
                return
            c.request("GET", u.path + ("?" + u.query if u.query else ""), headers=self.asked)
            r = c.getresponse()
            body = r.read(65536) if r.status != 200 else b""
            with self.news:
                self.answer = r.status, [(k, r.headers[k]) for k in PASSED if r.headers.get(k)], body
                self.news.notify_all()
            while r.status == 200 and not self.closed and (data := r.read1(65536)):
                self.add(data)
        except (OSError, http.client.HTTPException, ValueError):
            pass
        finally:
            c.close()
            with self.news:
                self.over = True
                self.news.notify_all()

    def add(self, data):
        self.look(data)
        with self.news:
            self.parts.append((self.end, data))
            self.end += len(data)
            # XCstream has to notice how fast its video is taken, as with a player of its own: no more is
            # asked for until the player that is furthest has this. The others do not hold it up.
            while self.end - max(self.places.values(), default=self.end) > AHEAD and not self.closed:
                self.news.wait(1)
            while self.end - self.first > KEEP and len(self.parts) > 1:
                self.parts.popleft()
                self.first = self.parts[0][0]
            while self.starts and self.starts[0][0] < self.first:
                self.starts.popleft()
            self.news.notify_all()

    def look(self, data):
        """Notes the places to start at: the table of contents (PAT) that comes just before a key picture."""
        at, data = self.end - len(self.rest), self.rest + data
        i, n = 0, len(data)
        while i + 188 <= n:
            if data[i] != 0x47:
                i += 1
                continue
            if data[i + 1] & 0x40:
                if data[i + 1] & 0x1F == 0 == data[i + 2]:
                    self.pat = at + i
                elif data[i + 3] & 0x20 and data[i + 4] and data[i + 5] & 0x40:
                    b = i + 5 + data[i + 4]
                    if b + 14 <= i + 188 and data[b:b + 3] == b"\0\0\1" and data[b + 3] & 0xF0 == 0xE0 and data[b + 7] & 0x80:
                        p = data[b + 9:b + 14]
                        shown = ((p[0] >> 1 & 7) << 30 | p[1] << 22 | p[2] >> 1 << 15 | p[3] << 7 | p[4] >> 1) / 90000
                        with self.news:
                            self.starts.append((self.pat, shown))
            i += 188
        self.rest = data[i:]

    def close(self):
        self.closed = True
        try:
            self.socket and self.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        with self.news:
            self.news.notify_all()

    # ---- to a player
    def play(self, player, joins):
        player.connection.settimeout(None)   # a player may pause. One that is alone stops the engine with that, which gives up after a while
        player.close_connection = True
        with self.news:
            while not self.answer and not self.over:
                if left(player):
                    return
                self.news.wait(0.2)
            if self.answer:
                who = player.client_address[0]
                self.places[player] = at = self.start(self.been.get(who, 0)) if joins else self.first
        if not self.answer:
            raise OSError("no answer")
        status, headers, body = self.answer
        try:
            player.send_response(status)
            for k, v in headers + ([("Content-Length", str(len(body)))] if status != 200 else []) + [("Cache-Control", "no-store"), ("Connection", "close")]:
                player.send_header(k, v)
            player.end_headers()
            player.wfile.write(body)
            while True:
                with self.news:
                    while at >= self.end and not self.over:
                        if left(player):
                            return
                        self.news.wait(0.2)
                    if at < self.first or at >= self.end:
                        return   # too far behind, or the end
                    new = []
                    for a, d in reversed(self.parts):
                        new.append(d[max(0, at - a):])
                        if a <= at:
                            break
                    data = b"".join(reversed(new))[:1 << 20]
                player.wfile.write(data)
                with self.news:
                    self.places[player] = at = at + len(data)
                    self.news.notify_all()
        except OSError:
            pass   # the player left
        finally:
            with self.news:
                self.been[who] = self.places.pop(player, 0)
                self.news.notify_all()

    def start(self, been=0):
        """Where a player that joins begins. One that was here before does not go back behind `been`."""
        if not self.starts:   # no key pictures are marked: at the newest table of contents
            return self.pat if self.pat >= self.first else self.first
        now = last = self.starts[-1][1]
        at = self.starts[-1][0]
        for a, t in reversed(self.starts):
            if t > last:   # the clock of the video jumped here: nothing from before it
                break
            at, last = a, t
            if now - t >= JOIN:
                break
        return at if been <= at else next((a for a, _ in self.starts if a >= been), self.starts[-1][0])


def left(player):
    try:
        return bool(select.select([player.connection], [], [], 0)[0]) and not player.connection.recv(1, socket.MSG_PEEK)
    except (OSError, ValueError):
        return True
