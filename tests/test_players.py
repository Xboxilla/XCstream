"""Movies, episodes, catch-up, Xtream and shared live: in the real program with a made-up provider, and in parts."""
import http.client
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest

from made_up_provider import FILE, Program
from test_fixes import Live


class Base(Program):
    LATE, SOON = (0.05, 0.4, 0.9), (0.02, 0.1, 0.3)   # seconds after which a player closes
    TUNERS = 2

    # ---- the same for each source
    def test_playlist(self):
        text = self.get("/playlist.m3u")[1].decode()
        self.assertEqual(text, self.get("/get.php?username=a&password=b", self.port)[1].decode())
        self.assertIn('group-title="News"', text)
        self.assertIn('group-title="Sport, Live"', text)
        self.assertRegex(text, r'catchup="xc" catchup-days="3".*,News, Local\nhttp://[^/]+/live/xcstream/xcstream/' + self.NEWS + r"\.ts\n")
        self.assertRegex(text, r",Sport\nhttp://[^/]+/live/xcstream/xcstream/5\.ts\n")
        self.assertNotIn("xc-", text)   # numbers and guide IDs are the provider's, so groups and favorites stay
        self.assertIn('tvg-id="sport"', text)
        if self.WATCH == "xc-71":
            self.assertRegex(text, r'tvg-chno="101".*,News, Local')
        self.assertNotIn("me/word", text)

    def test_signing_in_and_lists(self):
        for port in (self.port, self.web):
            code, body, _ = self.get("/player_api.php?username=a&password=b", port, Host="tv.test:99")
            d = json.loads(body)
            self.assertEqual((code, d["user_info"]["username"], d["server_info"]["url"], d["server_info"]["port"]), (200, "a", "tv.test", "99"))
        posted = json.loads(self.get("/player_api.php", method="POST", body="username=a&password=b")[1])
        self.assertEqual(posted["user_info"]["auth"], 1)
        rows = json.loads(self.get("/player_api.php?username=a&password=b&action=get_live_streams")[1])
        self.assertEqual([str(r["stream_id"]) for r in rows], [self.NEWS, "5", "12", "13"] + (["14"] if self.WATCH == "news" else []))
        movies = self.get("/player_api.php?username=a&password=b&action=get_vod_streams")[1]
        self.assertNotIn(b"word", movies.replace(b"\\/", b"/"))
        self.assertEqual(json.loads(movies)[0]["name"], "The Film")
        self.assertIn(b"The Show", self.get("/xmltv.php?username=a&password=b")[1])

    def test_movie_and_skipping_are_one_tuner_and_one_connection(self):
        movie, held = f"/movie/a/b/{self.MOVIE}.mp4", []
        for at in (0, 9_000_000, 4_000_000, 123):
            c, r = self.open(movie, Range=f"bytes={at}-")
            held.append((c, r))   # left open, as some players do
            self.assertEqual((r.status, r.headers["Content-Range"]), (206, f"bytes {at}-{len(FILE) - 1}/{len(FILE)}"))
            self.assertEqual(r.read(70000), FILE[at:at + 70000])
            self.assertEqual([t["status"] for t in self.tuners()], ["PASS"])
        self.until(lambda: self.tuners()[0]["title"] == "The Film")
        self.assertEqual((self.tuners()[0]["display_status"], self.tuners()[0]["channel"]), ("● VOD", "Movie"))
        time.sleep(3)   # the Watchdog leaves it alone
        self.assertEqual([t["status"] for t in self.tuners()], ["PASS"])
        for c, r in held:
            r.close(), c.close()
        self.assertEqual(max(self.provider.most.values()), 1)
        self.until(lambda: not self.tuners(), 6)

    def test_catch_up(self):
        code, body, _ = self.get(f"/timeshift/a/b/60/2026-01-02:03-04/{self.NEWS}.ts")
        self.assertEqual((code, body), (200, FILE))
        self.assertEqual(self.provider.asked, ["/timeshift/me/word/60/2026-01-02:03-04/71.ts"])
        self.until(lambda: self.tuners()[0]["title"].startswith("The Show, Fri Jan 2, "))
        self.assertEqual((self.tuners()[0]["display_status"], self.tuners()[0]["channel"]), ("● CATCH-UP", "News, Local"))

    def large_parts(self, path, kind, page, title):
        """A player that takes 20 MB at once, closes, plays that from its memory, and asks for the next part."""
        self.provider.large.set()
        self.addCleanup(self.provider.large.clear)
        part, size, begun = 20 << 20, 6 * len(FILE), len((self.dir / "log").read_text(errors="replace"))
        other, rows = self.open("/live/a/b/5.ts", X_Forwarded_For="10.0.0.1"), []
        row = lambda: [(t["id"], t["title"]) for t in self.tuners() if t["display_status"] == page]
        for at in (0, part):
            code, body, _ = self.get(path, Range=f"bytes={at}-{at + part - 1}")
            self.assertEqual((code, len(body)), (206, part))
            self.until(lambda: row() and row()[0][1].startswith(title))
            end = time.time() + 6   # longer than LINGER
            while time.time() < end:
                rows += row() or [None]
                self.assertNotIn(f"/{path.split('/')[1]}/", "".join(self.still_open()))
                time.sleep(.5)
            before = len(self.provider.asked)
            for wanted in (f"/movie/a/b/{self.MOVIE}.mp4", f"/live/a/b/{self.NEWS}.ts"):
                self.assertEqual(self.get(wanted, X_Forwarded_For="10.0.0.9")[0], 503)   # whoever watches keeps it
            self.assertEqual(len(self.provider.asked), before)
        self.assertEqual(self.get(path, Range=f"bytes={2 * part}-")[0], 206)
        log = [line for line in (self.dir / "log").read_text(errors="replace")[begun:].splitlines() if f"{kind}: " in line]
        self.assertEqual((len(set(rows)), sum("STARTED" in x for x in log), sum("STOPPED" in x for x in log)), (1, 1, 0), log)
        self.assertEqual(max(n for asked, n in self.provider.most.items() if not asked.startswith("/live/")), 1)
        c, r = self.open(f"/live/a/b/{self.NEWS}.ts")   # the same player goes on to live
        self.assertEqual((r.status, row(), self.provider.overlaps), (200, [], 0))
        for x in (r, c, other[1], other[0]):
            x.close()

    def test_when_full_the_provider_is_not_asked(self):
        held = [self.open(f"/movie/a/b/{self.MOVIE}.mp4", X_Forwarded_For=f"10.0.0.{i}") for i in range(self.TUNERS)]
        self.assertEqual([r.status for _, r in held], [200] * self.TUNERS)
        before = len(self.provider.asked)
        for path in (f"/movie/a/b/{self.MOVIE}.mp4", f"/live/a/b/{self.NEWS}.ts"):
            code, _, headers = self.get(path, X_Forwarded_For="10.0.0.9")
            self.assertEqual(code, 503)
        self.assertEqual(len(self.provider.asked), before)
        for c, r in held:
            r.close(), c.close()

    def test_live_is_shared(self):
        a = self.open(f"/live/a/b/{self.NEWS}.ts", X_Forwarded_For="10.0.0.1")
        self.assertEqual(a[1].status, 200)
        got = a[1].read(188 * 2000)
        self.assertEqual(got[::188], b"G" * 2000)
        b = self.open(f"/watch/{self.WATCH}", self.port)
        self.assertEqual(b[1].read(188 * 500)[::188], b"G" * 500)
        self.until(lambda: [t["status"] for t in self.tuners()] == ["STREAMING"])
        self.assertEqual(self.provider.now["/live/me/word/71.ts"], 1)
        a[1].close(), a[0].close()
        self.assertEqual(len(b[1].read(188 * 500)), 188 * 500)
        self.assertEqual(len(self.tuners()), 1)
        b[1].close(), b[0].close()
        self.assertIn("Peer 10.0.0.1 requested stream", (self.dir / "log").read_text())

    def test_again_at_once_is_one_connection(self):
        """A player that hangs up and asks again, at any moment of the closing."""
        for pause in (0, 0.2, 0.55, 0.8, 1.2):
            c, r = self.open(f"/live/a/b/{self.NEWS}.ts")
            r.read(188 * 300)
            r.close(), c.close()
            time.sleep(pause)
            c, r = self.open(f"/live/a/b/{self.NEWS}.ts")
            self.assertEqual((r.status, len(r.read(188 * 300))), (200, 188 * 300), pause)
            r.close(), c.close()
        self.assertEqual(self.provider.most["/live/me/word/71.ts"], 1)

    def test_live_is_closed_before_its_catch_up_is_opened(self):
        c, r = self.open(f"/live/a/b/{self.NEWS}.ts")
        r.read(188 * 300)
        r.close(), c.close()
        self.assertEqual(self.get(f"/timeshift/a/b/60/2026-01-02:03-04/{self.NEWS}.ts", Range="bytes=0-9")[1], FILE[:10])
        self.assertEqual(self.provider.overlaps, 0)
        c, r = self.open(f"/live/a/b/{self.NEWS}.ts")   # and back
        self.assertEqual(r.status, 200)
        r.close(), c.close()
        self.assertEqual(self.provider.overlaps, 0)

    def test_a_player_that_closes_live_late_or_while_tuning(self):
        catch_up = f"/timeshift/a/b/60/2026-01-02:03-04/{self.NEWS}.ts"
        for first, then in ((f"/live/a/b/{self.NEWS}.ts", catch_up), (catch_up, f"/live/a/b/{self.NEWS}.ts")):
            for late in self.LATE:
                c, r = self.open(first)
                r.read(188 * 100)
                threading.Timer(late, lambda r=r, c=c: (r.close(), c.close())).start()
                c, r = self.open(then)
                self.assertEqual(r.status, 200)
                r.close(), c.close()
                self.assertEqual(self.provider.overlaps, 0, (first, late))
                self.until(lambda: not self.tuners())
        for soon in self.SOON:   # it has not even an answer yet
            h = http.client.HTTPConnection("127.0.0.1", self.web, timeout=30)
            h.request("GET", f"/live/a/b/{self.NEWS}.ts")
            time.sleep(soon)
            h.close()
            self.assertEqual(self.get(catch_up, Range="bytes=0-9")[1], FILE[:10])
            self.until(lambda: not self.tuners())
        self.assertEqual(self.provider.overlaps, 0)

    def test_hdhomerun_shares_the_tuner_too(self):
        lineup = {x["GuideName"]: x["URL"] for x in json.loads(self.get("/lineup.json", self.port)[1])}
        path = re.sub("^http://[^/]+", "", lineup["News, Local"])
        a = self.open(f"/live/a/b/{self.NEWS}.ts", X_Forwarded_For="10.0.0.1")
        a[1].read(188 * 500)
        b, d = self.open(path, self.port), self.open(path, self.port)
        for _, r in (b, d):
            self.assertEqual(r.read(188 * 300)[::188], b"G" * 300)
        self.assertEqual((len(self.tuners()), self.provider.most["/live/me/word/71.ts"]), (1, 1))
        for c, r in (a, b, d):
            r.close(), c.close()

    def test_changing_the_channel_with_the_last_tuner(self):
        held = [self.open(f"/movie/a/b/{self.MOVIE}.mp4", X_Forwarded_For=f"10.0.0.{i}") for i in range(self.TUNERS - 1)]
        for late in (False, True):   # some players open the new one before they close the old one
            c, r = self.open(f"/live/a/b/{self.NEWS}.ts")
            r.read(188 * 300)
            close = lambda r=r, c=c: (r.close(), c.close())
            threading.Timer(0.4, close).start() if late else close()
            c, r = self.open("/live/a/b/5.ts")
            self.assertEqual(r.status, 200, late)
            r.close(), c.close()
        for c, r in held:
            r.close(), c.close()

    def test_a_recording_is_not_ended_for_another_channel(self):
        held = [self.open(f"/movie/a/b/{self.MOVIE}.mp4", X_Forwarded_For=f"10.0.0.{i}") for i in range(self.TUNERS - 1)]
        a, b = self.open(f"/live/a/b/{self.NEWS}.ts")
        self.assertEqual(self.get("/live/a/b/5.ts")[0], 503)
        self.assertEqual(len(b.read(188 * 3000)), 188 * 3000)
        for c, r in (*held, (a, b)):
            r.close(), c.close()

    def test_from_a_movie_to_live_with_the_last_tuner(self):
        other = self.open(f"/movie/a/b/{self.MOVIE}.mp4", X_Forwarded_For="10.0.0.1")
        self.assertEqual(self.get(f"/movie/a/b/{self.MOVIE}.mp4", Range="bytes=0-9")[1], FILE[:10])
        self.assertEqual(len(self.tuners()), 2)
        c, r = self.open(f"/live/a/b/{self.NEWS}.ts")
        self.assertEqual(r.status, 200)
        for x in (r, c, other[1], other[0]):
            x.close()

    def test_what_is_not_there(self):
        for path, code in (("/live/a/b/12345.ts", 404), ("/watch/nothing", 404), ("/piece/" + "0" * 32 + "/movie/9/http/host/x", 403), ("/nothing", 404)):
            self.assertEqual(self.get(path, self.port)[0], code, path)
        self.assertEqual(self.get(f"/watch/{self.WATCH}", self.port, "HEAD")[0], 200)
        self.assertFalse(self.tuners() or self.provider.asked)

    def test_logins_stay_out_of_the_log(self):
        self.get("/movie/someone/secretword/999.mp4")
        self.get("/someone/secretword/999", self.port)
        self.get("/player_api.php?username=someone&password=secretword")
        time.sleep(1)
        self.assertNotIn("secretword", "".join(p.read_text(errors="replace") for p in self.dir.glob("log*")))


