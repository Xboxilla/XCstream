"""python3 test_sharedlive.py

A made-up XCstream and players, all on this computer. Takes about 10 seconds."""
import http.client, http.server, threading, time, unittest

from xcstream import sharedlive

STEP = 188 * 40   # one second of the made-up video


def second(n):
    """A PAT, a key picture at n seconds, and filling."""
    t = n * 90000
    pts = bytes((0x21 | t >> 29 & 14, t >> 22 & 255, t >> 14 & 254 | 1, t >> 7 & 255, t << 1 & 254 | 1))
    pat = b"\x47\x40\0\x10" + b"P" * 184
    key = b"\x47\x41\0\x30\x01\x40" + b"\0\0\1\xe0\0\0\x80\x80\x05" + pts
    return pat + key.ljust(188, b"K") + b"".join(b"\x47\x01\0\x10" + n.to_bytes(4, "big").ljust(184, b"f") for _ in range(38))


class State:
    def __init__(self):
        self.opened, self.playing, self.busy, self.pace, self.ends, self.lock = 0, 0, False, 0.05, 10 ** 9, threading.Lock()


class XCstream(http.server.BaseHTTPRequestHandler):
    me = None

    def log_message(self, *a):
        pass

    def do_GET(self):
        me = self.me
        with me.lock:
            me.opened += 1
        if me.busy:
            self.send_response(503)
            self.send_header("XCstream-Reason", "tuner-capacity")
            self.end_headers()
            return self.wfile.write(b"busy")
        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.end_headers()
        with me.lock:
            me.playing += 1
        try:
            for n in range(me.ends):
                self.wfile.write(second(n))
                time.sleep(me.pace)
        except OSError:
            pass
        with me.lock:
            me.playing -= 1


class Player(http.server.BaseHTTPRequestHandler):
    shared = None

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.shared.watch(self, f"http://127.0.0.1:{self.xc}{self.path}")


def serve(handler):
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s.server_port


class Sharing(unittest.TestCase):
    def setUp(self):
        self.xc = State()
        self.shared = sharedlive.SharedLive()
        self.port = serve(type("P", (Player,), {"shared": self.shared, "xc": serve(type("X", (XCstream,), {"me": self.xc}))}))

    def open(self, path="/watch/xc-1"):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path)
        r = c.getresponse()
        self.addCleanup(c.close), self.addCleanup(r.close)
        return r

    def until(self, what):
        end = time.time() + 5
        while not what() and time.time() < end:
            time.sleep(0.02)
        self.assertTrue(what())

    def test_two_players_one_tuner(self):
        a = self.open()
        got = a.read(STEP * 20)
        self.assertEqual(got, b"".join(map(second, range(20))))   # exactly as XCstream sent it
        b = self.open()
        joined = b.read(STEP * 3)
        n = int.from_bytes(joined[188 * 2 + 4:188 * 2 + 8], "big")
        self.assertEqual(joined, b"".join(map(second, range(n, n + 3))))   # whole, from a key picture
        self.assertIn(n, range(7, 13))   # about JOIN seconds back
        self.assertEqual((self.xc.opened, self.xc.playing), (1, 1))
        a.close()
        self.assertEqual(len(b.read(STEP * 20)), STEP * 20)   # the other goes on
        b.close()
        self.until(lambda: self.xc.playing == 0 and not self.shared.channels)

    def test_one_that_comes_back_sees_nothing_twice(self):
        a, b = self.open(), self.open()
        b.read(STEP * 5)
        got = a.read(STEP * 30)
        a.close()
        time.sleep(0.4)
        again = self.open().read(STEP * 2)
        number = lambda part: int.from_bytes(part[4:8], "big")
        self.assertGreaterEqual(number(again[188 * 2:]) if again[1] == 0x40 else number(again), number(got[-188:]))

    def test_one_that_comes_back_starts_at_a_whole_picture(self):
        a, b = self.open(), self.open()
        for _ in range(5):
            b.read(STEP * 2 + 1000), a.read(STEP * 2)
            b.close()
            b = self.open()
            self.assertEqual(b.read(2), b"\x47\x40")   # the table of contents in front of one

    def test_where_to_join(self):
        c = sharedlive.Channel.__new__(sharedlive.Channel)
        c.first, c.pat, c.starts = 0, 900, [(i * 10, i) for i in range(60)]
        self.assertEqual(c.start(), 490)
        c.starts += [(600 + i * 10, i) for i in range(3)]   # the clock jumped back
        self.assertEqual(c.start(), 600)
        c.starts = []   # no key picture is marked
        self.assertEqual(c.start(), 900)

    def test_other_channels_have_their_own(self):
        self.open("/watch/xc-1").read(STEP), self.open("/watch/xc-2").read(STEP)
        self.assertEqual(self.xc.playing, 2)

    def test_a_refusal_goes_to_the_player(self):
        self.xc.busy = True
        for _ in range(2):
            r = self.open()
            self.assertEqual((r.status, r.headers["XCstream-Reason"], r.read()), (503, "tuner-capacity", b"busy"))
        self.until(lambda: not self.shared.channels)

    def test_the_end_and_again(self):
        self.xc.ends, self.xc.pace = 5, 0
        for n in (1, 2):
            self.assertEqual(self.open().read(), b"".join(map(second, range(5))))
            self.assertEqual(self.xc.opened, n)

    def test_a_pause_holds_up_one_but_not_two(self):
        keep, sharedlive.KEEP = sharedlive.KEEP, STEP * 2000
        self.addCleanup(setattr, sharedlive, "KEEP", keep)
        self.xc.pace = 0
        a = self.open()
        a.read(STEP)
        time.sleep(1.5)   # paused, alone: nothing is lost
        self.assertEqual(a.read(STEP * 3000), b"".join(map(second, range(1, 3001))))
        b, end = self.open(), time.time() + 3
        while time.time() < end:   # a is paused again, b must not notice
            self.assertEqual(len(b.read(STEP * 100)), STEP * 100)

    def test_many_come_and_go(self):
        self.xc.pace = 0.001
        def zap(n):
            for i in range(8):
                r = self.open(f"/watch/xc-{(n + i) % 3}")
                r.read(STEP * 5)
                r.close()
        t = [threading.Thread(target=zap, args=(n,)) for n in range(12)]
        [x.start() for x in t], [x.join() for x in t]
        self.until(lambda: self.xc.playing == 0 and not self.shared.channels)


if __name__ == "__main__":
    unittest.main()
