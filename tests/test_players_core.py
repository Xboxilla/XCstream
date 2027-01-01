"""python3 test_core.py

A made-up provider and example.py, both on this computer. Takes about two minutes."""
import contextlib, datetime, gzip, http.client, io, json, os, random, re, select, socket, tempfile, threading, time, unittest, unittest.mock
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from xcstream import catalog, passthrough, tunercount
import players_example as example
from made_up_provider import closed
from xcstream.tunercount import LINGER, PIECES, STAYS, WATCHED, NoTuner, TunerCount



def still_open(handlers):
    """How many of them have a player's connection that is really open. They notice a closed one later, when they write."""
    return sum(not closed(h.connection) for h in list(handlers))


VIDEO = "0123456789"
WHEN = "60/2026-01-02:03-04"
# The provider's order is neither by number nor by name, and has to stay.
CATS = [{"category_id": "5", "category_name": "Locals"}, {"category_id": "321", "category_name": 'The "Best", ever'}, {"category_id": "51", "category_name": "24/7 | Action"}]
CHANNELS = [{"num": 1, "name": "Two", "stream_id": 72, "category_id": "5", "tv_archive": 0, "direct_source": ""},
            {"num": 2, "name": "One", "stream_id": 71, "category_id": "321", "tv_archive": 1, "tv_archive_duration": "3", "epg_channel_id": "a,b", "stream_icon": "http://l/1.png", "direct_source": "http://source/71"},
            {"num": 3, "name": "One again", "stream_id": 71, "category_id": "321"}]
LIST = """#EXTM3U url-tvg="%(p)s/guide.xml"
#EXTINF:-1 tvg-id="a" tvg-logo="http://l/1.png" tvg-chno="7" group-title="Zebra, Inc" catchup="xc" catchup-days="2",One
%(p)s/live/u/w/500.ts
#EXTINF:-1 group-title="Zebra, Inc" catchup="append" catchup-source="?s={utc}&d={duration:60}&t={utc:YmdHMS}",Two
%(p)s/hls/two.ts
#EXTINF:-1 group-title="Apple" catchup="flussonic",Three
%(p)s/three/mpegts?key=1
#EXTINF:-1 group-title="Apple" catchup="flussonic",Four
%(p)s/four/index.m3u8
#EXTINF:-1 group-title="Films",A Film
%(p)s/movie/u/w/9.mkv
#EXTINF:-1 group-title="Shows",A Show S01 E02
%(p)s/series/u/w/10.mp4
"""


class Fake(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    log_message = lambda *a: None

    def do_GET(self):
        s, u = self.server, urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        s.asked.append((self.command, self.path, dict(self.headers)))
        if ".php" in u.path and (q.get("username"), q.get("password")) != ("real", "se#cret"):
            return self.no(403)
        body = next((b for k, b in s.pages if k in self.path), None)
        if body is None:
            return self.no(404)
        if callable(body):
            return body(self)
        body = (body if isinstance(body, str) else json.dumps(body)).encode()
        m = re.match(r"bytes=(\d+)-(\d*)$", self.headers.get("Range") or "")
        a, b = (int(m[1]), min(int(m[2] or len(body)), len(body) - 1)) if m else (0, len(body) - 1)
        if a >= len(body):
            return self.no(416, ("Content-Range", f"bytes */{len(body)}"))
        self.send_response(206 if m else 200)
        if m:
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(body)}")
        for k, v in (("Content-Type", "video/mp2t"), ("Accept-Ranges", "bytes"), ("Content-Length", str(b - a + 1))):
            self.send_header(k, v)
        self.end_headers()
        self.command == "HEAD" or self.wfile.write(body[a:b + 1])

    do_HEAD = do_GET

    def no(self, code, *more):
        self.send_response(code)
        for k, v in (*more, ("Content-Length", "0")):
            self.send_header(k, v)
        self.end_headers()


def endless(left):
    def body(h):
        h.send_response(200), h.send_header("Content-Type", "video/mp2t"), h.end_headers()
        try:
            while True:
                h.wfile.write(b"G" * 18800)
        except OSError:
            pass
        h.close_connection = True
        left.set()
    return body


class Base(unittest.TestCase):

    def setUp(self):
        self.src = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        self.src.handle_error, self.src.asked = lambda *a: None, []
        self.at = f"http://127.0.0.1:{self.src.server_address[1]}"
        self.src.pages = [("list.m3u", LIST % {"p": self.at}), ("guide.xml", "<tv/>"), ("xmltv.php", "<tv/>"), ("/u/w/", VIDEO), ("/hls/two", VIDEO), ("/three/", VIDEO),
                          ("get_live_streams", CHANNELS), ("get_live_categories", CATS),
                          ("get_vod_info", {"movie_data": {"name": "The Film"}}),
                          ("get_series_info", {"info": {"name": "A Show"}, "episodes": {"1": [{"id": 6, "season": 1, "episode_num": "3", "title": "Second"}]}}),
                          ("player_api.php", {"user_info": {"username": "real", "password": "se#cret", "auth": 1}, "server_info": {"url": "source", "port": "80", "timezone": "Europe/Rome"}}),
                          ("/real/se%23cret/", VIDEO), ("/streaming/timeshift.php", VIDEO)]
        threading.Thread(target=self.src.serve_forever, daemon=True).start()
        self.here = example.serve(self.source(), 0, "127.0.0.1", 2, lambda line: None)
        threading.Thread(target=self.here.serve_forever, daemon=True).start()
        for s in (self.src, self.here):
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)

    def source(self):
        return catalog.Xtream(self.at + "/", "real", "se#cret")

    def open(self, path, command="GET", body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.here.server_address[1], timeout=10)
        self.addCleanup(c.close)
        c.request(command, path, body, headers)
        return c, c.getresponse()

    def ask(self, *a, **k):
        c, r = self.open(*a, **k)
        body = r.read().decode()
        c.close()
        self.assertFalse(300 <= r.status < 400)   # a player is never sent to the provider
        return r.status, r.headers, body

    def active(self):
        return self.here.slots.active()

    def api(self, action, **q):
        return json.loads(self.ask(f"/player_api.php?username=me&password=mine&action={action}" + "".join(f"&{k}={v}" for k, v in q.items()))[2])


