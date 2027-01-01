"""A small server that joins the files of xcstream/players.py without the rest of the program, for tests.

    python3 tests/players_example.py http://provider:80 USER PASSWORD     an Xtream login
    python3 tests/players_example.py LINK-OR-FILE.m3u                     an M3U

    --port 5006                          where players connect
    --xcstream http://127.0.0.1:5004     a running XCstream with the same source. Live comes from it.
                                         With an M3U that needs bug 2 fixed, or the numbers differ

Then sign in to http://this-computer:5006 with an Xtream player and any login, or open
http://this-computer:5006/playlist.m3u. Live is XCstream's own work, so without --xcstream there
is none here. With it, everyone on one channel shares one of its tuners.

It has five made-up tuners and prints when one is taken and given back."""
import json, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from xcstream.catalog import Xtream, open_source, playlist_out
from xcstream.passthrough import kind_of, live_channel, open_piece, pass_through, piece_address, what_is
from xcstream.sharedlive import SharedLive
from xcstream.tunercount import PIECES, NoTuner, TunerCount


class Tuners:
    """Stands for the tuners XCstream has."""

    def __init__(self, n, log=print):
        self.names, self.log = [None] * n, log

    def take(self, name):
        if None not in self.names:
            return None
        t = self.names.index(None)
        self.names[t] = name
        self.log(f"T{t + 1} taken   Active: {self.active()}/{len(self.names)}   {name}")
        return t

    def give(self, t):
        name, self.names[t] = self.names[t], None
        self.log(f"T{t + 1} free    Active: {self.active()}/{len(self.names)}   {name}")

    def rename(self, t, name):
        self.names[t] = name

    def active(self):
        return sum(n is not None for n in self.names)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60
    provider = count = shared = xcstream = None
    begun = False

    def do_GET(self, form=""):
        self.begun = False
        u = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(f"{u.query}&{form}", keep_blank_values=True).items()}
        try:
            if u.path.startswith("/piece/"):
                return self.piece()
            kind = kind_of(u.path)
            if kind == "other":
                address = self.provider.address(u.path, u.query)
                return self.other(*what_is(u.path, q), address) if address else self.send(404)
            if kind == "live":
                if self.command == "HEAD":   # no tuner for that, and no length: it has none
                    return self.send(200, None, kind="video/mp2t")
                if not self.xcstream:
                    return self.send(501, f"LIVE: XCstream plays channel {live_channel(u.path)} here".encode())
                return self.shared.watch(self, f"{self.xcstream}/watch/xc-{live_channel(u.path)}")
            if u.path in ("/player_api.php", "/panel_api.php"):
                return self.send(200, self.provider.answer(q, *self.at(), self.headers.get("User-Agent"), len(self.server.slots.names)))
            if u.path in ("/playlist.m3u", "/get.php"):
                return self.send(200, playlist_out(self.provider, "http://%s:%s" % self.at()).encode("utf-8", "replace"), kind="audio/x-mpegurl; charset=utf-8")
            if u.path == "/xmltv.php" and self.provider.guide():   # XCstream has a guide of its own to give
                return pass_through(self, self.provider.guide())
            self.send(404)
        except NoTuner as e:
            self.send(503, more=[("XCstream-Reason", e.reason), ("Retry-After", "2")])
        except Exception as e:
            if self.begun:   # part of an answer went out, so end it there
                self.close_connection = True
            else:
                self.send(getattr(e, "code", None) or 502)

    do_HEAD = do_GET

    def do_POST(self):   # some players post their login
        size = self.headers.get("Content-Length") or "0"
        if not size.isdigit() or int(size) > 65536:
            self.close_connection = True
            return self.send(400)
        self.do_GET(self.rfile.read(int(size)).decode("utf-8", "replace"))

    def other(self, kind, item, address):
        """Catch-up, a movie or an episode: a tuner, the video, the tuner back."""
        with self.count.using(self.client_address[0], kind, item, self.name(kind, item)) as turn:
            self.look_up(kind, item)
            pass_through(self, address, back=lambda there: self.back(kind, item, there), turn=turn)

    def piece(self):
        found = open_piece(self.path)
        if not found:
            return self.send(403)
        kind, item, address = found
        with self.count.using(self.client_address[0], kind, item, self.name(kind, item), PIECES) as turn:
            self.look_up(kind, item)
            pass_through(self, self.provider.show(address), back=lambda there: self.back(kind, item, there), turn=turn)

    def back(self, kind, item, there):
        host, port = self.at()
        return piece_address(f"http://{host}:{port}", kind, item, self.provider.hide(there))

    def name(self, kind, item, title=""):
        return f"{kind.capitalize()}: {title or item}"

    def look_up(self, kind, item):
        """The title, beside the video."""
        def look():
            try:
                title = self.provider.title(kind, item)
            except Exception:   # only a name
                return
            if title:
                self.count.name(kind, item, self.name(kind, item, title))
        threading.Thread(target=look, daemon=True, name="title").start()

    def at(self):
        """This server at the address the player used."""
        u = urlsplit("//" + (self.headers.get("Host") or ""))
        host = u.hostname or self.connection.getsockname()[0]
        return f"[{host}]" if ":" in host else host, u.port or (80 if u.hostname else self.server.server_address[1])

    def send_response(self, *a):
        self.begun = True
        super().send_response(*a)

    def send(self, code, body=b"", more=(), kind="application/json; charset=utf-8"):
        self.send_response(code)
        if body is None:
            self.close_connection = True
        for k, v in (("Content-Type", kind), *([("Content-Length", str(len(body)))] if body is not None else []), *more):
            self.send_header(k, v)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            for i in range(0, len(body), 65536):   # `timeout` is for each write, and a slow TV needs minutes for a large list
                self.wfile.write(body[i:i + 65536])

    def log_message(self, *a):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, address):
        pass   # a player that hung up


def serve(provider, port, bind="0.0.0.0", tuners=5, log=print, xcstream=None):
    slots = Tuners(tuners, log)
    server = Server((bind, port), type("H", (Handler,), {"provider": provider, "count": TunerCount(slots.take, slots.give, slots.rename), "shared": SharedLive(), "xcstream": xcstream}))
    server.slots = slots
    return server


if __name__ == "__main__":
    args, more = sys.argv[1:], {"--port": "5006", "--xcstream": ""}
    for k in more:
        if k in args[:-1]:
            at = args.index(k)
            more[k], args[at:at + 2] = args[at + 1], []
    if len(args) not in (1, 3) or not more["--port"].isdigit():
        sys.exit(__doc__)
    s = serve(Xtream(*args) if len(args) == 3 else open_source(args[0]), int(more["--port"]), xcstream=more["--xcstream"].rstrip("/"))
    print(f"Players sign in to port {s.server_address[1]}. Use it on a home network only: any login works.")
    try:
        s.serve_forever()
    except KeyboardInterrupt:
        pass
