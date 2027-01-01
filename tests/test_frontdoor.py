"""The one address for all providers: the door alone, and the real program with made-up providers behind it."""
import asyncio
import http.client
import json
import os
from pathlib import Path
import re
import socket
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from made_up_provider import FFMPEG, FILE, Answer, Provider, free_port
from prompt_toolkit.input import DummyInput
from test_players import XtreamSource
from test_setup_fullscreen import Fixture, SetupApplication, SizedOutput
from xcstream import frontdoor
from xcstream.frontdoor import FrontDoor

SPECS = [dict(name="Second One", folder="second-one"), dict(name="Away", folder="away")]
OTHER = FILE[1:] + FILE[:1]   # what the second provider has in place of FILE
TWICE = memoryview(OTHER * 2)   # so that a part of it is no copy
LARGE = 300 << 20


class Echo:
    """Stands for a provider's process: notes what it is asked, and answers what it is told to."""

    def __init__(self, answer=b"HTTP/1.0 200 OK\r\n\r\nhello"):
        self.server, self.answer, self.asked = socket.create_server(("127.0.0.1", 0)), answer, []
        self.door = self.address = self.server.getsockname()
        self.name, self.state, self.process = "Second One", "Running", SimpleNamespace(poll=lambda: None)
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                c, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self.one, args=(c,), daemon=True).start()

    def one(self, c):
        with c:
            data = c.recv(1 << 20)
            self.asked.append(data)
            c.sendall(self.answer)


def other_addresses():
    """Linux has all of 127.0.0.x. A Mac has only the first, unless more were set up."""
    try:
        with socket.create_server(("127.0.0.5", 0)):
            return True
    except OSError:
        return False


SOURCE = "127.0.0.2" if other_addresses() else "127.0.0.1"