class Whole(Base):
    """From the player to the provider and back."""

    def test_all_kinds_with_skipping(self):
        for path in ("/movie/{}/9.mkv", "/series/{}/8.mp4", "/timeshift/{}/" + WHEN + "/71.ts"):
            self.assertEqual(self.ask(path.format("a/b"))[::2], (200, VIDEO))
            self.assertEqual([a for a in self.src.asked if ".php" not in a[1]][-1][1], path.format("real/se%23cret"))
            status, head, body = self.ask(path.format("a/b"), Range="bytes=4-6")
            self.assertEqual((status, head["Content-Range"], body), (206, "bytes 4-6/10", "456"))
            self.assertEqual(self.ask(path.format("a/b"), Range="bytes=99-")[0], 416)
            self.assertEqual((lambda r: (r[0], r[1]["Content-Length"], r[2]))(self.ask(path.format("a/b"), "HEAD")), (200, "10", ""))
            time.sleep(LINGER + 1)
            self.assertEqual(self.active(), 0)
        self.assertEqual(self.ask("/streaming/timeshift.php?username=a&password=b&stream=71&start=2026-01-02:03-04&duration=60")[2], VIDEO)

    def test_signing_in_and_lists(self):
        for r in (self.ask("/player_api.php?username=me&password=mine"), self.ask("/player_api.php", "POST", "username=me&password=mine")):
            d = json.loads(r[2])
            self.assertEqual((d["user_info"]["username"], d["server_info"]["url"], d["server_info"]["port"], d["server_info"]["timezone"]),
                             ("me", "127.0.0.1", str(self.here.server_address[1]), "Europe/Rome"))
            self.assertNotIn("cret", r[2])
        self.assertEqual(self.api("get_live_categories"), CATS)
        rows = self.api("get_live_streams")
        self.assertEqual(([r["stream_id"] for r in rows], rows[1]["direct_source"]), ([72, 71, 71], ""))
        self.assertEqual(self.ask("/xmltv.php")[2], "<tv/>")
        self.assertEqual(self.ask("/live/a/b/71.ts")[0], 501)

    def watch_connections(self, body):
        """Serves `body` for movies, and notes whenever a connection is made while another is open."""
        before, both = [], []
        def is_open(c):
            try:
                return not select.select([c], [], [], 0)[0] or bool(c.recv(1, socket.MSG_PEEK))
            except (OSError, ValueError):
                return False
        connect = http.client.HTTPConnection.connect
        def checked(c):
            if c.port == self.src.server_address[1] and threading.current_thread().name != "title":
                time.sleep(.02)
                both.append(sum(is_open(b) for b in before))
            connect(c)
        def serve(h):
            before.append(h.connection)
            body(h)
        self.src.pages[:0] = [("/movie/", serve), ("/seg/", serve)]
        p = unittest.mock.patch("http.client.HTTPConnection.connect", checked)
        p.start()
        self.addCleanup(p.stop)
        return both

    def test_one_movie_is_one_tuner_and_one_connection(self):
        left = threading.Event()
        both = self.watch_connections(endless(left))
        first, r = self.open("/movie/a/b/9.mkv")
        r.read(188)
        for n in range(4):   # skips without closing the one before
            c, x = self.open("/movie/a/b/9.mkv", Range=f"bytes={n}00-")
            x.read(188)
            time.sleep(.3)
            self.assertEqual(self.active(), 1)
        self.assertEqual(self.here.slots.names[0], "Movie: The Film")
        self.assertGreaterEqual(len(both), 5)
        self.assertEqual(max(both), 0)   # never two, not for a moment
        with self.assertRaises((OSError, http.client.HTTPException)):   # the first one was ended
            while r.read(1 << 20):
                pass
            raise OSError
        self.assertEqual(len(x.read(188 * 1000)), 188 * 1000)   # the newest plays on

    def test_a_provider_that_only_sends_is_left_as_well(self):
        """The player skips and leaves its old request open without reading it."""
        sending, most = set(), []
        def body(h):
            time.sleep(.1)
            most.append(still_open(sending))   # who still sends when the next one is here
            sending.add(h)
            h.send_response(200), h.end_headers()
            try:
                while True:
                    h.wfile.write(b"G" * 65536)
            except OSError:
                sending.discard(h)
            h.close_connection = True
        self.src.pages[:0] = [("/movie/", body)]
        old = []
        for n in range(4):
            old.append(self.open("/movie/a/b/9.mkv", Range=f"bytes={n}-"))
            time.sleep(1)   # long enough for every buffer on the way to be full
        self.assertEqual(most, [0] * 4)
        old[-1][0].close(), old[-1][1].close()
        end = time.time() + LINGER + 10
        while time.time() < end and (sending or self.active()):
            time.sleep(.1)
        self.assertEqual((len(sending), self.active()), (0, 0))   # those left open do not keep the tuner

    def test_a_long_pause_ends(self):
        """It keeps its connection open and takes nothing, as with the TV turned off."""
        sending = set()
        def body(h):
            sending.add(h)
            h.send_response(200), h.end_headers()
            try:
                while True:
                    h.wfile.write(b"G" * 65536)
            except OSError:
                sending.discard(h)
            h.close_connection = True
        self.src.pages[:0] = [("/movie/", body)]
        with unittest.mock.patch("xcstream.passthrough.PAUSED", 3):
            c, r = self.open("/movie/a/b/9.mkv")
            for _ in range(10):   # it takes something, with breaks: that is no pause. Systems keep some MB on the way
                r.read(8 << 20)
                time.sleep(.6)
            self.assertEqual((len(sending), self.active()), (1, 1))
            time.sleep(3 + LINGER + 2)
            self.assertEqual((len(sending), self.active()), (0, 0))
            again, r = self.open("/movie/a/b/9.mkv", Range="bytes=5-")   # and goes on when it is asked again
            self.assertEqual(len(r.read(1000)), 1000)
            again.close(), c.close()

    def test_impatient_players_at_random(self):
        """Some leave, some skip, some keep an old request open. Worth running on Linux, which is where this failed."""
        sending, most, lock, end = {}, [], threading.Lock(), time.time() + 8   # who sends each title
        def body(h):
            item = h.path.split("/")[-1]
            time.sleep(.05)   # the end of the one before needs a moment to arrive
            with lock:
                most.append(still_open(sending.setdefault(item, set())))
                sending[item].add(h)
            try:
                h.send_response(200), h.end_headers()
                for _ in range(random.choice((2, 20, 4000))):
                    h.wfile.write(b"G" * 65536)
            except OSError:
                pass
            with lock:
                sending[item].discard(h)
            h.close_connection = True
        self.src.pages[:0] = [("/movie/", body)]
        def player():
            kept = []
            while time.time() < end:
                try:
                    c, r = self.open(f"/movie/a/b/{random.randint(1, 2)}.mkv")
                    r.read(random.choice((100, 10 ** 6)))
                    if random.random() < .4:
                        kept.append((c, r))
                    else:
                        r.close(), c.close()
                except (OSError, http.client.HTTPException):
                    pass
                time.sleep(random.random() * .2)
            [(r.close(), c.close()) for c, r in kept]
        t = [threading.Thread(target=player) for _ in range(6)]
        [x.start() for x in t], [x.join() for x in t]
        time.sleep(LINGER + 2)
        self.assertGreater(len(most), 10)
        self.assertEqual((max(most), sum(map(len, sending.values())), self.active()), (0, 0, 0))

    def test_the_turn(self):
        """In the order they came, each with its full time, and the next one only after the last is closed."""
        class C:
            gone, pushed = False, False
            def push(self):
                self.pushed = True
        turn, order, c = tunercount.Turn(), [], [C() for _ in range(4)]
        turn.take(c[0], 1)
        def wait(n):
            turn.take(c[n], .5, True)
            order.append((n, c[n - 1].pushed, time.time()))
            time.sleep(.3)
            if n < 3:
                turn.done(c[n])
        t = [threading.Thread(target=wait, args=(n,)) for n in (1, 2, 3)]
        for x in t:
            x.start(), time.sleep(.05)
        time.sleep(.6)
        self.assertEqual((order, c[0].pushed), ([], True))   # told to end, but not closed yet
        turn.done(c[0])
        [x.join() for x in t]
        self.assertEqual([o[:2] for o in order], [(1, True), (2, False), (3, False)])   # the others ended by themselves

    def test_reading_the_list_again_does_not_cut_a_piece(self):
        def slow(h):
            h.send_response(200), h.send_header("Content-Length", "2000"), h.end_headers()
            h.wfile.write(b"x" * 1000), time.sleep(1), h.wfile.write(b"x" * 1000)
        both = self.watch_connections(slow)
        self.src.pages[:0] = [("9.m3u8", "#EXTM3U\n#EXTINF:6,\n/seg/1.ts\n")]
        piece, got = re.findall(r"(?m)^http://[^/]+(\S+)", self.ask("/movie/a/b/9.m3u8")[2])[0], []
        t = threading.Thread(target=lambda: got.append(len(self.ask(piece)[2])))
        t.start(), time.sleep(.2)
        self.assertIn("#EXTM3U", self.ask("/movie/a/b/9.m3u8")[2])
        t.join()
        self.assertEqual((got, max(both)), ([2000], 0))

    def test_many_requests_at_the_same_moment(self):
        both = self.watch_connections(endless(threading.Event()))
        def one(n):
            try:
                self.open("/movie/a/b/9.mkv", Range=f"bytes={n}-")[1].read(1880)
            except (OSError, http.client.HTTPException):
                pass
        t = [threading.Thread(target=one, args=(n,)) for n in range(8)]
        [x.start() for x in t], [x.join() for x in t]
        self.assertEqual((max(both), self.active()), (0, 1))

    def test_a_player_that_fights_itself_has_to_wait(self):
        both = self.watch_connections(endless(threading.Event()))
        begin = time.time()
        got = [self.open("/movie/a/b/9.mkv") for _ in range(tunercount.FIGHTS + 2)]
        self.assertEqual([r.status for _, r in got], [200] * len(got))   # none refused, but not faster than FIGHTS in FIGHTING seconds
        self.assertGreater(time.time() - begin, tunercount.FIGHTING - 1)
        self.assertEqual(max(both), 0)

    def test_many_skips_at_once_do_not_all_go_to_the_provider(self):
        both, got = self.watch_connections(endless(threading.Event())), []
        first = self.open("/movie/a/b/9.mkv")
        first[1].read(188)
        def skip(n):
            r = self.open("/movie/a/b/9.mkv", Range=f"bytes={n}-")[1]
            got.append((n, r.status, r.headers["XCstream-Reason"]))
        t = [threading.Thread(target=skip, args=(n,)) for n in range(1, 9)]
        with unittest.mock.patch.object(tunercount, "FILE_TURN", 3):   # so that all are there in time, on a slow computer too
            for x in t:
                x.start(), time.sleep(.02)
            [x.join() for x in t]
        self.assertEqual(dict((n, s) for n, s, _ in got)[8], 200)   # the newest plays
        self.assertLessEqual(len(both), 4)
        self.assertEqual({r for _, s, r in got if s == 503}, {"newer-request"})

    def test_skipping_in_catch_up_is_one_tuner_and_one_connection(self):
        """By asking for another time on the same channel, with the old request still open."""
        sending, most = set(), []
        def body(h):
            time.sleep(.05)
            most.append(still_open(sending))
            sending.add(h)
            h.send_response(200), h.end_headers()
            try:
                while True:
                    h.wfile.write(b"G" * 65536)
            except OSError:
                sending.discard(h)
            h.close_connection = True
        self.src.pages[:0] = [("/timeshift/", body)]
        for minute in (10, 20, 30):
            self.open(f"/timeshift/a/b/60/2026-01-02:03-{minute}/71.ts")[1].read(188)
            time.sleep(.5)
            self.assertEqual(self.active(), 1)
        self.assertEqual(most, [0, 0, 0])
        self.assertRegex(self.here.slots.names[0], r"Catch-up: One, \w{3} \d\d:30")   # and the row has the new time

    def test_a_player_that_asks_for_the_next_piece_before_it_reads_this_one(self):
        """As FFmpeg does, with pieces that are larger than every buffer on the way."""
        size, both = 12 << 20, self.watch_connections(lambda h: (h.send_response(200), h.send_header("Content-Length", str(12 << 20)), h.end_headers(), h.wfile.write(b"x" * (12 << 20))))
        self.src.pages[:0] = [("9.m3u8", "#EXTM3U\n" + "".join(f"#EXTINF:6,\n/seg/{n}.ts\n" for n in range(4)))]
        pieces = re.findall(r"(?m)^http://[^/]+(\S+)", self.ask("/movie/a/b/9.m3u8")[2])
        begin, open_ones = time.time(), [self.open(p)[1] for p in pieces]   # the answer to each, before any is read
        self.assertLess(time.time() - begin, 5)
        self.assertEqual([len(r.read()) for r in open_ones], [size] * 4)
        self.assertEqual((max(both), self.active()), (0, 1))

    def test_pieces_wait_for_each_other(self):
        def slow(h):
            h.send_response(200), h.send_header("Content-Length", "2000"), h.end_headers()
            for _ in range(2):
                h.wfile.write(b"x" * 1000), time.sleep(.1)
        both = self.watch_connections(slow)
        self.src.pages[:0] = [("9.m3u8", "#EXTM3U\n" + "".join(f"#EXTINF:6,\n/seg/{n}.ts\n" for n in range(6)))]
        pieces = re.findall(r"(?m)^http://[^/]+(\S+)", self.ask("/movie/a/b/9.m3u8")[2])
        got = []
        t = [threading.Thread(target=lambda p=p: got.append(len(self.ask(p)[2]))) for p in pieces]
        [x.start() for x in t], [x.join() for x in t]
        self.assertEqual((got, max(both), self.active()), ([2000] * 6, 0, 1))   # all of them whole

    def test_the_last_tuner_and_after_it(self):
        left = threading.Event()
        self.src.pages[:0] = [("/movie/", endless(left))]
        open_ones = [self.open(f"/movie/a/b/{n}.mkv") for n in (9, 10)]
        [r.read(188) for _, r in open_ones]
        self.assertEqual(self.active(), 2)
        status, head, _ = self.ask("/movie/a/b/11.mkv")
        self.assertEqual((status, head["XCstream-Reason"]), (503, "tuner-capacity"))
        self.assertFalse([a for a in self.src.asked if "/11.mkv" in a[1]])   # the provider was not asked
        for c, x in open_ones:
            x.close(), c.close()
        self.assertTrue(left.wait(3))   # the provider is left at once
        time.sleep(LINGER + 1.5)
        self.assertEqual(self.active(), 0)

    def test_a_list_never_has_two_connections(self):
        before, both = [], []
        def is_open(c):
            try:
                return not select.select([c], [], [], 0)[0] or bool(c.recv(1, socket.MSG_PEEK))
            except (OSError, ValueError):
                return False
        def slow(h):
            before.append(h.connection)
            d = b"#EXTM3U\n#EXTINF:6,\n1.ts\n" + b"#" * 300000
            h.send_response(206 if h.headers.get("Range") else 200)
            h.send_header("Content-Range", f"bytes 0-{len(d) - 1}/{len(d)}"), h.send_header("Content-Length", str(len(d))), h.end_headers()
            try:
                h.wfile.write(d[:100]), time.sleep(.2), h.wfile.write(d[100:])
                time.sleep(.5)
            except OSError:
                pass
            h.close_connection = True
        connect = http.client.HTTPConnection.connect
        def checked(c):
            if c.port == self.src.server_address[1] and threading.current_thread().name != "title":
                time.sleep(.05)
                both.append(any(is_open(b) for b in before))   # the one before has to be closed when the next one is made
            connect(c)
        self.src.pages[:0] = [("/movie/", slow)]
        for _ in range(3):
            with unittest.mock.patch("http.client.HTTPConnection.connect", checked):
                self.assertIn("/piece/", self.ask("/movie/a/b/9.m3u8", Range="bytes=0-")[2])
        self.assertNotIn(True, both)

    def test_a_list_that_comes_in_drops_or_in_part(self):
        def drops(h):
            h.send_response(200), h.end_headers()
            for d in (b"#EX", b"TM3U\n#EXTINF:6,\nmy part.ts\n"):
                h.wfile.write(d), h.wfile.flush(), time.sleep(.2)
            h.close_connection = True
        self.src.pages[:0] = [("/movie/real/se%23cret/9.m3u8", drops), ("/movie/real/se%23cret/8.m3u8", "#EXTM3U\n#EXTINF:6,\n\u00e9 1.ts?a=b c\n"), ("my%20part.ts", "piece"), ("%C3%A9%201.ts?a=b%20c", "piece")]
        for n in (9, 8):   # and names with a space or an accent
            address = urlsplit(self.ask(f"/movie/a/b/{n}.m3u8")[2].split("\n")[2])
            self.assertEqual(self.ask(address.path + ("?" + address.query if address.query else ""))[2], "piece")
        size = self.ask("/movie/a/b/8.m3u8", Range="bytes=0-1")[1]["Content-Range"].split("/")[1]
        self.assertEqual(int(size), len(self.ask("/movie/a/b/8.m3u8")[2]))   # the size of our list, not of the provider's

    def test_a_video_that_is_named_like_a_list(self):
        """Skipping in it works, and never fetches all of it."""
        sent, size = [0], 0
        def video(h):
            m = re.match(r"bytes=(\d+)-(\d*)", h.headers.get("Range") or "bytes=0-")
            a, b = int(m[1]), min(int(m[2] or size - 1), size - 1)
            h.send_response(206 if h.headers.get("Range") else 200), h.send_header("Content-Range", f"bytes {a}-{b}/{size}"), h.send_header("Content-Length", str(b - a + 1)), h.end_headers()
            h.wfile.write(b"x" * (b - a + 1))
            sent[0] += b - a + 1
        self.src.pages[:0] = [("/timeshift/", video)]
        for size, most in ((30 << 20, 3000), (1 << 20, 3 << 20)):
            sent[0] = 0
            status, head, body = self.ask(f"/timeshift/a/b/{WHEN}/71.m3u8", Range="bytes=1000-2999")
            self.assertEqual((status, head["Content-Range"], len(body)), (206, f"bytes 1000-2999/{size}", 2000))
            self.assertLess(sent[0], most)

    def test_a_login_in_every_spelling(self):
        x = catalog.Xtream("http://p", "a@b c", "p/w+\u00e9")
        for there in ("http://o/a@b%20c/p%2fw+%c3%a9/1.ts", "http://o/a%40b+c/p%2Fw%2B\u00e9/1.ts", "http://o/x?password=p%2fw%2b%C3%a9&username=a%40b+c"):
            self.assertEqual(len(re.findall("-(?:login|user|word)-", x.hide(there))), 2, there)
            self.assertFalse(re.findall("-(?:login|user|word)-", x.show(x.hide(there))))

    def test_the_login_stays_here(self):
        x = self.source()
        for there in ("http://other:8/movie/real/se%23cret/1.ts", x.server + "/real/se%23cret/1.ts?a=1", "http://other/x.ts?username=real&password=se%23cret&t=1", "http://other/x.ts?t=1&password=se%23cret&username=real"):
            self.assertNotIn("cret", x.hide(there))
            self.assertEqual(x.show(x.hide(there)), there)
        self.src.pages[:0] = [("get_vod_info", {"movie_data": {"direct_source": "http://p/real/se#cret/1", "name": "x"}}), ("get_series_info", {"episodes": {"1": [{"id": 1, "direct_source": "http://p/real/se#cret/1"}]}})]
        for a in ("get_vod_info", "get_series_info"):
            self.assertNotIn("cret", json.dumps(self.api(a)))

    def test_the_login_in_errors_and_other_answers(self):
        def page(h):
            d = f"<p>{h.path} was not found".encode()
            h.send_response(404), h.send_header("Content-Length", str(len(d))), h.end_headers(), h.wfile.write(d)
        self.src.pages[:0] = [("/movie/", page), ("get_account_info", {"user_info": {"username": "real", "password": "se#cret"}})]
        self.assertEqual(self.ask("/movie/a/b/9.mkv")[::2], (404, ""))
        self.assertNotIn("cret", json.dumps(self.api("get_account_info")))
        x = self.source()
        for there in ("http://o/hls/real/se%23cret", "http://o/x.ts?user=real&pass=se%23cret&t=1", "http://o/real/se%23cret?a=1", "http://real:se%23cret@o/1.ts", "http://o/1.ts?auth=real:se%23cret&b=1", "http://o/real/se%23cret.m3u8"):
            self.assertNotIn("cret", x.hide(there))
            self.assertEqual(x.show(x.hide(there)), there)
        self.src.pages[:0] = [("/movie/", "#EXTM3U\n#EXT-X-THING:http://o/real/se%23cret/1,x\n#EXTINF:6,\n1.ts\n")]
        self.assertNotIn("cret", self.ask("/movie/a/b/9.m3u8")[2])

    def test_the_name_of_a_movie_is_known_from_the_list(self):
        self.src.pages[:0] = [("get_vod_streams", [{"stream_id": 9, "name": "From the List"}, None])]
        with tempfile.TemporaryDirectory() as d:
            x = catalog.Xtream(self.at, "real", "se#cret", d + "/names.json")
            x.answer({"action": "get_vod_streams"}, "h", 1)
            self.assertEqual(x.name_of("movie", "9"), "The Film")   # a list with a hole in it: asked for
            self.src.pages[:0] = [("get_vod_streams", [{"stream_id": 9, "name": "From the List"}])]
            x.answer({"action": "get_vod_streams"}, "h", 1)
            before = len(self.src.asked)
            self.assertEqual([y.title("movie", "9") for y in (x, catalog.Xtream(self.at, "real", "se#cret", d + "/names.json"))], ["From the List"] * 2)
            self.assertEqual(len(self.src.asked), before)

    def test_hundreds_of_small_parts_are_one_request(self):
        data = bytes(random.Random(1).randbytes(5 << 20)) if hasattr(random.Random, "randbytes") else os.urandom(5 << 20)
        asked, sending = [], set()
        def body(h):
            time.sleep(.02)
            asked.append((h.headers.get("Range"), still_open(sending)))
            sending.add(h)
            a = int(re.match(r"bytes=(\d+)-", h.headers["Range"])[1])
            h.send_response(206), h.send_header("Content-Range", f"bytes {a}-{len(data) - 1}/{len(data)}"), h.send_header("Content-Length", str(len(data) - a)), h.end_headers()
            try:
                h.wfile.write(data[a:])
            except OSError:
                pass
            sending.discard(h)
            h.close_connection = True
        self.src.pages[:0] = [("/movie/", body)]
        def part(a, b):
            c, r = self.open("/movie/a/b/9.mkv", Range=f"bytes={a}-{b}")
            self.assertEqual((r.status, r.headers["Content-Range"]), (206, f"bytes {a}-{min(b, len(data) - 1)}/{len(data)}"))
            got = r.read()
            c.close()
            self.assertEqual(got, data[a:b + 1])
        for a in range(0, 3 << 20, 65536):
            part(a, a + 65535)
        self.assertEqual(len(asked), 1)   # 48 parts
        part((3 << 20) + 5000, (3 << 20) + 9000)   # a little further on: still the same
        self.assertEqual(len(asked), 1)
        part(100, 200)                             # back: another one, and the one before is closed
        part(len(data) - 50, len(data) + 50)       # the end, and more than there is
        self.assertEqual(len(asked), 3)
        self.assertEqual([n for _, n in asked], [0, 0, 0])
        part(0, 1)
        until = time.time() + tunercount.KEPT + 5
        while sending and time.time() < until:   # not kept for long, and the tuner a little longer
            time.sleep(.02)
        self.assertEqual((len(sending), self.active()), (0, 1))
        part(0, 1)
        until = time.time() + 1   # the request can still be ending, and is not let go of before that. Less than KEPT
        while (sending or self.active()) and time.time() < until:
            self.here.RequestHandlerClass.count.let_go("127.0.0.1")
            time.sleep(.05)
        self.assertEqual((len(sending), self.active()), (0, 0))   # closed when the tuner is given back

    def file_server(self, data, pace=0, most=None):
        """Serves `data` for movies as a file, no more than `most` bytes in one answer. Returns what was asked."""
        asked, sending = [], set()
        def body(h):
            time.sleep(.02)
            m = re.match(r"bytes=(\d+)-(\d*)", h.headers.get("Range") or "")
            a = int(m[1]) if m else 0
            b = min(int(m[2]) if m and m[2] else len(data) - 1, len(data) - 1, a + (most or len(data)) - 1)
            asked.append((h.headers.get("Range"), still_open(sending)))
            sending.add(h)
            h.send_response(206 if m else 200)
            if m:
                h.send_header("Content-Range", f"bytes {a}-{b}/{len(data)}")
            h.send_header("Content-Length", str(b - a + 1)), h.end_headers()
            try:
                for at in range(a, b + 1, 65536):
                    time.sleep(pace)
                    h.wfile.write(data[at:min(at + 65536, b + 1)])
            except OSError:
                pass
            sending.discard(h)
            h.close_connection = True
        self.src.pages[:0] = [("/movie/", body), ("/seg/", body)]
        return asked

    def test_small_parts_side_by_side(self):
        data = os.urandom(6 << 20)
        asked, got = self.file_server(data, .005), {}
        parts = list(range(0, len(data), 1 << 19))
        def player():
            while parts:
                a = parts.pop(0)
                got[a] = self.open("/movie/a/b/9.mkv", Range=f"bytes={a}-{a + (1 << 19) - 1}")[1].read()
        t = [threading.Thread(target=player) for _ in range(3)]
        [x.start() for x in t], [x.join() for x in t]
        self.assertEqual(b"".join(got[a] for a in sorted(got)), data)
        self.assertLessEqual(len(asked), 6)
        self.assertEqual(max(n for _, n in asked), 0)

    def test_a_provider_that_ends_in_the_middle(self):
        data = os.urandom(3 << 20)
        asked = self.file_server(data, most=1 << 20)
        for a in range(0, len(data), 100000):
            c, r = self.open("/movie/a/b/9.mkv", Range=f"bytes={a}-{a + 99999}")
            self.assertEqual(r.read(), data[a:a + 100000])
            c.close()
        self.assertEqual((len(asked), max(n for _, n in asked)), (3, 0))
        self.assertEqual(self.ask("/movie/a/b/9.mkv", Range=f"bytes={len(data) + 50}-{len(data) + 90}")[0] in (206, 416), True)

    def test_a_part_after_the_end(self):
        self.ask("/movie/a/b/9.mkv", Range="bytes=4-6")
        for part in ("bytes=10-12", "bytes=60-80"):
            self.assertEqual(self.ask("/movie/a/b/9.mkv", Range=part)[0], 416)

    def test_a_slow_piece_is_not_cut(self):
        """It takes longer than PIECE_TURN, but it comes. And one that is larger than AHEAD, with the next one wanted."""
        data = os.urandom(2 << 20)
        with unittest.mock.patch.object(tunercount, "PIECE_TURN", 1.5), unittest.mock.patch.object(passthrough, "AHEAD", 1 << 19):
            asked = self.file_server(data, .1)   # 3.2 seconds
            self.src.pages[:0] = [("9.m3u8", "#EXTM3U\n#EXTINF:6,\n/seg/1.ts\n#EXTINF:6,\n/seg/2.ts\n")]
            pieces = re.findall(r"(?m)^http://[^/]+(\S+)", self.ask("/movie/a/b/9.m3u8")[2])
            both = [self.open(p)[1] for p in pieces]   # the second is asked for before the first is read
            self.assertEqual([r.read() == data for r in both], [True, True])
            self.assertEqual([n for _, n in asked], [0, 0])

    def test_what_only_begins_like_a_page(self):
        """An encrypted piece can begin with any bytes. And PHP says text/html about video when nobody tells it otherwise."""
        piece = b"<wSn" + bytes(range(256)) * 20
        def body(h):
            m = re.match(r"bytes=(\d+)-", h.headers.get("Range") or "")
            a = int(m[1]) if m else 0
            h.send_response(206 if m else 200), h.send_header("Content-Type", "text/html")
            if m:
                h.send_header("Content-Range", f"bytes {a}-{len(piece) - 1}/{len(piece)}")
            h.send_header("Content-Length", str(len(piece) - a)), h.end_headers(), h.wfile.write(piece[a:])
        self.src.pages[:0] = [("/movie/", body)]
        for part in ({}, {"Range": "bytes=0-"}, {"Range": "bytes=1000-"}, {"Range": "bytes=1000-1999"}):
            c, r = self.open("/movie/a/b/9.mkv", **part)
            a, _, b = part.get("Range", "bytes=0-")[6:].partition("-")
            self.assertEqual(r.read(), piece[int(a):int(b or len(piece)) + 1])
            c.close()

    def test_small_parts_from_a_provider_that_is_slow_to_answer(self):
        data = os.urandom(4 << 20)
        asked, got, serve = self.file_server(data), {}, self.src.pages[0][1]
        self.src.pages[:0] = [("/movie/", lambda h: (time.sleep(.8), serve(h)))]
        parts = list(range(0, len(data), 1 << 19))
        def player():
            while parts:
                a = parts.pop(0)
                got[a] = self.open("/movie/a/b/9.mkv", Range=f"bytes={a}-{a + (1 << 19) - 1}")[1].read()
        t = [threading.Thread(target=player) for _ in range(4)]
        [x.start() for x in t], [x.join() for x in t]
        self.assertEqual(b"".join(got[a] for a in sorted(got)), data)
        self.assertLessEqual(len(asked), 4)

    def test_a_skip_does_not_wait_for_a_small_part(self):
        data = os.urandom(4 << 20)
        self.file_server(data, .1)   # 6 seconds for all of it
        slow = self.open("/movie/a/b/9.mkv", Range="bytes=0-4000000")[1]
        reader = threading.Thread(target=self.quiet, args=(slow.read,))
        reader.start(), time.sleep(.5)
        begin = time.time()
        self.assertEqual(self.open("/movie/a/b/9.mkv", Range="bytes=3000000-")[1].read(1000), data[3000000:3001000])
        self.assertLess(time.time() - begin, 2)
        reader.join()

    def quiet(self, f):
        try:
            f()
        except (OSError, http.client.HTTPException):
            pass

    def test_a_provider_that_ends_all_the_time(self):
        data = os.urandom(1 << 20)
        self.file_server(data, most=100000)
        for a in range(0, len(data), 1 << 18):
            self.assertEqual(self.open("/movie/a/b/9.mkv", Range=f"bytes={a}-{a + (1 << 18) - 1}")[1].read(), data[a:a + (1 << 18)])

    def test_a_page_is_no_video(self):
        for page in ("<html>/movie/real/se%23cret/9.mkv", "\n<!DOCTYPE html><p>real", '{"user_info": {"password": "se#cret"}}'):
            self.src.pages[:0] = [("/movie/", page)]
            self.assertEqual(self.ask("/movie/a/b/9.mkv")[::2], (502, ""))
            self.assertEqual(self.ask("/movie/a/b/9.mkv", Range="bytes=0-5")[::2], (502, ""))
        self.src.pages[:0] = [("/movie/", "<html>gr\u00fc\u00dfe /movie/real/se%23cret")]
        self.assertEqual(self.ask("/movie/a/b/9.mkv")[::2], (502, ""))

    def test_a_redirect_with_an_accent(self):
        self.src.pages[:0] = [("/movie/", lambda h: (h.send_response(302), h.wfile.write("".encode()), h._headers_buffer.append("Location: /cdn/Am\u00e9lie.mkv\r\nContent-Length: 0\r\n".encode()), h.end_headers())), ("/cdn/Am%C3%A9lie.mkv", VIDEO)]
        self.assertEqual(self.ask("/movie/a/b/9.mkv")[2], VIDEO)

    def test_a_whole_list_is_not_asked_for_twice(self):
        self.src.pages[:0] = [("/movie/", "#EXTM3U\n#EXTINF:6,\n1.ts\n")]
        self.assertIn("/piece/", self.ask("/movie/a/b/9.m3u8", Range="bytes=0-")[2])
        self.assertEqual(sum("/movie/" in a[1] for a in self.src.asked), 1)

    def test_channels_without_groups(self):
        for page in ("null", " ", "false"):
            self.src.pages[:0] = [("get_live_categories", page)]
            self.assertEqual([r["name"] for r in catalog.playlist(self.ask("/playlist.m3u")[2])], ["Two", "One"])

    def test_a_login_in_front_of_the_host(self):
        self.src.pages[:0] = [("/x/", VIDEO), ("/movie/", lambda h: h.no(302, ("Location", self.at.replace("//", "//me:p%40w@") + "/x/1.ts")))]
        self.assertEqual(self.ask("/movie/a/b/9.mkv")[2], VIDEO)
        self.assertEqual(self.src.asked[-1][2].get("Authorization") or [a[2].get("Authorization") for a in self.src.asked if a[1] == "/x/1.ts"][0], "Basic bWU6cEB3")
        self.assertEqual(catalog.read(self.at.replace("//", "//me:p%40w@") + "/x/1.ts").decode(), VIDEO)

    def test_where_a_login_in_front_of_the_host_goes(self):
        other = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        other.asked, other.pages = [], [("/y/", VIDEO)]
        threading.Thread(target=other.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (other.shutdown(), other.server_close()))
        there, me = f"http://127.0.0.1:{other.server_address[1]}/y/1.ts", self.at.replace("//", "//me:pw@")
        self.src.pages[:0] = [("/x/a", lambda h: h.no(302, ("Location", self.at + "/x/b"))), ("/x/b", lambda h: h.no(302, ("Location", there))), ("/movie/", lambda h: h.no(302, ("Location", me + "/x/a")))]
        self.assertEqual((self.ask("/movie/a/b/9.mkv")[2], catalog.read(me + "/x/a").decode()), (VIDEO, VIDEO))
        self.assertEqual([a[2].get("Authorization") for a in self.src.asked if "/x/" in a[1]], ["Basic bWU6cHc="] * 4)   # kept at the same server
        self.assertEqual([a[2].get("Authorization") for a in other.asked], [None, None])                                    # and not given to another

    def test_a_provider_without_parts(self):
        """It gives all of it whatever is asked for. It is asked twice once, and then not again."""
        self.src.pages[:0] = [("/movie/", lambda h: (h.send_response(200), h.send_header("Content-Length", "10"), h.end_headers(), h.wfile.write(VIDEO.encode())))]
        for _ in range(3):
            self.assertEqual(self.ask("/movie/a/b/77.mkv", Range="bytes=0-5")[2], VIDEO)
        self.assertEqual(sum("/movie/" in a[1] for a in self.src.asked), 4)

    def test_one_bad_answer_does_not_undo_the_small_parts(self):
        data = os.urandom(2 << 20)
        asked, serve = self.file_server(data), self.src.pages[0][1]
        bad = [1]
        self.src.pages[:0] = [("/movie/", lambda h: (h.send_response(200), h.send_header("Content-Length", "4"), h.end_headers(), h.wfile.write(b"busy")) if bad and bad.pop() else serve(h))]
        self.open("/movie/a/b/9.mkv", Range="bytes=0-65535")[1].read()
        for a in range(65536, len(data), 65536):
            self.assertEqual(self.open("/movie/a/b/9.mkv", Range=f"bytes={a}-{a + 65535}")[1].read(), data[a:a + 65536])
        self.assertLessEqual(len(asked), 3)

    def test_names_and_marks_that_are_not_right(self):
        self.src.pages[:0] = [("get_live_streams", lambda h: (h.send_response(200), h.end_headers(), h.wfile.write(b'\xef\xbb\xbf[{"stream_id": 5, "name": "News \\ud83d"}]'), setattr(h, "close_connection", True)))]
        self.assertEqual([r["name"] for r in catalog.playlist(self.ask("/playlist.m3u")[2])], ["News ?"])

    def test_a_show_that_is_not_in_the_guide(self):
        self.src.pages[:0] = [("xmltv.php", "<tv></tv>")]
        s, before = self.source(), len(self.src.asked)
        for minute in range(10, 16):
            self.assertRegex(s.title("catch-up", f"71 2026-01-02:03-{minute}"), r"^One, ")
        self.assertEqual(sum("xmltv" in a[1] for a in self.src.asked[before:]), 1)

    def test_a_large_list_for_a_slow_player(self):
        with unittest.mock.patch.object(self.here.RequestHandlerClass, "timeout", 1):
            self.src.pages[:0] = [("get_vod_streams", "[" + " " * (12 << 20) + "]")]
            c, r = self.open("/player_api.php?username=a&password=b&action=get_vod_streams")
            size = 0
            while data := r.read(1 << 20):
                size += len(data)
                time.sleep(.3)   # 4 seconds in all
            self.assertEqual(size, (12 << 20) + 2)

    def test_a_show_is_looked_up_once(self):
        self.src.pages[:0] = [("xmltv.php", '<tv><programme start="20260102000000 +0000" stop="20260102060000 +0000" channel="a,b"><title>Long</title></programme></tv>')]
        s, before = self.source(), len(self.src.asked)
        for minute in range(10, 16):
            self.assertIn("Long, ", s.title("catch-up", f"71 2026-01-02:03-{minute}"))
        self.assertEqual(sum("xmltv" in a[1] for a in self.src.asked[before:]), 1)

    def test_odd_answers_of_a_provider(self):
        self.src.pages[:0] = [("get_series_info", {"info": None, "episodes": [{"id": 1, "episode_num": "1-2", "title": "A"}, None, [{"id": 2, "season": "1.0", "episode_num": None}]]}),
                              ("get_live_streams", {"0": {"stream_id": 5, "name": None, "tv_archive": 1, "tv_archive_duration": "7.0"}, "1": None, "2": {"name": "no number"}})]
        self.assertEqual(len(self.api("get_series_info")["episodes"]), 3)
        self.assertIn('catchup-days="7"', self.ask("/playlist.m3u")[2])
        self.src.pages[:0] = [("player_api.php", {"user_info": None, "server_info": []})]
        self.assertEqual(json.loads(self.ask("/player_api.php?username=me&password=x")[2])["user_info"]["username"], "me")
        self.src.pages[:0] = [("player_api.php", {"user_info": {"auth": 0}})]
        self.src.pages[:0] = [("get_live_streams", {"error": "blocked"})]
        self.assertEqual(self.ask("/playlist.m3u")[0], 502)
        self.src.pages.pop(0)
        self.src.pages[:0] = [("get_live_streams", {"user_info": {"auth": 0}})]
        self.assertRaises(ValueError, lambda: list(self.source().channels()))   # refused is not the same as no channels

    def test_head_on_live(self):
        status, head, _ = self.ask("/live/a/b/71.ts", "HEAD")
        self.assertEqual((status, head["Content-Type"], head["Content-Length"]), (200, "video/mp2t", None))

    def test_an_episode_has_its_name(self):
        self.ask("/player_api.php?username=a&password=b&action=get_series_info&series_id=1")
        self.ask("/series/a/b/6.mp4")
        time.sleep(.3)
        self.assertIn("Episode: A Show - S01E03 - Second", self.here.slots.names)
        self.ask(f"/timeshift/a/b/{WHEN}/72.ts")
        time.sleep(.3)
        self.assertRegex(" ".join(n or "" for n in self.here.slots.names), r"Catch-up: Two, \w{3} \d\d:\d\d")

    def test_a_catch_up_row_has_the_name_of_the_show(self):
        show = lambda c, a, b, t: f'<programme start="2026010{a}" stop="2026010{b}" channel="{c}"><title lang="en">{t}</title><desc>x</desc></programme>'
        guide = ("<tv>" + show("b", "2020000 +0000", "2040000 +0000", "Wrong channel") * 9000 + show("a,b", "bad", "2030000 +0000", "No time") + show("a,b", "2010000 +0000", "2020400 +0000", "Before")
                 + show("a,b", "2030000 +0100", "2050000 +0100", "Law &amp; Order") + "</tv>")
        for packed in (guide, lambda h: (h.send_response(200), h.end_headers(), h.wfile.write(gzip.compress(guide.encode())), setattr(h, "close_connection", True))):
            self.src.pages[:0] = [("xmltv.php", packed)]
            s, before = self.source(), len(self.src.asked)
            for _ in range(3):   # the provider is in Rome, so 03:04 there is 02:04 UTC
                self.assertRegex(s.title("catch-up", "71 2026-01-02:03-04"), r"^Law & Order, \w{3} \d\d:\d\d \(One\)$")
            self.assertEqual(sum("xmltv" in a[1] for a in self.src.asked[before:]), 1)   # looked up once
        self.ask(f"/timeshift/a/b/{WHEN}/71.ts")
        time.sleep(1)
        self.assertRegex(" ".join(n or "" for n in self.here.slots.names), r"Catch-up: Law & Order, ")

    def test_every_place_a_guide_can_be_cut(self):
        """Times without seconds too, and the first show of the guide."""
        at = datetime.datetime(2026, 1, 2, 18, 4, tzinfo=datetime.timezone.utc)
        show = '<programme start="202601021800" stop="202601021830" channel="a"><title>Right</title></programme><programme start="202601021830" stop="202601021900" channel="a"><title>Wrong</title></programme></tv>'
        with tempfile.TemporaryDirectory() as d:
            for n in range((1 << 20) - 115, (1 << 20) + 5):
                with open(d + "/g.xml", "w") as f:
                    f.write(" " * n + show)
                self.assertEqual(catalog.show_at(d + "/g.xml", "a", at), "Right", n)

    def test_a_guide_in_a_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".xml") as f:
            f.write('<tv><programme start="20260102000000" stop="20260103000000" channel="Bob\'s &amp; Co"><title>All Day</title></programme></tv>'), f.flush()
            self.assertEqual(catalog.show_at(f.name, "Bob's & Co", datetime.datetime(2026, 1, 2, 5, tzinfo=datetime.timezone.utc)), "All Day")

    def test_two_players_on_one_live_channel_ask_xcstream_once(self):
        left = threading.Event()
        self.src.pages[:0] = [("/watch/xc-71", endless(left))]
        self.here.RequestHandlerClass.xcstream = self.at
        a, r = self.open("/live/a/b/71.ts")
        r.read(188 * 100)
        b, r2 = self.open("/a/b/71")
        r2.read(188 * 100)
        self.assertEqual(sum("/watch/" in x[1] for x in self.src.asked), 1)
        r.close(), a.close()
        r2.read(188 * 100000)   # the other goes on
        self.assertFalse(left.is_set())
        r2.close(), b.close()
        self.assertTrue(left.wait(3))   # the last one left

    def test_the_names_of_episodes_outlast_a_restart(self):
        with tempfile.TemporaryDirectory() as d:
            one, two = (lambda: catalog.Xtream(self.at, "real", "se#cret", d + "/names.json")), None
            one().answer({"action": "get_series_info", "series_id": "1"}, "h", 1)
            two = one()
            self.assertEqual(two.title("episode", "6"), "A Show - S01E03 - Second")
            self.assertEqual(os.listdir(d), ["names.json"])

    def test_the_playlist_has_names_and_the_providers_order(self):
        here = f"http://127.0.0.1:{self.here.server_address[1]}"
        want = f"""#EXTM3U url-tvg="{here}/xmltv.php"
#EXTINF:-1 tvg-chno="1" group-title="Locals",Two
{here}/live/xcstream/xcstream/72.ts
#EXTINF:-1 tvg-id="a,b" tvg-logo="http://l/1.png" tvg-chno="2" group-title="The  Best , ever" catchup="xc" catchup-days="3",One
{here}/live/xcstream/xcstream/71.ts
"""
        self.assertEqual(self.ask("/playlist.m3u")[2], want)
        self.assertEqual(self.ask("/get.php?username=a&password=b&type=m3u_plus")[2], want)

    def test_a_server_as_people_type_it(self):
        host = self.at.split("//")[1]
        for server in (host, f" {host}/ ", self.at + "/"):
            s = catalog.Xtream(server, " real", "se#cret ")
            self.assertEqual(s.address("/movie/a/b/9.mkv"), self.at + "/movie/real/se%23cret/9.mkv")
            self.assertEqual(len(list(s.channels())), 3)
        self.assertEqual(catalog.Xtream("https://p:8443", "u", "w").server, "https://p:8443")

    def test_a_playlist_link_with_a_login_in_it(self):
        s = catalog.open_source(self.at + "/get.php?username=real&password=se%23cret&type=m3u_plus")
        self.assertEqual([c["group"] for c in s.channels()], ["Locals", 'The "Best", ever', 'The "Best", ever'])

    def test_a_refusal_goes_along_and_gives_the_tuner_back(self):
        self.src.pages[:0] = [("/movie/", lambda h: h.no(403))]
        self.assertEqual(self.ask("/movie/a/b/9.mkv")[0], 403)
        time.sleep(LINGER + 1)
        self.assertEqual(self.active(), 0)

    def test_redirects_are_followed_here(self):
        self.src.pages[:0] = [("/movie/", lambda h: h.no(302, ("Location", "/cdn/x.mkv?t=1"))), ("/cdn/", VIDEO)]
        self.assertEqual(self.ask("/movie/a/b/9.mkv", Range="bytes=4-6")[::2], (206, "456"))

    def test_hls(self):
        self.src.pages[:0] = [("/movie/real/se%23cret/9.m3u8", '#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:6,\n1.ts\n#EXT-X-ENDLIST\n'), ("1.ts", "piece"), ("init.mp4", "init")]
        text = self.ask("/movie/a/b/9.m3u8")[2]
        self.assertNotIn("cret", text)   # the provider's login stays here
        for address, want in zip(re.findall(r'URI="([^"]+)"', text) + re.findall(r"(?m)^(http\S+)", text), ("init", "piece")):
            path = urlsplit(address).path
            self.assertEqual(self.ask(path)[2], want)
            self.assertEqual(self.ask(path + "x")[0], 403)   # only what was in the list
        time.sleep(LINGER + 1)
        self.assertEqual(self.active(), 1)   # still watching: no piece says that it was the last