class XtreamSource(Base, unittest.TestCase):
    NEWS, MOVIE, WATCH = "71", "9", "xc-71"

    @classmethod
    def source(cls):
        return dict(live_source="xtream", xtream_server=cls.provider.here, xtream_username="me", xtream_password="word", epg_source="xtream")

    @staticmethod
    def path(channel):
        return f"/live/a/b/{dict(news=71, files=12, closed=13).get(channel, 5)}.ts"

    test_a_player_that_leaves_before_there_is_video_frees_the_tuner = Live.test_a_player_that_leaves_before_there_is_video_frees_the_tuner   # the others play in the engine, as there

    def test_catch_up_in_large_parts_plays_all_the_time(self):
        self.large_parts(f"/timeshift/a/b/60/2026-01-02:03-04/{self.NEWS}.ts", "Catch-up", "● CATCH-UP", "The Show")

    def test_logo_with_the_user_name_in_a_word(self):
        self.assertIn('tvg-logo="http://logos/me-tv.png"', self.get("/playlist.m3u")[1].decode())


class M3USource(Base, unittest.TestCase):
    LATE, SOON = (0.4,), (0.1,)
    NEWS, MOVIE, WATCH = "71", "9", "news"

    @classmethod
    def source(cls):
        return dict(live_source="m3u", m3u_path=cls.provider.here + "/list.m3u", epg_source="xmltv", xmltv_path=cls.provider.here + "/xmltv.php", epg_poll_interval=5)

    def test_a_channel_with_a_new_address_goes_on_there(self):
        """The provider changes the address of a channel while it is recorded, and the old one ends."""
        c, r = self.open("/watch/files", self.port)
        r.read(188 * 500)
        self.provider.moved.set()
        self.addCleanup(self.provider.moved.clear)
        end = time.time() + 45
        while time.time() < end and "/live/me/word/912.ts" not in self.provider.asked:
            r.read1(65536)
        self.assertIn("/live/me/word/912.ts", self.provider.asked)
        self.assertEqual(len(r.read(188 * 500)), 188 * 500)
        r.close(), c.close()

    def test_a_movie_in_large_parts_plays_all_the_time(self):
        self.large_parts(f"/movie/a/b/{self.MOVIE}.mp4", "Movie", "● VOD", "The Film")

    def test_movie_in_the_playlist_goes_around_the_engine(self):
        self.assertRegex(self.get("/playlist.m3u")[1].decode(), r",The Film\nhttp://[^/]+/movie/xcstream/xcstream/9\.mp4\n")