class DoorTests(unittest.TestCase):
    def setUp(self):
        self.child = Echo()
        self.addCleanup(self.child.server.close)
        away = SimpleNamespace(name="Away", state="Stopped", process=None, door=None)
        self.door = FrontDoor(SPECS, [self.child, away], (5004, 5005), lambda: "tv.test")
        self.server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(self.server.close)

    def ask(self, *parts, pause=0.0, source=None, then=b""):
        """(whether the door took it, the answer or what the first provider's code would read, what the process was asked)"""
        self.child.asked.clear()
        player = socket.create_connection(self.server.getsockname(), 5, source_address=(source or SOURCE, 0))
        ours, address = self.server.accept()
        took = []

        def serve():
            took.append(self.door.takes(ours, address))
            if took[0]:
                ours.close()
        thread = threading.Thread(target=serve)
        thread.start()
        for part in parts:
            player.sendall(part)
            time.sleep(pause)
        # A long answer does not fit into the connection, so it has to be read while it is sent.
        data, end = b"", time.monotonic() + 20
        player.settimeout(0.05)
        while time.monotonic() < end:
            try:
                more = player.recv(65536)
            except TimeoutError:
                if not thread.is_alive() and took and not took[0]:
                    break   # left to the first provider's code, which is not here
                continue
            except ConnectionResetError:
                break
            if not more:
                break
            data += more
        thread.join(5)
        self.assertFalse(thread.is_alive())
        if not took[0]:
            self.assertIsNone(ours.gettimeout())
            ours.settimeout(1)
            data = ours.recv(1 << 20)
            ours.close()
        player.close()
        return took[0], data, self.child.asked[0].decode("latin-1") if self.child.asked else ""

    def get(self, path, *lines, **more):
        return self.ask(("\r\n".join((f"GET {path} HTTP/1.1", *lines)) + "\r\n\r\n").encode("latin-1"), **more)

    def test_which_requests_are_for_another_provider(self):
        for path, then in (("/live/second-one/x/71.ts", 0), ("/second-one/x/71", 0), ("/movie/second-one/x/9.mkv", 0), ("/series/SECOND-One/x/9.mkv", 0),
                           ("/timeshift/second-one/x/60/2026-12-28:18-30/71.ts", 0), ("/live/second%2Done/x/71.ts", 0), ("/live/%73econd-one/x/71.ts", 0),
                           ("/player_api.php?username=second-one&password=x", 0), ("/panel_api.php?password=x&username=Second-One&action=get_series", 0),
                           ("/player_api.php?%75sername=second%2Done", 0), ("/get.php?username=second-one&password=x&type=m3u_plus", 0),
                           ("/xmltv.php?username=second-one", 0), ("/streaming/timeshift.php?username=second-one&stream=71", 0),
                           ("/playlist.m3u?username=second-one", "/get.php?username=second-one"), ("/epg.xml?username=second-one", "/xmltv.php?username=second-one"),
                           ("/p/second-one/playlist.m3u", "/get.php"), ("/p/Second-One/epg.xml?x=1", "/xmltv.php?x=1"),
                           ("/p/second-one/watch/a%2Fb", "/watch/a%2Fb"), ("/p/second-one/piece/0/movie/9/http/h/a?b=#c", "/piece/0/movie/9/http/h/a?b=#c"),
                           ("//live/second-one/x/71.ts", "/live/second-one/x/71.ts"), ("http://h:1/live/second-one/x/71.ts?a=1", "/live/second-one/x/71.ts?a=1"),
                           ("x:/live/second-one/x/71.ts", "/live/second-one/x/71.ts")):
            took, answer, asked = self.get(path, "Host: a")
            self.assertTrue(took, path)
            self.assertEqual((asked.split(" ")[:2], answer[-5:]), (["GET", then or path], b"hello"), path)

    def test_all_others_are_for_the_first_and_untouched(self):
        for path in ("/live/a/b/71.ts", "/live/second-one/71.ts", "/live/a/second-one/71.ts", "/p/second-one/71.ts", "/p/nobody/playlist.m3u", "/player_api.php", "/player_api.php?username=",
                     "/player_api.php?username=a&username=second-one", "/player_api.php?username=second-one-2", "/get.php?password=second-one", "/", "/dashboard?username=second-one", "/health",
                     "/discover.json", "/direct", "/engine/second-one?username=second-one", "/p/second-one/engine/x", "/p/second-one/direct", "/p/second-one/", "/watch/second-one",
                     "http://[bad/live/second-one/x/71.ts", "second-one", "*", "/live/second-one%2Fx/y/71.ts"):
            took, seen, asked = self.get(path, "Host: a")
            self.assertEqual((took, seen, asked), (False, f"GET {path} HTTP/1.1\r\nHost: a\r\n\r\n".encode(), ""), path)
        for line in (b"\r\n", b"GET\r\n\r\n", b"GET /live/second-one/x/71.ts\r\n\r\n", b"PUT /live/second-one/x/71.ts HTTP/1.1\r\n\r\n", b"POST /live/second-one/x/71.ts HTTP/1.1\r\n\r\n",
                     b"OPTIONS /live/second-one/x/71.ts HTTP/1.1\r\n\r\n", b"\x16\x03\x01\0\xa5\n", b"\0\xff\xfe\n"):
            self.assertEqual(self.ask(line)[:2], (False, line))

    def test_posted_logins(self):
        def post(form, *lines, query=""):
            return (f"POST /player_api.php{query} HTTP/1.1\r\n" + "".join(x + "\r\n" for x in lines or (f"Content-Length: {len(form)}",)) + "\r\n" + form).encode()
        for request in (post("username=second-one&password=x"), post("password=x", query="?username=second-one"), post("password=x&username=SECOND%2DONE", "content-length: 32")):
            took, _, asked = self.ask(request)
            self.assertTrue(took)
            self.assertEqual(asked.partition("\r\n\r\n")[2], request.decode().partition("\r\n\r\n")[2])
        whole = post("username=second-one&password=x")
        for cut in range(1, len(whole), 7):
            self.assertTrue(self.ask(whole[:cut], whole[cut:], pause=0.005)[2].endswith("username=second-one&password=x"), cut)
        for request in (post("username=a"), post("username=second-one", "Content-Length: 99999"), post("username=second-one", "Content-Length: x"), post("username=second-one", "A: b"),
                        post("username=second-one", query="?username=a")):
            self.assertEqual(self.ask(request)[::2], (False, ""), request)
        self.assertIn(b" 411 ", self.ask(post("13\r\nusername=second-one\r\n0\r\n\r\n", "Transfer-Encoding: chunked"))[1])

    def test_cut_in_two_anywhere_and_slowly(self):
        whole = b"GET /live/second-one/x/71.ts HTTP/1.1\r\nHost: a\r\nRange: bytes=5-\r\n\r\n"
        for cut in range(1, len(whole)):
            took, answer, asked = self.ask(whole[:cut], whole[cut:], pause=0.003)
            self.assertEqual((took, answer[-5:], "Range: bytes=5-\r\n" in asked), (True, b"hello", True), cut)
        self.assertTrue(self.ask(*(bytes([b]) for b in whole), pause=0.002)[0])
        self.assertEqual(self.ask(whole.replace(b"\r\n", b"\n"))[1][-5:], b"hello")

    def test_what_never_gets_whole_goes_to_nobody(self):
        with patch.object(frontdoor, "PATIENCE", 0.5):
            for part in (b"GET /live/second-one/x/7", b"GET /live/second-one/x/71.ts HTTP/1.1\r\nHost: a\r\n", b"GET /live/a/b/7", b"", b"POST /player_api.php HTTP/1.1\r\nContent-Length: 50\r\n\r\nusername=sec"):
                self.assertEqual(self.ask(part), (True, b"", ""), part)

    def test_too_long(self):
        self.assertIn(b" 414 ", self.ask(b"GET /live/second-one/x/" + b"7" * 60000)[1])
        for request in (b"GET /live/second-one/x/71.ts HTTP/1.1\r\nA: " + b"b" * 200000, b"POST /player_api.php HTTP/1.1\r\nA: " + b"b" * 60000):
            self.assertIn(b" 431 ", self.ask(request)[1])

    @unittest.skipUnless(other_addresses(), "needs more addresses of this computer: what 127.0.0.1 says of others is believed")
    def test_what_the_process_is_told(self):
        forged = ("X-Forwarded-For: 9.9.9.9", "x-forwarded-for : 9.9.9.8", "XCstream-Front: evil evil 1 2", "Connection: keep-alive", "Host: h:77", "Host: other")
        text = self.get("/live/second-one/x/71.ts", *forged, "Range: bytes=1-", "A: 1\r\n  X-Forwarded-For: 7.7.7.7", "B: x\rX-Forwarded-For: 8.8.8.8")[2]
        headers = http.client.parse_headers(__import__("io").BytesIO(text.partition("\r\n")[2].encode("latin-1")))
        self.assertEqual([headers.get(k) for k in ("Host", "X-Forwarded-For", "XCstream-Front", "Connection", "Range")], ["h:77", SOURCE, "second-one tv.test 5004 5005", "close", "bytes=1-"])
        self.assertNotIn("9.9.9", text)
        self.assertIn(f"\r\nX-Forwarded-For: {SOURCE}\r\n", self.get("/live/second-one/x/71.ts", " X-Forwarded-For: 9.9.9.9", "X: y")[2])
        for said, real in ((("X-Forwarded-For: 9.9.9.9, 10.0.0.7",), "10.0.0.7"), (("X-Forwarded-For: 9.9.9.9", "X-Forwarded-For: 10.0.0.8"), "10.0.0.8"), (("X-Forwarded-For: a b",), "127.0.0.1"), ((), "127.0.0.1")):
            self.assertIn(f"\r\nX-Forwarded-For: {real}\r\n", self.get("/live/second-one/x/71.ts", *said, source="127.0.0.1")[2])   # a proxy on this computer
        here = "127.0.0.1:%d" % self.server.getsockname()[1]
        for host, then in (("Host:", here), ("A: b", here), ("Host: :80", here), ("Host: [::1", here), ("Host: a:x", here), ("Host: a b", here), ("Host: [::1]:5", "[::1]:5"), ("Host: tv", "tv")):
            self.assertIn(f"\r\nHost: {then}\r\n", self.get("/live/second-one/x/71.ts", host)[2], host)

    def test_a_second_request_on_the_connection_goes_to_nobody(self):
        one, two = (f"GET /live/{user}/x/71.ts HTTP/1.1\r\nHost: a\r\n\r\n".encode() for user in ("second-one", "a"))
        for parts in ((one + two,), (one, two), (one + one,)):
            took, answer, asked = self.ask(*parts, pause=0.01)
            self.assertEqual((took, answer.count(b"hello"), asked.count("GET "), len(self.child.asked)), (True, 1, 1, 1))

    def test_one_that_does_not_run(self):
        began = time.monotonic()
        answer = self.get("/live/away/x/71.ts")[1]
        self.assertRegex(answer, rb"^HTTP/1.1 503 (?s:.)*\r\n\r\nAway is not running.\n$")
        self.child.state = "Starting"   # what listens there was not seen to be it
        self.assertIn(b" 503 ", self.get("/live/second-one/x/71.ts")[1])
        self.child.state = "Running"
        with socket.create_server(("127.0.0.1", 0)) as nobody:
            self.child.door = nobody.getsockname()   # closed again, so nothing listens there
        self.assertIn(b" 503 ", self.get("/live/second-one/x/71.ts")[1])
        self.assertLess(time.monotonic() - began, 1)

    def test_answers_are_not_changed(self):
        for answer in (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n", b"HTTP/1.1 206 X\r\nContent-Length: 9\r\n\r\n\0\xff\r\n\r\n\x0012", b"", b"no http", os.urandom(3 << 20)):
            self.child.answer = answer
            self.assertEqual(self.get("/live/second-one/x/71.ts")[1], answer)

    def test_names(self):
        names = lambda *folders: frontdoor.user_names([dict(name=f, folder=f) for f in folders])
        self.assertEqual(names("a", "b-2"), ["a", "b-2"])
        self.assertEqual(names("xcstream", "xcstream-tv"), ["xcstream-tv-tv", "xcstream-tv"])   # that is the first one's, in its playlist

    def test_chosen_names_lead_to_the_same_provider_and_never_to_another(self):
        specs = [dict(name="A", folder="a", user="tv"), dict(name="B", folder="b", user="a"), dict(name="C", folder="c", user="tv"), dict(name="D", folder="d", user="xcstream")]
        self.assertEqual(frontdoor.user_names(specs), ["tv", "b", "c", "d"])   # one of another provider does not count
        door = frontdoor.FrontDoor(specs, "ABCD", (1, 2), lambda: "h")
        self.assertEqual(door.providers, {"a": ("a", "A"), "tv": ("tv", "A"), "b": ("b", "B"), "c": ("c", "C"), "d": ("d", "D")})
        first = lambda user: frontdoor.first_user(SimpleNamespace(provider_name="One", player_user=user), specs)
        self.assertEqual([first(u) for u in ("", "mine", "tv", "a")], ["one", "mine", "one", "one"])

    def test_who_has_ports_of_its_own(self):
        for settings, then in (({}, False), (dict(proxy_port=7), True), (dict(dashboard_port=7), True), (dict(proxy_port=7, own_ports=False), False), (dict(own_ports=True), True), (dict(own_ports="no", proxy_port=1), False)):
            self.assertEqual(frontdoor.own(settings), then)
        got = [frontdoor.private_ports(f"test-{i}", {20000 + i}) for i in range(60)]
        self.assertEqual(len({p for pair in got for p in pair}), 120)

    def test_setup_says_how_to_sign_in(self):
        import xcstream_main as m
        with tempfile.TemporaryDirectory() as d, patch.object(m, "terminal_setup") as opened:
            main = Path(d) / "XCstream.json"
            main.write_text(json.dumps(dict(m3u_host="tv.test", provider_name="One", live_source="m3u", m3u_path="http://h/l", providers=[SPECS[0]])))
            m._setup_other_provider(main, "Second One", "second-one", {})
            current, _, validate = opened.call_args.args
            urls = opened.call_args.kwargs["endpoint_urls"]
            self.assertFalse(current.own_ports)
            current.live_source, current.m3u_path, current.player_password = "m3u", "http://h/l", "abc1234"
            self.assertEqual(urls(current), [("Xtream server", "http://tv.test:5005"), ("User name", "second-one"), ("Password", "abc1234"), ("M3U", "http://tv.test:5005/p/second-one/playlist.m3u?password=abc1234"),
                                             ("Dashboard", "http://tv.test:5005/p/second-one/dashboard")])
            self.assertEqual([row[0] for row in frontdoor.network_rows(current)], ["Own Ports", "Upstream User-Agent", "Player Password"])
            current.own_ports = True
            self.assertEqual([row[0] for row in frontdoor.network_rows(current)][:5], ["Own Ports", "Bind Address", "Advertised Host", "Streaming Port", "Dashboard Port"])
            self.assertIn(("Dashboard, own port", "http://tv.test:5007/dashboard"), urls(current))
            with patch.object(m, "_validate_setup_config"):
                current.proxy_port = 5004
                self.assertRaises(ValueError, validate, current)
                current.own_ports = False
                validate(current)   # nobody listens there
                current.hdhomerun_enabled = True
                self.assertRaises(ValueError, validate, current)
            first = m.Config.load(str(main))
            first.player_password = "first12"
            (main.parent / "providers/second-one/XCstream.json").write_text(json.dumps(dict(player_password="second1")))
            self.assertEqual(m._urls_of_first(first, main)[-2:], [("One", "user name one, password first12"), ("Second One", "user name second-one, password second1")])
            path = Path(d) / "providers/second-one/XCstream.json"   # one from before keeps its ports
            path.write_text(json.dumps(dict(proxy_port=7006, dashboard_port=7007)))
            m._setup_other_provider(main, "Second One", "second-one", {})
            self.assertEqual((opened.call_args.args[0].own_ports, opened.call_args.args[0].proxy_port), (True, 7006))


class SetupScreenTests(Fixture, unittest.TestCase):
    def test_network_of_another_provider(self):
        urls = lambda c: frontdoor.links("http://tv.test:5005", "second-one", "abc1234", lists=True, guide=True)
        ui = SetupApplication(self.session, terminal_input=DummyInput(), terminal_output=SizedOutput(), provider="Second One", endpoint_urls=urls)
        text = lambda: "".join(t for _, t in ui.body())
        ui.push("Network")
        for part in (frontdoor.NETWORK[False], "Xtream server: http://tv.test:5005\n", "User name: second-one", "http://tv.test:5005/p/second-one/epg.xml?password=abc1234", "1  Own Ports            OFF"):
            self.assertIn(part, text())
        self.assertNotIn("Streaming Port", text())
        asyncio.run(ui.activate(0))
        self.assertTrue(self.session.candidate.own_ports)
        self.assertIn("Streaming Port", text())
        ui.provider = ""   # the first one's is as it was
        self.assertNotIn("Own Ports", text())
        self.assertNotIn("second-one", text())
        ui.worker.shutdown(wait=False)


class OtherAnswer(Answer):
    """The second provider. Its movies: 9 is OTHER, 8 is HLS, 7 is silent after its first bytes, 6 is large. Channel 13 is silent."""

    def do_HEAD(self):
        self.do_GET()

    def give(self, data, kind="application/json"):
        super().give(data.replace(b"The Film", b"Other Film").replace(b"The Show", b"Other Show"), kind)

    def stream(self, path):
        number = path.rpartition("/")[2].partition(".")[0]
        if path.startswith("/live/") and number == "13":
            return self.silent()
        if path.startswith("/live/"):
            return super().stream(path)
        if number == "8":
            return self.give(b"#EXTM3U\n#EXT-X-TARGETDURATION:6\n" + b"".join(b"#EXTINF:6,\n/seg/%d.ts\n" % (100 + n) for n in range(4)) + b"#EXT-X-ENDLIST\n", "application/vnd.apple.mpegurl")
        if path.startswith("/seg/"):
            return self.give(b"G" + bytes([int(number)]) * 2000000, "video/mp2t")
        m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        size = LARGE if number in "67" else len(OTHER)
        a, b = (int(m[1]), min(int(m[2] or size - 1), size - 1)) if m else (0, size - 1)
        self.send_response(206 if m else 200)
        for k, v in (("Content-Type", "video/mp4"), ("Content-Length", str(b - a + 1)), *([("Content-Range", f"bytes {a}-{b}/{size}")] if m else [])):
            self.send_header(k, v)
        self.end_headers()
        if self.command == "HEAD":
            return
        if number == "7":
            self.wfile.write(OTHER[:5000])
            return self.silent()
        while a <= b:
            n = self.wfile.write(TWICE[a % len(OTHER):][:min(b + 1 - a, 65536)])
            a, self.server.sent = a + n, self.server.sent + n

    def silent(self):
        self.connection.settimeout(60)
        self.server.silent.append(time.monotonic())
        try:
            self.connection.recv(1)
        except OSError:
            pass
        self.server.left.append(time.monotonic())


@unittest.skipUnless(FFMPEG, "needs FFmpeg")
class RunningTests(unittest.TestCase):
    """The first provider, one behind the door, one from before with ports of its own, and one that is not set up."""
    TUNERS = 3

    @classmethod
    def setUpClass(cls):
        cls.old = free_port(), free_port()

        class Main(XtreamSource):
            @classmethod
            def source(inner):
                cls.two = Provider(inner.provider.live)
                cls.two.RequestHandlerClass, cls.two.sent, cls.two.silent, cls.two.left = OtherAnswer, 0, [], []
                for folder, more in (("second-one", dict(own_ports=False, proxy_port=5006, dashboard_port=5007)), ("old", dict(proxy_port=cls.old[0], dashboard_port=cls.old[1]))):
                    where = inner.dir / "providers" / folder
                    where.mkdir(parents=True)
                    (where / "XCstream.json").write_text(json.dumps(dict(
                        more, available_tuners=cls.TUNERS, buffer_dir=str(where / "buffer"), log_file=str(where / "log"), ffmpeg_path=FFMPEG, ffprobe_path=str(Path(FFMPEG).with_name("ffprobe")),
                        live_source="xtream", xtream_server=cls.two.here, xtream_username="me", xtream_password="word", epg_source="xtream", min_serve_bytes=65536, player_password="any")))
                return dict(XtreamSource.source.__func__(inner), provider_name="One", providers=[*SPECS, dict(name="Old", folder="old")])
        cls.main = Main
        Main.setUpClass()
        cls.addClassCleanup(Main.tearDownClass)
        cls.addClassCleanup(cls.two.server_close)
        cls.addClassCleanup(cls.two.shutdown)
        cls.port, cls.web, cls.get, cls.open = Main.port, Main.web, staticmethod(Main.get), staticmethod(Main.open)
        cls.wait(lambda: cls.tuners() == [] and cls.tuners("old") == [], 90)

    @staticmethod
    def wait(what, seconds=15):
        end = time.time() + seconds
        while not what():
            if time.time() > end:
                raise AssertionError("it did not happen")
            time.sleep(0.05)

    @classmethod
    def tuners(cls, name="second-one"):
        code, body, _ = cls.get(f"/p/{name}/api/status.json")
        return [t for t in json.loads(body)["tuners"] if t["status"] not in ("IDLE", "DEAD")] if code == 200 else None

    @classmethod
    def kid(cls):
        import psutil
        return next(p for p in psutil.Process(cls.main.program.pid).children() if str(cls.main.dir / "providers/second-one/XCstream.json") in p.cmdline())

    def setUp(self):
        self.wait(lambda: self.tuners() == [] and not self.main.tuners(self.main), 135)   # one that was watched keeps its tuner for up to two minutes
        for p in (self.two, self.main.provider):
            with p.lock:
                p.asked.clear(), p.most.clear()
        self.two.sent = 0
        self.two.silent.clear(), self.two.left.clear()

    def tearDown(self):
        self.assertLessEqual(max(self.two.most.values(), default=0), 1)   # never two connections for one title

    def asks(self, path, port=None, source="127.0.0.1", **headers):
        c = http.client.HTTPConnection("127.0.0.1", port or self.web, timeout=30, source_address=(source, 0))
        c.request("GET", path, headers={k.replace("_", "-"): v for k, v in headers.items()})
        return c, c.getresponse()

    def test_signing_in_and_lists(self):
        for port in (self.port, self.web):
            for path, method, form in (("/player_api.php?username=Second-One&password=b", "GET", None), ("/player_api.php", "POST", "username=Second-One&password=b")):
                d = json.loads(self.get(path, port, method, form, Host="tv.test:99")[1])
                self.assertEqual((d["user_info"]["username"], d["user_info"]["password"], d["user_info"]["auth"], d["server_info"]["url"], d["server_info"]["port"]), ("Second-One", "b", 1, "tv.test", "99"))
            self.assertEqual(json.loads(self.get("/player_api.php?username=second-one&password=b", port)[1])["server_info"]["port"], str(port))
            for user, film in (("second-one", "Other Film"), ("old", "Other Film"), ("a", "The Film")):
                body = self.get(f"/player_api.php?username={user}&password=b&action=get_vod_streams", port)[1]
                self.assertEqual(json.loads(body)[0]["name"], film)
                self.assertNotIn(b"word", body)
        self.assertEqual(self.get("/player_api.php?username=away&password=b")[0], 503)
        self.assertEqual(self.get("/live/away/b/71.ts")[0], 503)

    def test_playlist_guide_and_every_address_in_them(self):
        text = self.get("/p/second-one/playlist.m3u")[1].decode()
        for path in ("/get.php?username=second-one&password=x&type=m3u_plus", "/playlist.m3u?username=second-one"):
            for port in (self.port, self.web):
                self.assertEqual(self.get(path, port)[1].decode(), text)
        guide, *rest = re.findall(r"http://[^\s\"]+", text)
        end = time.monotonic() + 30   # it is still being read when this test is the first
        while time.monotonic() < end and self.get(guide.partition(str(self.web))[2])[0] == 503:
            time.sleep(0.2)
        self.assertIn(b"Other Show", self.get(guide.partition(str(self.web))[2])[1])
        streams = [x for x in rest if "logos" not in x and x != guide]
        self.assertEqual(len(streams), 4)
        for address in streams:
            self.assertRegex(address, rf"^http://[^/:]+:{self.port}/live/second-one/xcstream/\d+\.ts$")
            self.assertEqual(self.get(address.partition(str(self.port))[2], self.port, "HEAD")[0], 200)
        private = self.kid().environ()["XC_PROXY_PORT"], self.kid().environ()["XC_DASHBOARD_PORT"]
        self.assertFalse([p for p in (*private, "5006", "5007") if f":{p}" in text])
        self.assertIn(b"Other Show", self.get("/xmltv.php?username=second-one&password=b")[1])
        self.assertIn(b"The Show", self.get("/xmltv.php?username=a&password=b")[1])
        self.assertIn(b"fetch('api/status.json'", self.get("/p/second-one/dashboard")[1])
        self.assertFalse(self.two.asked + self.main.provider.asked)

    def test_one_from_before_keeps_its_ports_and_addresses(self):
        text = self.get("/playlist.m3u", self.old[1])[1].decode()
        self.assertIn(f":{self.old[0]}/live/xcstream/xcstream/71.ts", text)
        self.assertEqual(self.get("/get.php?username=old&password=x", self.old[1])[1].decode(), text)
        self.assertIn(f":{self.port}/live/old/xcstream/71.ts", self.get("/p/old/playlist.m3u")[1].decode())

    def test_others_listen_on_this_computer_only(self):
        ports = [c.laddr for c in self.kid().net_connections("tcp") if c.status == "LISTEN"]
        self.assertEqual({a.ip for a in ports}, {"127.0.0.1"})

    @unittest.skipUnless(other_addresses(), "needs more addresses of this computer")
    def test_live_is_shared_and_the_same_as_at_the_direct_port(self):
        direct = int(self.kid().environ()["XC_PROXY_PORT"])
        got, held = {}, []
        for key, port, source in (("door", self.port, "127.0.0.1"), ("second", self.web, "127.0.0.3"), ("direct", direct, "127.0.0.4")):
            c, r = self.asks("/live/second-one/x/71.ts", port, source)
            self.assertEqual((r.status, r.headers["Content-Type"]), (200, "video/mp2t"))
            held.append((c, r))
            got[key] = b""
            for k, (_, answer) in zip(got, held):
                got[k] += answer.read(400000)
        for k, (_, answer) in zip(got, held):
            got[k] += answer.read(1200000)
        self.assertEqual(len(self.tuners()), 1)
        self.assertEqual(self.two.asked, ["/live/me/word/71.ts"])
        self.assertFalse(self.main.provider.asked)
        for k in ("second", "direct"):   # they begin a little later in the same video
            at = got["door"].find(got[k][:1880])
            self.assertGreaterEqual(at, 0, k)
            n = min(len(got["door"]) - at, len(got[k]))
            self.assertGreater(n, 400000)
            self.assertEqual(got["door"][at:at + n], got[k][:n], k)
        for c, r in held:
            r.close(), c.close()

    def test_movie_skips_and_parallel_ranges(self):
        held = []
        for at in (0, 9_000_000, 4_000_000, 123):
            c, r = self.asks("/movie/second-one/b/9.mp4", Range=f"bytes={at}-")
            held.append((c, r))
            self.assertEqual((r.status, r.headers["Content-Range"]), (206, f"bytes {at}-{len(OTHER) - 1}/{len(OTHER)}"))
            self.assertEqual(r.read(70000), OTHER[at:at + 70000])
            self.assertEqual(len(self.tuners()), 1)
        self.assertEqual(held[-1][1].read(), OTHER[123 + 70000:])
        for c, r in held:
            r.close(), c.close()
        self.assertEqual(self.get("/movie/second-one/b/9.mp4")[1], OTHER)
        code, body, headers = self.get("/movie/second-one/b/9.mp4", None, "HEAD")
        self.assertEqual((code, body, headers["Content-Length"]), (200, b"", str(len(OTHER))))
        wrong = []

        def part(n):
            for i in range(n, 120, 6):
                a = i * 65536
                code, body, _ = self.get("/movie/second-one/b/9.mp4", Range=f"bytes={a}-{a + 65535}")
                if (code, body) != (206, OTHER[a:a + 65536]):
                    wrong.append((i, code, len(body)))
        threads = [threading.Thread(target=part, args=(n,)) for n in range(6)]
        [t.start() for t in threads], [t.join() for t in threads]
        self.assertEqual(wrong, [])
        self.assertFalse(self.main.provider.asked)
        self.assertEqual(self.get("/movie/a/b/9.mp4")[1], FILE)   # the first one's movie with this number is another

    def test_catch_up(self):
        for path in ("/timeshift/second-one/b/60/2026-12-28:18-30/71.ts", "/streaming/timeshift.php?username=second-one&password=b&stream=71&start=2026-12-28:18-30&duration=60"):
            self.assertEqual(self.get(path)[1], OTHER)
        self.assertEqual([p.split("?")[0] for p in self.two.asked], ["/timeshift/me/word/60/2026-12-28:18-30/71.ts", "/streaming/timeshift.php"])

    def test_hls_movie(self):
        for port in (self.port, self.web):
            text = self.get("/movie/second-one/b/8.m3u8", port)[1].decode()
            pieces = re.findall(r"(?m)^http://127\.0\.0\.1:(\d+)(\S+)", text)
            self.assertEqual({p for p, _ in pieces}, {str(port)})
            for n, (_, path) in enumerate(pieces):
                self.assertTrue(path.startswith("/p/second-one/piece/"))
                self.assertEqual(self.get(path, port)[1], b"G" + bytes([100 + n]) * 2000000)
            self.assertEqual(self.get(pieces[0][1].replace("seg", "sec"), port)[0], 403)
        self.assertEqual(len(self.tuners()), 1)

    def leaving(self, path, read, hold=0):
        """The provider's connection is closed within a second, and the tuner is given back as at the direct port."""
        direct = int(self.kid().environ()["XC_PROXY_PORT"])
        took = {}
        for port in (direct, self.port):
            for how in ("close", "half", "reset"):
                self.wait(lambda: self.tuners() == [], 135)
                with socket.create_connection(("127.0.0.1", port), 20) as c:
                    c.sendall(f"GET {path} HTTP/1.1\r\nHost: a\r\n\r\n".encode())
                    got = 0
                    while got < read:
                        got += len(c.recv(65536))
                    self.wait(lambda: self.open_at_provider())
                    time.sleep(hold)
                    if how == "reset":
                        c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\1\0\0\0\0\0\0\0")
                    began = time.monotonic()
                    if how == "half":
                        c.shutdown(socket.SHUT_WR)
                        if "/6." in path or "/71." in path:   # one that still reads may have the rest
                            c.close()
                    else:
                        c.close()
                    self.wait(lambda: not self.open_at_provider(), 10)
                    took[port, how] = time.monotonic() - began
        if os.environ.get("XCSTREAM_SHOW"):
            print(path, hold, {f"{'door' if p == self.port else 'direct'} {h}": round(t, 2) for (p, h), t in took.items()})
        self.assertLess(max(took[self.port, h] for h in ("close", "half", "reset")), 2.5 if "/live/" in path else 1, (path, hold, took))   # live looks once a second, and can just miss it

    def test_leaving_before_there_is_video(self):
        self.leaving("/live/second-one/x/13.ts", 0)

    def test_leaving_live(self):
        self.leaving("/live/second-one/x/71.ts", 300000)

    def test_leaving_a_movie(self):
        self.leaving("/movie/second-one/x/7.mp4", 5000)

    def test_leaving_a_large_movie(self):
        self.leaving("/movie/second-one/x/6.mp4", 65536)

    def test_leaving_a_large_movie_later(self):
        self.leaving("/movie/second-one/x/6.mp4", 65536, 1.5)

    def open_at_provider(self):
        from made_up_provider import closed
        with self.two.lock:
            return [p for p, c in self.two.open if not closed(c)]

    def test_a_slow_player_slows_the_provider_down(self):
        import psutil
        process = psutil.Process(self.main.program.pid)
        before = process.memory_info().rss
        c, r = self.asks("/movie/second-one/b/6.mp4")
        got = r.read(1 << 20)
        time.sleep(3)
        sent = self.two.sent
        time.sleep(1)
        self.assertEqual(self.two.sent, sent)
        self.assertLess(sent, 40 << 20)
        self.assertLess(process.memory_info().rss - before, 8 << 20)
        got += r.read(64 << 20)
        self.assertEqual(got, (OTHER * 7)[:65 << 20])
        r.close(), c.close()

    def test_one_that_is_killed_while_it_plays(self):
        c, r = self.asks("/movie/second-one/b/6.mp4")
        r.read(1 << 20)
        first = self.asks("/live/a/b/71.ts", self.port)
        first[1].read(200000)
        self.kid().kill()
        began = time.monotonic()
        with self.assertRaises((http.client.IncompleteRead, ConnectionError)):
            r.read()
        self.assertLess(time.monotonic() - began, 3)
        began = time.monotonic()
        code, body, _ = self.get("/movie/second-one/b/9.mp4")
        self.assertEqual(code, 503)
        self.assertIn(body, (b"Second One is not running.\n", b"Second One does not answer.\n"))   # the second for a moment, until its end is seen
        self.assertLess(time.monotonic() - began, 0.5)
        self.assertEqual(len(first[1].read(200000)), 200000)   # no matter to the first
        first[1].close(), first[0].close(), c.close()
        self.assertFalse([p for p in self.main.provider.asked if "movie" in p])
        self.wait(lambda: self.tuners() == [], 135)
        self.assertEqual(self.get("/movie/second-one/b/9.mp4")[1], OTHER)

    def test_many_quick_requests(self):
        began = time.monotonic()
        for i in range(300):
            a = i * 30000
            code, body, _ = self.get("/movie/second-one/b/9.mp4", Range=f"bytes={a}-{a + 29999}")
            self.assertEqual((code, body), (206, OTHER[a:a + 30000]))
        one_by_one, wrong = time.monotonic() - began, []

        def ask():
            try:
                if self.get("/get.php?username=second-one&password=b")[0] != 200:
                    wrong.append("status")
            except OSError as exc:
                wrong.append(exc)
        began = time.monotonic()
        for _ in range(3):   # 100 at once: a Mac keeps no more than 128 waiting, and refuses the others
            threads = [threading.Thread(target=ask) for _ in range(100)]
            [t.start() for t in threads], [t.join() for t in threads]
        self.assertEqual(wrong, [])
        self.assertLess(one_by_one, 15)
        self.assertLess(time.monotonic() - began, 10)

    @unittest.skipUnless(other_addresses(), "needs more addresses of this computer")
    def test_players_are_told_apart_and_cannot_lie(self):
        held = [self.asks("/movie/second-one/b/6.mp4", source="127.0.0.2", X_Forwarded_For=lie, XCstream_Player=lie) for lie in ("9.9.9.1", "9.9.9.2")]
        for _, r in held[1:]:
            r.read(100000)
        self.assertEqual(len(self.tuners()), 1)   # one player, whatever it says, so one tuner and one connection
        held.append(self.asks("/movie/second-one/b/9.mp4", source="127.0.0.5"))
        self.wait(lambda: len(self.tuners()) == 2)
        for c, r in held:
            r.close(), c.close()
        self.assertEqual(self.get("/engine/71?username=second-one")[0], 404)

    def test_strange_requests_at_the_real_ports(self):
        for port in (self.port, self.web):
            for request, then in ((b"GET /live/second-one/x/" + b"7" * 200000 + b" HTTP/1.1\r\n\r\n", b"414"), (b"GET http://[x/live/second-one/b/71.ts HTTP/1.1\r\n\r\n", b""),
                                  (b"GET /get.php?username=second-one HTTP/1.1\r\n" + b"A: b\r\n" * 150 + b"\r\n", b"431"), (b"GET /get.php?username=second-one HTTP/9.9\r\n\r\n", b"505"),
                                  (b"GET http://h:1/get.php?username=second-one HTTP/1.1\r\n\r\n", b"200"), (b"GET //get.php?username=%53econd%2done HTTP/1.0\r\n\r\n", b"200"),
                                  (b"GET /get.php?username=second-one HTTP/1.1\r\n\r\nGET /get.php?username=a HTTP/1.1\r\n\r\n", b"200"), (b"\0\1\2\r\n\r\n", b"400")):
                with socket.create_connection(("127.0.0.1", port), 20) as c:
                    data = b""
                    try:
                        c.sendall(request)
                        while more := c.recv(65536):
                            data += more
                    except ConnectionError:
                        pass
                    if then == b"414" and not data:
                        continue   # it was answered while it was still being sent
                    self.assertEqual((data[9:12] if then != b"400" else re.search(rb"40\d|$", data)[0][:1] and b"400"), then, (request[:60], data[:80]))
                    self.assertNotIn(b"/xcstream/xcstream/", data)
                    self.assertLessEqual(data.count(b"#EXTM3U"), 1)
        self.assertEqual(self.get("/health")[0], 200)


if __name__ == "__main__":
    unittest.main()