class Counting(unittest.TestCase):
    def setUp(self):
        self.now, self.free, self.said, self.got = 100.0, 2, [], {}
        self.count = TunerCount(self.take, self.give, clock=lambda: self.now)

    def take(self, name):
        if not self.free:
            return None
        self.free -= 1
        self.said.append(name)
        return name

    def give(self, tuner):
        self.free += 1

    def later(self, seconds):
        self.now += seconds
        self.count.tidy()

    def test_skipping_keeps_it_and_leaving_gives_it_back(self):
        with self.count.using("a", "movie", "9", "Film"):
            self.later(3600)
            self.assertEqual(self.free, 1)
        self.later(LINGER - 1)
        with self.count.using("a", "movie", "9", "Film"):
            self.assertEqual((self.free, self.said), (1, ["Film"]))   # taken once
        self.later(LINGER)
        self.assertEqual(self.free, 2)

    def part(self, player="a", kind="movie", item="9", size=WATCHED, stay=LINGER):
        """One request that `size` bytes go out for."""
        got = self.got.setdefault((player, kind, item), [0])
        with self.count.using(player, kind, item, item, stay, lambda: got[0]):
            got[0] += size

    def test_a_player_with_minutes_in_its_memory_keeps_its_tuner(self):
        """Measured: the start, a look at the end, four parts of 32 MB in ten seconds, and the next one 95 seconds later."""
        from xcstream.players import Playing
        self.free, size = 1, 955_036_616
        with patch("xcstream.players.time.monotonic", lambda: self.now):
            p = Playing("a", "catch-up", "71 x")
            p.seconds = 1800

            def part(begin, n):
                with self.count.using("a", "catch-up", "71 x", "Show", sent=lambda: p.sent, ahead=p.ahead):
                    p.header("Content-Range", f"bytes {begin}-{size - 1}/{size}")
                    p.wrote(n)
            part(0, 3_500_000)
            part(size - 250_000, 250_000)
            self.assertLess(p.part(), .01)   # a look at the end is not the end
            for k in range(4):
                self.later(2)
                part(1_131_445 + k * 33_550_336, 33_554_432)
            self.assertLess(p.part(), .01)   # where it plays, not the 14% that it has
            self.later(95)
            self.assertEqual((self.free, self.said), (0, ["Show"]))
            with self.assertRaises(NoTuner):
                self.part("b")
            self.assertAlmostEqual(p.part() * 1800, 103, delta=8)
            part(135_332_789, 33_554_432)
            self.assertAlmostEqual(p.part() * 1800, 103, delta=8)
            self.assertEqual(self.said, ["Show"])   # never given back
            part(700_000_000, 1_000_000)   # a skip: what it had is thrown away
            self.assertLess(p.ahead(), 3)
            self.later(STAYS + 3)
            self.assertEqual(self.free, 1)

    def test_who_left_keeps_nothing_for_long(self):
        from xcstream.players import Playing
        self.free = 1
        with patch("xcstream.players.time.monotonic", lambda: self.now):
            p = Playing("a", "movie", "9")
            p.lasts(6000)
            with self.count.using("a", "movie", "9", "Film", sent=lambda: p.sent, ahead=p.ahead):
                p.header("Content-Range", "bytes 0-1999999999/2000000000")
                p.wrote(200_000_000)   # ten minutes of it
            self.later(118)
            self.assertEqual(self.free, 0)
            self.later(4)
            self.assertEqual(self.free, 1)

    def test_where_a_movie_plays(self):
        """Its length is learned a moment after the start. Without it there is no number, rather than a wrong one."""
        from xcstream.catalog import seconds_in
        from xcstream.players import Playing
        with patch("xcstream.players.time.monotonic", lambda: self.now):
            p = Playing("a", "movie", "9")
            p.header("Content-Range", "bytes 0-1999999999/2000000000")
            p.wrote(200_000_000)
            self.assertIsNone(p.part())
            p.lasts(6000)
            self.assertAlmostEqual(p.part(), 0, 2)
            self.now += 300
            self.assertAlmostEqual(p.part(), .05, 2)
            self.now += 3000   # paused, or it is gone: never further than what it got
            self.assertAlmostEqual(p.part(), .1, 3)
            p.header("Content-Range", "bytes 1000000000-1999999999/2000000000")
            p.wrote(20_000_000)
            self.assertAlmostEqual(p.part(), .5, 2)
        said = [dict(duration_secs=6000), dict(duration_secs="5400"), dict(duration="01:40:00"), dict(duration="1 h"), dict(duration_secs=3), [], None]
        self.assertEqual([seconds_in(x) for x in said], [6000, 5400, 6000, 0, 0, 0, 0])

    def test_what_is_watched_in_parts_keeps_its_tuner(self):
        self.free = 1
        for _ in range(3):
            self.part()
            self.later(STAYS - 1)
            with self.assertRaises(NoTuner):   # nobody else gets it
                self.count.begin("b", "movie", "9", "Film")
        self.assertEqual((self.free, self.said), (0, ["9"]))
        self.later(1)
        self.assertEqual(self.free, 1)
        self.part(size=100)   # again later: what it got before does not count
        self.later(LINGER)
        self.assertEqual(self.free, 1)

    def test_what_was_only_looked_at_does_not(self):
        for item, stay in (("1", LINGER), ("2", PIECES)):
            self.part(item=item, size=WATCHED - 1, stay=stay)
            self.later(stay)
            self.assertEqual(self.free, 2)
        for _ in range(2):   # given back in between, and watched all the same
            self.part(item="7", size=WATCHED // 2)
            self.later(LINGER + 1)
        self.assertEqual(self.free, 1)
        self.later(STAYS)
        self.assertEqual(self.free, 2)
        for _ in range(4):   # a look, live, and a look again
            self.part(item="6", size=WATCHED // 2)
            self.count.go_on("a")
            self.later(LINGER)
            self.assertEqual(self.free, 2)
        for _ in range(4):   # small parts count together, as does what comes in pieces of HLS
            self.part(item="8", size=WATCHED // 4, stay=PIECES)
        self.later(STAYS - 1)
        self.assertEqual(self.free, 1)
        self.part(item="8", size=300)   # refused: no part of it
        self.later(1)
        self.assertEqual(self.free, 1)   # LINGER of that one
        self.later(LINGER)
        self.assertEqual(self.free, 2)

    def test_going_on_to_something_else_ends_it(self):
        self.part(kind="catch-up", item="71 2026-12-28:18-30")
        self.later(LINGER)
        self.count.go_on("b")
        self.assertEqual(self.free, 1)
        self.count.go_on("a")   # live
        self.assertEqual(self.free, 2)
        self.part(kind="episode", item="1")
        self.later(LINGER)
        self.part(kind="episode", item="2")
        self.assertEqual(self.free, 1)
        for end in (lambda: self.count.let_go("a"), lambda: self.count.leave("a", "episode", "2")):
            self.part(kind="episode", item="2")
            self.assertTrue(end())
            self.assertEqual(self.free, 2)
        old = self.count.start("a", "movie", "1", "One")   # closed only after the next one is opened
        with self.count.using("a", "movie", "2", "Two"):
            self.count.stop(old, watched=True)
            self.later(LINGER)
            self.assertEqual(self.free, 1)

    def test_two_players_are_two(self):
        with self.count.using("a", "movie", "9", "Film"), self.count.using("b", "movie", "9", "Film"):
            self.assertEqual(self.free, 0)
            with self.assertRaises(NoTuner):
                self.count.start("c", "movie", "9", "Film")

    def test_an_error_gives_it_back(self):
        with self.assertRaises(OSError):
            with self.count.using("a", "movie", "9", "Film"):
                raise OSError
        self.later(LINGER)
        self.assertEqual(self.free, 2)

    def test_hls(self):
        for _ in range(4):
            with self.count.using("a", "movie", "9", "Film", PIECES):
                self.later(3600)   # paused in the middle of a piece
                self.assertEqual(self.free, 1)
            self.later(PIECES - 1)
            self.assertEqual(self.free, 1)
        self.later(1)
        self.assertEqual((self.free, self.said), (2, ["Film"]))

    def test_the_next_episode_does_not_wait_for_the_one_before(self):
        self.free = 1
        with self.count.using("a", "episode", "1", "One", PIECES):
            with self.assertRaises(NoTuner):   # not while a piece of it is on its way
                self.count.start("a", "episode", "2", "Two")
        with self.count.using("a", "episode", "2", "Two"):
            self.assertEqual(self.free, 0)
        with self.assertRaises(NoTuner):   # another player does wait
            self.count.start("b", "episode", "3", "Three")

    def test_a_player_that_is_still_closing_is_waited_for(self):
        self.free = 1
        line = self.count.start("a", "movie", "1", "One")
        threading.Timer(.3, self.count.stop, (line,)).start()
        with self.count.using("a", "movie", "2", "Two"):
            self.assertEqual(self.free, 0)

    def test_one_that_cannot_be_given_back_does_not_keep_the_others(self):
        bad, self.count.give = self.count.give, lambda t: 1 / 0 if t == "One" else self.give(t)
        with self.count.using("a", "movie", "1", "One"), self.count.using("b", "movie", "2", "Two"):
            pass
        with contextlib.redirect_stderr(io.StringIO()):
            self.later(LINGER)
        self.assertEqual((self.free, self.count.lines), (1, {}))

    def test_many_at_once(self):
        self.free = 1000
        def play(n):
            for i in range(200):
                with self.count.using(n % 5, "movie", "9", "Film"):
                    with self.count.using(n, "catch-up", str(i % 3), "Show", PIECES):
                        pass
        threads = [threading.Thread(target=play, args=(n,)) for n in range(20)]
        [t.start() for t in threads], [t.join() for t in threads]
        self.assertEqual(self.free, 1000 - 5 - 20 * 3)
        self.later(PIECES)
        self.assertEqual(self.free, 1000)


class FromM3U(Base):
    """The same with an M3U as the source."""

    def source(self):
        return catalog.open_source(self.at + "/list.m3u")

    def test_xtream_out(self):
        d = json.loads(self.ask("/player_api.php?username=me&password=mine")[2])
        self.assertEqual((d["user_info"]["username"], d["user_info"]["auth"], d["user_info"]["max_connections"], d["server_info"]["timezone"]), ("me", 1, "2", "UTC"))
        self.assertEqual([c["category_name"] for c in self.api("get_live_categories")], ["Zebra, Inc", "Apple"])
        rows = self.api("get_live_streams")
        self.assertEqual([(r["name"], r["tv_archive"]) for r in rows], [("One", 1), ("Two", 1), ("Three", 1), ("Four", 1)])
        self.assertEqual(rows[0]["stream_id"], 500)   # the number in its address
        self.assertEqual([r["num"] for r in rows], [7, 2, 3, 4])   # its own number, or else its place
        self.assertEqual([(r["name"], r["stream_id"], r["container_extension"]) for r in self.api("get_vod_streams")], [("A Film", 9, "mkv")])
        show = self.api("get_series")[0]
        self.assertEqual((show["name"], self.api("get_series_info", series_id=show["series_id"])["episodes"]["1"][0]["id"]), ("A Show", "10"))

    def test_m3u_out(self):
        rows = catalog.playlist(self.ask("/playlist.m3u")[2])
        self.assertEqual([(r["name"], r.get("group"), r.get("catchup"), r.get("catchup-days")) for r in rows],
                         [("One", "Zebra, Inc", "xc", "2"), ("Two", "Zebra, Inc", "xc", "7"), ("Three", "Apple", "xc", "7"), ("Four", "Apple", "xc", "7"), ("A Film", "Films", None, None), ("A Show S01 E02", "Shows", None, None)])
        self.assertEqual((rows[0]["tvg-logo"], rows[0]["tvg-chno"], rows[0]["tvg-id"]), ("http://l/1.png", "7", "a"))
        for r in rows[:4]:
            self.assertEqual(self.ask(urlsplit(r["url"]).path)[0], 501)   # live is XCstream's
        for r in rows[4:]:
            self.assertEqual(self.ask(urlsplit(r["url"]).path)[2], VIDEO)

    def test_where_things_play(self):
        ids = [r["stream_id"] for r in self.api("get_live_streams")]
        for n, there in ((500, f"/timeshift/u/w/{WHEN}/500.ts"), (ids[1], "/hls/two.ts?s=1767323040&d=60&t=20260102030400"), (ids[2], "/three/timeshift_abs-1767323040.ts?key=1")):
            self.assertEqual(self.ask(f"/timeshift/a/b/{WHEN}/{n}.ts")[2], VIDEO)
            self.assertIn(there, [a[1] for a in self.src.asked[-3:]])
            time.sleep(.3)
            self.here.RequestHandlerClass.count.let_go("127.0.0.1")
        self.assertRegex(self.source().address(f"/timeshift/a/b/{WHEN}/{ids[3]}.ts"), r"/four/timeshift_rel-\d+\.m3u8$")
        self.assertEqual(self.ask(f"/timeshift/a/b/{WHEN}/12345.ts")[0], 404)

    def test_numbers_stay_when_the_list_changes(self):
        s = self.source()
        before = {c["name"]: c["id"] for c in s.channels()}
        self.src.pages[:0] = [("list.m3u", (LIST % {"p": self.at}).replace("#EXTINF", '#EXTINF:-1 group-title="New",Zero\nhttp://x/zero\n#EXTINF', 1))]
        s.load()
        after = {c["name"]: c["id"] for c in s.channels()}
        self.assertEqual({k: v for k, v in after.items() if k != "Zero"}, before)
        self.assertEqual({c["name"]: c["id"] for c in self.source().channels()}, after)   # and after a restart
        self.src.pages[:0] = [("list.m3u", "<html>an error</html>")]
        self.assertRaises(ValueError, s.load)
        self.assertEqual({c["name"]: c["id"] for c in s.channels()}, after)   # the lists from before stay

    def test_numbers_outlast_everything(self):
        """Another server, login, name, order or neighbor, a second copy, and a restart after each."""
        rows = lambda *r: "#EXTM3U\n" + "".join(f"#EXTINF:-1 group-title=\"{g}\",{n}\n{u}\n" for g, n, u in r)
        with tempfile.TemporaryDirectory() as d:
            def ids(*r):
                self.src.pages[:0] = [("list.m3u", rows(*r))]
                s = catalog.open_source(self.at + "/list.m3u", d + "/numbers.json")
                got = [(c["name"], c["id"]) for c in s.channels()]
                self.assertEqual(len({i for _, i in got}), len(got))
                return got
            one = ids(("G", "A", "http://p/live/u/w/7.ts"), ("G", "B", "http://p/x/b.m3u8"), ("G", "C", "http://p/play.php?ch=1&key=1"), ("G", "D", "http://p/live/u/w/500.ts"))
            self.assertEqual((one[0][1], one[3][1]), ("7", "500"))
            want = dict(one)
            for r in ([("New", "Z", "http://p/live/u/w/500.mp4"), ("G", "D", "http://q/live/v/z/500.ts"), ("G", "C", "http://q/play.php?ch=1&key=2"), ("G", "B", "http://q/x/b.m3u8"), ("G", "A", "http://q/live/v/z/7.ts")],
                      [("G", "E", "http://p/play.php?ch=2&key=3"), ("G", "C", "http://p/play.php?ch=1&key=3"), ("G", "A", "http://p/live/u/w/7.ts"), ("H", "A", "http://p/live/u/w/7.ts"), ("G", "B", "http://p/x/b.m3u8")]):
                got = {}
                for n, i in ids(*r):
                    got.setdefault(n, i)
                self.assertEqual({n: got[n] for n in got if n in want}, {n: want[n] for n in got if n in want})
            self.assertEqual(ids(("G", "A new name", "http://p/live/u/w/7.ts"))[0][1], "7")
            bbc = ids(("G", "BBC", "http://p/hls/bbc/1.m3u8"))[0][1]
            self.assertNotEqual(ids(("G", "CNN", "http://p/hls/cnn/1.m3u8"))[0][1], bbc)   # no login in that

    def test_a_number_never_goes_to_another_channel(self):
        """Lists of two providers that use the same numbers, changing at random. And the file does not grow for ever."""
        chance = random.Random(1)
        with tempfile.TemporaryDirectory() as d:
            for history in range(40):
                file, seen = f"{d}/{history}.json", {}
                every = [(s, n) for s in ("a", "b") for n in range(101, 107)] + [("a", f"play.php?ch={n}") for n in range(4)]
                for _ in range(15):
                    now = chance.sample(every, chance.randint(1, len(every)))
                    with open(d + "/l.m3u", "w") as f:
                        f.write("#EXTM3U\n" + "".join(f"#EXTINF:-1,{s} {n}\nhttp://{s}/{n if isinstance(n, str) else f'live/u/w/{n}.ts'}\n" for s, n in now))
                    m = catalog.M3U(d + "/l.m3u", file)
                    m.load()
                    self.assertEqual(len(m.items), len(now))
                    for i, e in m.items.items():
                        self.assertEqual(seen.setdefault(i, e["name"]), e["name"])
            patch = unittest.mock.patch.object(catalog, "SPARE", 10000)
            patch.start(), self.addCleanup(patch.stop)
            for key in range(60):   # a path that changes each time
                with open(d + "/l.m3u", "w") as f:
                    f.write("#EXTM3U\n" + "".join(f"#EXTINF:-1,C{n}\nhttp://a/{key}/{n}.ts\n" for n in range(200)))
                m = catalog.M3U(d + "/l.m3u", d + "/grow.json")
                m.load()
            self.assertLessEqual(len(m.ids), 12 * 200 + 10001)
            with open(d + "/grow.json", "w") as f:
                f.write('[[["item","x"],null],[["item","y"],"7"]]')
            m = catalog.M3U(d + "/l.m3u", d + "/grow.json")
            m.load()
            self.assertEqual(len(m.items), 200)

    def test_films_with_a_dot_in_the_name(self):
        self.src.pages[:0] = [("list.m3u", f"#EXTM3U\n#EXTINF:-1,Bean\n{self.at}/movie/Mr.%20Bean\n#EXTINF:-1,Elmo\n{self.at}/movie/St. Elmo's Fire\n"), ("/movie/Mr", VIDEO), ("/movie/St", VIDEO)]
        for r in catalog.playlist(catalog.playlist_out(self.source(), "http://h")):
            self.assertRegex(r["url"], r"/\d+\.ts$")
            self.assertEqual(passthrough.kind_of(urlsplit(r["url"]).path), "other")

    def test_a_catch_up_list_that_is_read_again_goes_on(self):
        """The address says how long ago it was. The player goes on with the one of the start, also after a long
        pause, and one that starts the show again gets a new one."""
        self.src.pages[:0] = [("timeshift_rel", "#EXTM3U\n#EXTINF:6,\n1.ts\n"), ("/1.ts", VIDEO)]
        number = [r["stream_id"] for r in self.api("get_live_streams")][3]
        def begin():
            text = self.ask(f"/timeshift/a/b/{WHEN}/{number}.ts")[2]
            self.assertIn("#EXT-X-STREAM-INF", text)
            return urlsplit(text.split("\n")[2]).path
        one = begin()
        asked = lambda: [a[1] for a in self.src.asked if "timeshift_rel" in a[1]][-1]
        first = asked()
        time.sleep(2.1)
        for _ in range(2):
            piece = urlsplit(self.ask(one)[2].split("\n")[2]).path
            self.assertEqual(asked(), first)
        self.assertEqual(self.ask(piece)[2], VIDEO)
        begin()
        self.assertNotEqual(asked(), first)
        self.src.pages[:0] = [("timeshift_rel", "#EXTM3U\n#EXTINF:6,\n1.ts\n#EXT-X-ENDLIST\n")]   # whole: nothing to read again
        self.assertNotIn("STREAM-INF", self.ask(f"/timeshift/a/b/{WHEN}/{number}.ts")[2])

    def test_numbers_by_place(self):
        """A provider whose addresses are places in its list, and a channel more at the top."""
        with tempfile.TemporaryDirectory() as d:
            def ids(*names):
                with open(d + "/l.m3u", "w") as f:
                    f.write("#EXTM3U\n" + "".join(f"#EXTINF:-1,{n}\nhttp://p/live/{i}\n" for i, n in enumerate(names, 1)))
                m = catalog.M3U(d + "/l.m3u", d + "/n.json")
                m.load()
                return {c["name"]: c["id"] for c in m.channels()}
            one, two = ids("CNN", "BBC"), ids("ABC", "CNN", "BBC")
            was = {i: n for n, i in one.items()}
            self.assertEqual([n for n, i in two.items() if was.get(i, n) != n], [])   # a new number, but never that of another channel
            self.assertEqual(len(set(two.values())), 3)

    def test_letters_of_old_lists(self):
        with tempfile.TemporaryDirectory() as d:
            for data, name in (("T\u00e9l\u00e9".encode("cp1252"), "T\u00e9l\u00e9"), ("T\u00e9l\u00e9".encode() + b" \xff", "T\u00e9l\u00e9 \ufffd")):
                with open(d + "/l.m3u", "wb") as f:
                    f.write(b"#EXTM3U\n#EXTINF:-1," + data + b"\nhttp://p/1.ts\n")
                self.assertEqual([c["name"] for c in catalog.open_source(d + "/l.m3u").channels()], [name])

    def test_odd_lines_in_an_m3u(self):
        self.src.pages[:0] = [("list.m3u", "#EXTM3U\r\n#EXTINF:-1,Bad\r\nhttp://[h/1.ts\r\n#EXTINF:-1,Film\u2028Two\r\nhttp://p/a/1.ts\r\n")]
        rows = catalog.playlist(catalog.playlist_out(self.source(), "http://h"))
        self.assertEqual([(r["name"], r["url"]) for r in rows], [("Film Two", "http://h/live/xcstream/xcstream/1.ts")])

    def test_reading_the_list_while_it_is_used(self):
        s, end = self.source(), time.time() + 2
        def again():
            while time.time() < end:
                s.load()
        t = threading.Thread(target=again)
        t.start()
        while time.time() < end:
            self.assertEqual(len(catalog.playlist(catalog.playlist_out(s, "http://h"))), 6)
        t.join()

    def test_other_kinds_of_m3u(self):
        """Addresses that differ in the query only, catch-up for all in the first line, and films without /movie/."""
        rows = lambda *n: '#EXTM3U catchup="append" catchup-source="&at={utc}" catchup-days="4"\n' + "".join(f"#EXTINF:-1,Ch {i}\nhttp://x/play.php?ch={i}&key=%s\n" for i in n) + "#EXTINF:-1,Film\nhttp://x/a/Film.MKV?t=1\n"
        self.src.pages[:0] = [("list.m3u", rows(1, 2, 3).replace("%s", "a"))]
        s = self.source()
        before = {c["name"]: c["id"] for c in s.channels()}
        self.assertEqual((len(set(before.values())), [m["name"] for m in s.lists["get_vod_streams"]]), (3, ["Film"]))
        self.src.pages[:0] = [("list.m3u", rows(9, 1, 2, 3).replace("%s", "b"))]
        s.load()
        after = {c["name"]: c for c in s.channels()}
        for i in (1, 2, 3):
            self.assertEqual((after[f"Ch {i}"]["id"], after[f"Ch {i}"]["days"]), (before[f"Ch {i}"], 4))
            self.assertEqual(s.address(f"/live/a/b/{before[f'Ch {i}']}.ts"), f"http://x/play.php?ch={i}&key=b")


class CatchUpOfAnM3U(unittest.TestCase):
    def test_every_kind(self):
        p, at = "http://p", 1767323040
        for e, want in (({"catchup": "xc", "url": p + "/live/u/w/500.ts"}, f"{p}/timeshift/u/w/{WHEN}/500.ts"),
                        ({"catchup": "append", "catchup-source": "?s={utc}&d={duration:60}&t={utc:YmdHMS}", "url": p + "/two.ts"}, f"{p}/two.ts?s={at}&d=60&t=20260102030400"),
                        ({"catchup": "default", "catchup-source": p + "/x/${start}", "url": p + "/two.ts"}, f"{p}/x/{at}"),
                        ({"catchup": "flussonic", "url": p + "/three/mpegts?key=1"}, f"{p}/three/timeshift_abs-{at}.ts?key=1")):
            self.assertEqual(self.where(e), want)
        self.assertRegex(self.where({"catchup": "shift", "url": p + "/a"}), rf"^{p}/a\?utc={at}&lutc=\d+$")
        self.assertIn(f"utc={at}", self.where({"catchup": "shift", "url": p + "/a"}, "2026-01-02%3A03-04"))
        for e in ({"url": p + "/a"}, {"catchup": "flussonic", "url": p + "/ch/video.ts"}, {"catchup": "flussonic", "url": p + "/live/ch"}):   # none, and not live instead
            self.assertIsNone(self.where(e))
        for source, want in (("?playseek={utc:YmdHMS}-{utcend:YmdHMS}", "?playseek=20260102030400-20260102040400"), ("?p=${start:YmdHMS}-${end:YmdHMS}", "?p=20260102030400-20260102040400"),
                             ("?playseek=${(b)yyyyMMddHHmmss}-${(e)yyyyMMddHHmmss:utc}", "?playseek=20260102030400-20260102040400"), ("?t=${(b)yyyy-MM-dd_HH:mm}", "?t=2026-01-02_03:04"), ("?a={Y}/{m}&b={duration}", "?a=2026/01&b=3600")):
            self.assertEqual(self.where({"catchup": "append", "catchup-source": source, "url": p + "/a"}), p + "/a" + want)
        self.assertEqual(catalog.M3U.days({"catchup": "append", "catchup-source": "?x={what}", "url": p}), 0)
        self.assertEqual([catalog.M3U.days(e) for e in ({"catchup": "shift", "catchup-days": "3"}, {"catchup": "shift"}, {"catchup": "append"}, {})], [3, 7, 0, 0])

    def where(self, e, start="2026-01-02:03-04"):
        return catalog.M3U("").shifted(e, 60, start)


if __name__ == "__main__":
    unittest.main()