class Terminal(unittest.TestCase):
    """The pages for VOD and catch-up."""

    def test_columns_fill_the_width_and_titles_get_the_room(self):
        import xcstream_main as m
        row = dict(tid="T1", since=time.monotonic(), kind="movie", title="A long title " * 9, show="The Show", channel="News", aired="Wed Dec 30, 18:30",
                   player="192.168.100.200", part=0.5, speed=1e6)
        for page in ("VOD", "CATCH-UP"):
            for columns in (60, 80, 100, 140, 220):
                lines = m._terminal_page_lines([row], page, columns, 5)
                self.assertEqual(len(lines), 9)   # as high as the page of live, so nothing below it jumps
                for line in (*lines[:4], lines[-1]):
                    self.assertEqual(m._terminal_width(line), columns - 2, (page, columns, line))
                self.assertEqual("192.168.100.200" in lines[3], columns >= 100, (page, columns))   # less important than the title
                self.assertIn("50%", lines[3])
                self.assertIn("long title" if page == "VOD" else "The Show", lines[3])
        self.assertIn("No movie", m._terminal_page_lines([], "VOD", 100, 5)[3])

    def test_counts_are_on_every_page(self):
        import xcstream_main as m
        for page in ("LIVE", "VOD", "CATCH-UP"):
            text = m.strip_ansi(m._terminal_tabs({"LIVE": 2, "VOD": 1}, page))
            self.assertEqual(text.split(), "L Live 2 V VOD 1 C Catch-up 0 I Login Info".split())

    @unittest.skipIf(os.name == "nt", "needs a pseudo-terminal")
    def test_keys(self):
        import pty
        from xcstream.terminal import TerminalProtection
        master, slave = pty.openpty()
        with os.fdopen(slave, "r") as stream:
            t = TerminalProtection(stream)
            t.enable()
            self.assertTrue(t.read_keys())
            self.assertEqual(t.key(0.05), "")
            os.write(master, b"v")
            self.assertEqual(t.key(1), "v")   # without Enter
            t.restore()
            os.write(master, b"v")
            self.assertEqual(t.key(0.1), "")   # lines again, as it was before
        os.close(master)


class Joined(unittest.TestCase):
    """players.py with a lineup, without the program."""

    def players(self, folder, **cfg):
        from types import SimpleNamespace
        from xcstream.players import Players
        self.asked = []
        cfg = SimpleNamespace(**{**dict(live_source="m3u", m3u_path="http://h/list.m3u", xmltv_path="", epg_source="none", xtream_epg_enabled=False, standard_m3u_enabled=True,
                                        upstream_user_agent="", available_tuners=2), **cfg})
        return Players(cfg, folder, "http://e", take=lambda n: 1, give=lambda t: None, rename=lambda t, n: None, free=lambda: True, guide=bytes,
                       rewrite=lambda: self.asked.append("rewrite"))

    def read(self, players, folder, text):
        import xcstream_main as m
        path = Path(folder) / "list.m3u"
        path.write_text("#EXTM3U\n" + text)
        lineup = m.load_m3u(str(path))
        lineup = players.refresh(path, lineup)
        players.use()
        return lineup

    def test_an_id_that_moves_to_another_channel_is_not_shared(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as d:
            p, h = self.players(d), SimpleNamespace(command="GET", client_address=("10.0.0.1", 1), headers={}, connection=SimpleNamespace(getsockname=lambda: ("127.0.0.1", 2)))
            p.shared.watch = lambda h, address: self.asked.append(address)
            a = '#EXTINF:-1 tvg-id="s",A\nhttp://h/live/me/word/71.ts\n'
            self.read(p, d, a)
            p.watch(h, p.numbers["71"])
            self.read(p, d, '#EXTINF:-1 tvg-id="s",New\nhttp://h/live/me/word/88.ts\n' + a)
            self.assertEqual((p.numbers["88"], p.numbers["71"]), ("s", "s_2"))
            p.watch(h, "s")
            self.assertNotEqual(*self.asked)
            self.assertEqual(self.asked[0].partition("?")[2], p.streams["s_2"])   # A is the same stream still
            p.shared.channels[self.asked[0]] = object()   # it still plays under its earlier ID
            p.watch(h, "s_2")
            self.assertEqual(self.asked[2], self.asked[0])

    def test_ids_stay_when_the_list_changes(self):
        rows = {"A": "http://h/live/me/word/71.ts", "B": "http://h/x/b.ts", "C": "http://h/x/c.ts?key=1", "D": "http://h/x/d.ts"}
        text = lambda names: "".join(f"#EXTINF:-1{' tvg-chno=' + chr(34) + '7' + chr(34) if n == 'D' else ''},{n}\n{rows[n]}\n" for n in names)
        with tempfile.TemporaryDirectory() as d:
            ids = lambda lineup: {e["name"]: i for i, e in lineup.items()}
            p = self.players(d)
            first = ids(self.read(p, d, text("ABCD")))
            self.assertEqual((first["A"], first["D"]), ("xc-71", "7"))   # one with a number of its own keeps that
            rows["N"], rows["C"] = "http://h/x/n.ts", "http://h/x/c.ts?key=2"
            for p in (p, self.players(d)):   # also after a restart
                self.assertEqual({k: v for k, v in ids(self.read(p, d, text("NDCBA"))).items() if k != "N"}, first)
            self.assertNotIn("by_place", (Path(d) / "list.m3u").read_text())

    def test_one_address_twice_and_a_bad_line(self):
        with tempfile.TemporaryDirectory() as d:
            p = self.players(d)
            lineup = self.read(p, d, "".join(f"#EXTINF:-1 group-title=\"{g}\",{n}\n{u}\n" for g, n, u in (
                ("One", "A", "http://h/live/me/word/40.ts"), ("Two", "A again", "http://h/live/me/word/40.ts"), ("One", "Bad", "http://[SERVER]/live/x/y/5.ts"))))
            self.assertEqual({p.numbers[str(r["stream_id"])] for r in p.source.lists["get_live_streams"]}, {"xc-40"})
            self.assertEqual(len(p.source.lists["get_live_streams"]), 2)
            for channel, entry in lineup.items():
                p.entry(channel, entry, entry["raw_attrs"])
            p = self.players(d, m3u_path="http://h/get.php?username=me&password=word")   # taken as a login
            self.read(p, d, "#EXTINF:-1,Bad\nhttp://[SERVER]/live/x/y/5.ts\n#EXTINF:-1,A\nhttp://h/me/word/40\n")
            self.assertEqual(p.numbers, {"40": "xc-40"})

    def test_one_stream_twice_is_shared(self):
        with tempfile.TemporaryDirectory() as d:
            p = self.players(d, live_source="xtream", xtream_server="http://h/iptv", xtream_username="me", xtream_password="word")
            p.learn_groups = lambda: None
            row = {"url": "http://h/iptv/live/me/word/71.ts", "raw_attrs": {}, "name": "A"}
            p.refresh(None, {"xc-71": row, "xc-71_2": dict(row, name="A again"), "xc-5": dict(row, url="http://h/iptv/live/me/word/5.ts")})
            p.use()
            self.assertEqual(p.streams["xc-71"], p.streams["xc-71_2"])
            self.assertNotEqual(p.streams["xc-71"], p.streams["xc-5"])
            self.assertEqual({p.entry(c, row, {})[1] for c in ("xc-71", "xc-71_2")}, {"/live/xcstream/xcstream/71.ts"})

    def test_one_number_on_two_servers_is_two_channels(self):
        with tempfile.TemporaryDirectory() as d:
            for link in ("http://h/get.php?username=me&password=word", "http://h/list.m3u"):
                p = self.players(Path(d), m3u_path=link)
                there = ("http://h/live/me/word/71.ts", "http://h2/live/me/word/71.ts", "http://h/hls/sport/71.ts", "http://h/live/me/word/71.m3u8")
                lineup = self.read(p, d, "".join(f'#EXTINF:-1 tvg-id="c{i}",{i}\n{u}\n' for i, u in enumerate(there)))
                self.assertEqual(len({p.streams[f"c{i}"] for i in range(3)}), 3, link)
                for channel in list(lineup)[:3]:
                    self.assertEqual(p.first[p.streams[channel]], channel)
                    self.assertEqual(p.current(p.streams[channel]), lineup[channel]["url"])

    def test_what_is_on_a_stream_never_becomes_another_channel(self):
        """The same number on two servers, while the list is put in another order and one is taken out."""
        import itertools
        rows = {"A": "http://h/live/me/word/71.ts", "B": "http://h2/live/me/word/71.ts", "C": "http://h/hls/sport/71.ts", "D": "http://h/live/me/word/5.ts"}
        for link in ("http://h/get.php?username=me&password=word", "http://h/list.m3u"):
            with tempfile.TemporaryDirectory() as d:
                p, marks = self.players(d, m3u_path=link), {}
                for some in (x for n in (4, 3, 2) for x in itertools.permutations("ABCD", n)):
                    lineup = self.read(p, d, "".join(f"#EXTINF:-1,{n}\n{rows[n]}\n" for n in some))
                    ids = {e["name"]: i for i, e in lineup.items()}
                    for n in some:
                        self.assertEqual(marks.setdefault(n, p.streams[ids[n]]), p.streams[ids[n]], (link, some))
                        self.assertEqual(p.current(marks[n]), rows[n])
                    for n in marks.keys() - set(some):
                        self.assertIsNone(p.current(marks[n]))
                    if link.count("get.php") and "A" in some and len({"B", "C"} & set(some)):
                        self.assertEqual(p.urls[p.numbers["71"]], rows["A"])   # that number is in players for good

    def test_every_address_in_the_playlist_leads_to_its_channel(self):
        mine, other = "http://h/live/me/word/71.ts", "http://h2/live/you/pass/71.ts"
        for rows, owner in (((mine, "http://h/me/word/71.ts"), 1), ((other, "http://h3/live/you/pass/71.ts"), None), ((other, "http://cdn/live/me/word/71.ts"), 1),
                            (("http://cdn/live/me/word/71.ts", "http://cdn2/live/me/word/71.ts"), None), ((other,), 0), ((other, mine), 1)):
            with tempfile.TemporaryDirectory() as d:
                p = self.players(d, m3u_path="http://h/get.php?username=me&password=word")
                lineup = self.read(p, d, "".join(f"#EXTINF:-1,{i}\n{u}\n" for i, u in enumerate(rows)))
                for channel, e in lineup.items():
                    path = p.entry(channel, e, {})[1]
                    there = p.numbers[path.split("/")[-1][:-3]] if path.startswith("/live/") else path[len("/watch/"):]
                    self.assertEqual(lineup[there]["url"], e["url"], (rows, path))
                self.assertEqual(p.urls.get(p.numbers.get("71")), None if owner is None else rows[owner], rows)

    def test_numbers_when_places_move_up(self):
        with tempfile.TemporaryDirectory() as d:
            p, text = self.players(d), lambda names: "".join(f"#EXTINF:-1,{n}\nhttp://h/play/{i}/x.ts\n" for i, n in enumerate(names))
            first = {e["name"]: i for i, e in self.read(p, d, text("ABCD")).items()}
            for names in ("ACD", "ABCD", "CD", "NABCD"):
                now = {e["name"]: i for i, e in self.read(p, d, text(names)).items()}
                self.assertEqual({n: i for n, i in now.items() if n != "N"}, {n: first[n] for n in names if n != "N"}, names)

    def test_a_password_that_ends_in_a_percent_sign(self):
        from xcstream.catalog import Xtream
        for word in ("word%", "50%25", "a b+c%"):
            from urllib.parse import quote
            x, there = Xtream("http://h", "me", word), f"http://h/hls/me_{quote(word, safe='')}/1.ts"
            self.assertEqual(x.show(x.hide(there)), there)

    def test_names_that_are_swapped_never_lead_to_another_channel(self):
        import random
        rnd = random.Random(4)
        with tempfile.TemporaryDirectory() as d:
            for _ in range(60):
                (Path(d) / "x").unlink(missing_ok=True)
                p, names, held = self.players(d), list("ABCDE"), {}
                for _ in range(8):
                    rnd.shuffle(names)
                    self.read(p, d, "".join(f"#EXTINF:-1,{n}\nhttp://h/play/{i}/x.ts\n" for i, n in enumerate(names)))
                    now = {n: e["name"] for n, e in p.source.items.items()}
                    self.assertEqual(len(set(now.values())), 5)
                    self.assertFalse({n for n in now if held.get(n, now[n]) != now[n]}, (held, now))
                    held = now

    def test_a_server_in_a_folder(self):
        text = "".join(f'#EXTINF:-1 {more},{name}\nhttp://h/iptv/{path}\n' for name, path, more in (
            ("News", "live/me/word/71.ts", 'catchup="xc" catchup-days="3"'), ("Short", "me/word/5", ""), ("Film", "movie/me/word/9.mp4", "")))
        with tempfile.TemporaryDirectory() as d:
            for link in ("http://h/iptv/get.php?username=me&password=word", "http://h/list.m3u"):
                p = self.players(Path(d), m3u_path=link)
                lineup = self.read(p, d, text)
                there = {e["name"]: p.entry(c, e, e["raw_attrs"]) for c, e in lineup.items()}
                self.assertEqual({n: path for n, (_, path) in there.items()}, {"News": "/live/xcstream/xcstream/71.ts", "Short": "/live/xcstream/xcstream/5.ts",
                                                                               "Film": "/movie/xcstream/xcstream/9.mp4"}, link)
                self.assertEqual((there["News"][0]["catchup-days"], p.numbers["71"]), ("3", "xc-71"))
                self.assertEqual(p.source.address("/timeshift/a/b/60/2026-01-02:03-04/71.ts"), "http://h/iptv/timeshift/me/word/60/2026-01-02:03-04/71.ts")
                self.assertNotIn("word", p.source.hide("http://h/iptv/movie/me/word/s1.ts"))

    def test_logins_in_other_forms(self):
        from xcstream.catalog import Xtream
        x = Xtream("http://h", "me", "sec/ret w")
        for there in ("http://h/hls/me_sec%2Fret%20w/1.ts", "http://h/hls/sec%2Fret%20w/1.ts", "http://h/hls/me/71/sec%2Fret%20w/1.ts"):
            hidden = x.hide(there)
            self.assertNotIn("ret", hidden)
            self.assertEqual(x.show(hidden), there)
        with tempfile.TemporaryDirectory() as d:
            p = self.players(d)
            lineup = self.read(p, d, '#EXTINF:-1 tvg-logo="http://h/logo/you:pass1@x" tvg-url="http://you:pass1@h/g",Film\nhttp://you:pass1@h/movie/1.mp4\n')
            hidden = p.source.hide("http://you:pass1@h/movie/seg1.ts")
            self.assertNotIn("pass1", hidden)
            self.assertEqual(p.source.show(hidden), "http://you:pass1@h/movie/seg1.ts")
            for channel, e in lineup.items():
                self.assertNotIn("pass1", str(p.entry(channel, e, {"tvg-url": "http://you:pass1@h/g"})))

    def test_lists_stay_whole_when_the_password_is_a_word(self):
        from unittest.mock import patch
        from xcstream import catalog
        rows = [{"stream_id": 12345, "name": "Sport stream 12345", "category_id": "12345", "stream_icon": "http://l/Sport/12345.png"},
                {"stream_id": 2, "name": "me/Sport", "stream_icon": "http://h/images/me/%s/2.png"}]
        for word in ("Sport", "stream", "12345", "name"):
            data = json.dumps(rows).replace("%s", word).encode()
            with patch.object(catalog, "read", return_value=data):
                got = json.loads(catalog.Xtream("http://h", "me", word).answer({"action": "get_live_streams"}, "h", 1))
            self.assertEqual([(x["stream_id"], x["name"]) for x in got], [(12345, "Sport stream 12345"), (2, "me/Sport")], word)
            self.assertEqual((got[0]["category_id"], got[1]["stream_icon"]), ("12345", ""), word)

    def test_large_lists_are_quick(self):
        from unittest.mock import patch
        from xcstream import catalog
        rows = json.dumps([{"stream_id": n, "name": f"Channel {n}", "category_id": str(n % 90), "stream_icon": f"http://l/{n}.png", "added": "1700001234"} for n in range(60000)]).encode()
        with patch.object(catalog, "read", return_value=rows):
            began = time.process_time()
            catalog.Xtream("http://h", "me", "1234").answer({"action": "get_live_streams"}, "h", 1)
            self.assertLess(time.process_time() - began, 15)
        with tempfile.TemporaryDirectory() as d:
            began = time.process_time()
            self.read(self.players(d), d, "".join(f'#EXTINF:-1 tvg-logo="http://l/{n}.png",Channel {n}\nhttp://h/live/user{n % 50}/word{n % 50}/{n}.ts\n' for n in range(10000)))
            self.assertLess(time.process_time() - began, 15)

    def test_numbers_stay_when_a_path_has_a_changing_key(self):
        rows = lambda key: "".join(f"#EXTINF:-1,{n}\nhttp://h/play/{key}{i}/x.ts\n" for i, n in enumerate("ABCC"))
        with tempfile.TemporaryDirectory() as d:
            p = self.players(d)
            first = list(self.read(p, d, rows("k1")))
            for key in ("k2", "k3"):
                self.assertEqual(list(self.read(p, d, rows(key)))[:2], first[:2])

    def test_marks_in_addresses_of_the_provider(self):
        from xcstream.catalog import Xtream
        for word, there in (("secret", "http://h/boarding-pass-2023/secret/1.ts"), ("login", "http://h/hls/me/login/-login-/1.ts"), ("login", "http://h/hls/me_login/1.ts")):
            x = Xtream("http://h", "me", word)
            self.assertEqual(x.show(x.hide(there)), there)

    def test_two_that_ask_together_for_one_stream(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as d:
            p, h = self.players(d, live_source="xtream", xtream_server="http://h", xtream_username="me", xtream_password="word"), SimpleNamespace(command="GET", client_address=("10.0.0.1", 1), headers={}, connection=SimpleNamespace(getsockname=lambda: ("127.0.0.1", 2)))
            p.learn_groups, p.shared.watch = lambda: None, lambda h, address: self.asked.append(address)
            row = {"url": "http://h/live/me/word/71.ts", "raw_attrs": {}, "name": "A"}
            p.refresh(None, {"xc-71": row, "xc-71_2": dict(row)})
            p.use()
            p.watch(h, "xc-71_2"), p.watch(h, "xc-71")
            self.assertEqual(self.asked[0], self.asked[1])
            asked = SimpleNamespace(client_address=("127.0.0.1", 1), headers={}, connection=SimpleNamespace(getsockname=lambda: ("127.0.0.1", 2)), path=self.asked[0].removeprefix("http://e"))
            p.first = {p.streams["xc-71"]: "xc-9"}   # its ID has changed since
            self.assertEqual(p.engine_channel(asked, "/engine/xc-71"), "xc-9")

    def test_the_providers_guide_without_its_login(self):
        import io
        from xcstream.catalog import Xtream
        from xcstream.players import Censored
        text = b'<icon src="http://h/images/me/w%26rd/1.png"/><a href="?username=me&amp;password=w%26rd"/>me/w&rd me words ' * 50
        text += b'me/w%26Rd me/w&amp;rd ' * 20
        for size in (1, 7, 64, 100000):
            out = io.BytesIO()
            c = Censored(out, Xtream("http://h", "me", "w&rd"))
            for i in range(0, len(text), size):
                c.write(text[i:i + size])
            c.flush()
            self.assertEqual(len(out.getvalue()), len(text))
            self.assertNotRegex(out.getvalue(), b"me/w(&|%26|&amp;)rd|=w(&|%26)rd")
            self.assertIn(b"me words", out.getvalue())

    def test_login_of_an_m3u_stays_out_of_pieces(self):
        with tempfile.TemporaryDirectory() as d:
            p = self.players(d)
            self.read(p, d, "#EXTINF:-1,Film\nhttp://h/movie/me/w%40rd/12.mp4\n")
            for there in ("http://h/movie/me/w%40rd/seg1.ts", "http://cdn/x/me/w@rd/2.ts?u=me&p=w%40rd"):
                hidden = p.source.hide(there)
                self.assertNotRegex(hidden, "w(@|%40)rd|/me/|=me")
                self.assertEqual(p.source.show(hidden).replace("@", "%40"), there.replace("@", "%40"))

    def test_silent_provider_does_not_hold_up_the_start(self):
        from unittest.mock import patch
        from xcstream import players as module
        with tempfile.TemporaryDirectory() as d:
            p = self.players(d, live_source="xtream", xtream_server="http://h", xtream_username="me", xtream_password="word")
            go = threading.Event()
            with patch.object(module.Xtream, "ask", lambda *a: go.wait(20) and [{"category_id": 5, "category_name": "News"}]):
                began = time.time()
                p.refresh(None, {"xc-1": {"url": "http://h/live/me/word/1.ts"}})
                self.assertLess(time.time() - began, 7)
                self.assertEqual(p.groups, {})
                go.set()
                p.learning.join(5)
            self.assertEqual((p.groups, self.asked), ({"5": "News"}, ["rewrite"]))

    def test_login_in_a_logo(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from xcstream import input_sources as inputs
        for user, word, logo, kept in (("me", "word", "http://l/me-tv.png", True), ("me", "word", "http://l/x?u=me", False), ("me@mail.com", "p@ss", "http://l/i?u=me@mail.com&p=p%40ss", False)):
            cfg = SimpleNamespace(xtream_server="http://h", xtream_username=user, xtream_password=word)
            with patch.object(inputs, "download", return_value=json.dumps([{"stream_id": 1, "name": "A", "stream_icon": logo}]).encode()):
                self.assertEqual(logo in inputs.live_playlist(cfg).decode(), kept, logo)


if __name__ == "__main__":
    unittest.main()
